# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import csv
import io
import json
import re
import socket
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any

from benchbox.core.results.timer_scope import outside_query_timer
from benchbox.core.tuning.metadata import read_rows
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.dialect_utils import translate_ddl

if TYPE_CHECKING:
    from benchbox.core.tuning.interface import (
        ForeignKeyConfiguration,
        PlatformOptimizationConfiguration,
        PrimaryKeyConfiguration,
    )

from ..utils.dependencies import (
    check_platform_dependencies,
    get_dependency_error_message,
)
from ..utils.file_format import get_data_extension, has_trailing_delimiter
from .base import DriverIsolationCapability, PlatformAdapter, PsycopgConnectionMixin
from .base.data_loading import (
    CsvDialect,
    DataSourceResolver,
    normalize_table_paths,
    prepare_local_load_file,
    resolve_csv_dialect,
)
from .base.sql_execution import execute_sql_query
from .questdb_rewrites import rewrite_query

QUESTDB_DIALECT = "questdb"

QUESTDB_TYPE_MAP: dict[str, str] = {"TIME": "VARCHAR"}
QUESTDB_PARAMETERLESS_TYPES: tuple[str, ...] = ("VARCHAR", "DOUBLE")

try:
    import psycopg
except ImportError:
    psycopg = None

_ILP_SEND_ROWS = 1000
_ILP_VERIFY_TIMEOUT_SECONDS = 120.0
_ILP_VERIFY_POLL_SECONDS = 0.5
_ROWS_IMPORTED_RE = re.compile(r"Rows imported\s*\|\s*(\d+)")
_ROWS_HANDLED_RE = re.compile(r"Rows handled\s*\|\s*(\d+)")
_IMPORT_COLUMN_LINE_RE = re.compile(
    r"^\|\s*(\d+)\s*\|\s*(\S.*?)\s*\|\s*(\w+(?:\(\d+,\s*\d+\))?)\s*\|\s*(\d+)\s*\|\s*$", re.MULTILINE
)
_IMPORT_ABORT_RE = re.compile(r"^.*(?:bad syntax|\[line=\d+, col=\d+\]).*$", re.MULTILINE)
_INT_BOUNDS: dict[str, tuple[int, int]] = {
    "INT": (-(2**31) + 1, 2**31 - 1),
    "LONG": (-(2**63) + 1, 2**63 - 1),
    "SHORT": (-(2**15), 2**15 - 1),
    "BYTE": (-(2**7), 2**7 - 1),
}
_TIMESTAMP_FORMATS = ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ")


def _value_parses(value: str, type_name: str) -> bool:
    if value == "":
        return True
    try:
        if type_name in _INT_BOUNDS:
            low, high = _INT_BOUNDS[type_name]
            return low <= int(value) <= high
        if type_name.startswith("DECIMAL"):
            try:
                return Decimal(value).is_finite()
            except InvalidOperation:
                return False
        if type_name in ("DOUBLE", "FLOAT"):
            float(value)
            return True
        if type_name in ("DATE", "TIMESTAMP"):
            for fmt in _TIMESTAMP_FORMATS:
                try:
                    datetime.strptime(value, fmt)
                    return True
                except ValueError:
                    continue
            return False
    except ValueError:
        return False
    return True


def _locate_invalid_value(
    stream: Any, *, delimiter: str, has_header: bool, column_index: int, type_name: str, encoding: str = "utf-8"
) -> tuple[int, int, str] | None:
    text = io.TextIOWrapper(stream, encoding=encoding, newline="")
    reader = csv.reader(text, delimiter=delimiter)
    row_number = 0
    for line_number, record in enumerate(reader, start=1):
        if has_header and line_number == 1:
            continue
        row_number += 1
        if column_index < len(record) and not _value_parses(record[column_index], type_name):
            text.detach()
            return row_number, line_number, record[column_index]
    text.detach()
    return None


def _check_import_value_errors(
    response_text: str,
    table_name: str,
    *,
    open_source: Any,
    delimiter: str,
    has_header: bool,
    row_offset: int = 0,
    encoding: str = "utf-8",
) -> None:
    abort = _IMPORT_ABORT_RE.search(response_text)
    flagged = [
        (int(index), name, type_name.upper(), int(count))
        for index, name, type_name, count in _IMPORT_COLUMN_LINE_RE.findall(response_text)
        if int(count) > 0
    ]
    if not flagged and abort is None:
        return
    details = []
    for index, name, type_name, count in flagged:
        located = None
        try:
            with open_source() as stream:
                located = _locate_invalid_value(
                    stream,
                    delimiter=delimiter,
                    has_header=has_header,
                    column_index=index,
                    type_name=type_name,
                    encoding=encoding,
                )
        except Exception:
            located = None
        where = (
            f"first at row {located[0] + row_offset:,} (file line {located[1] + row_offset:,}), value {located[2]!r}"
            if located
            else "row not located in source"
        )
        details.append(
            f"column '{name}' ({type_name}): {count:,} value(s) QuestDB could not parse and stored as NULL; {where}"
        )
    if not details:
        details.append(abort.group(0).strip())
    raise RuntimeError(f"QuestDB import into '{table_name}' altered source values: " + "; ".join(details))


def _count_non_empty(
    stream: Any, *, delimiter: str, column_names: list[str], encoding: str = "utf-8"
) -> tuple[dict[str, int], dict[str, tuple[int, str]]]:
    text = io.TextIOWrapper(stream, encoding=encoding, newline="")
    reader = csv.reader(text, delimiter=delimiter)
    counts = dict.fromkeys(column_names, 0)
    first: dict[str, tuple[int, str]] = {}
    positions: dict[str, int] = {}
    for line_number, record in enumerate(reader, start=1):
        if line_number == 1:
            positions = {name: record.index(name) for name in column_names if name in record}
            continue
        for name, position in positions.items():
            value = record[position] if position < len(record) else ""
            if value == "":
                continue
            counts[name] += 1
            if name not in first or (
                _value_parses(first[name][1], "TIMESTAMP") and not _value_parses(value, "TIMESTAMP")
            ):
                first[name] = (line_number - 1, value)
    text.detach()
    return counts, first


def _check_timestamps_not_nulled(
    table_name: str,
    column_names: list[str],
    before: list[int],
    after: list[int],
    *,
    open_source: Any,
    delimiter: str,
    encoding: str = "utf-8",
    row_offset: int = 0,
) -> None:
    with open_source() as stream:
        expected, first = _count_non_empty(stream, delimiter=delimiter, column_names=column_names, encoding=encoding)
    details = []
    for name, count_before, count_after in zip(column_names, before, after, strict=True):
        lost = expected[name] - (count_after - count_before)
        if lost > 0:
            row, value = first[name]
            details.append(
                f"column '{name}' (TIMESTAMP): {lost:,} of {expected[name]:,} non-empty value(s) stored as NULL "
                f"because QuestDB could not parse them without an import pattern; "
                f"first source value at row {row + row_offset:,}: {value!r}"
            )
    if details:
        raise RuntimeError(f"QuestDB import into '{table_name}' altered source values: " + "; ".join(details))


def _imported_rows(response_text: str, expected: int | None = None) -> int | None:
    imported_match = _ROWS_IMPORTED_RE.search(response_text)
    if imported_match is None:
        return None
    imported = int(imported_match.group(1))
    if expected is None:
        handled_match = _ROWS_HANDLED_RE.search(response_text)
        expected = int(handled_match.group(1)) if handled_match else None
    if expected is not None and imported != expected:
        raise RuntimeError(f"QuestDB imported {imported:,} of {expected:,} rows ({expected - imported:,} rejected)")
    return imported


TPCH_TIMESTAMP_COLUMNS: dict[str, str] = {
    "lineitem": "l_shipdate",
    "orders": "o_orderdate",
    "partsupp": None,
    "part": None,
    "supplier": None,
    "customer": None,
    "nation": None,
    "region": None,
}

TPCH_SYMBOL_COLUMNS: dict[str, list[str]] = {
    "lineitem": ["l_returnflag", "l_linestatus", "l_shipinstruct", "l_shipmode"],
    "orders": ["o_orderstatus", "o_orderpriority"],
    "part": ["p_brand", "p_type", "p_container", "p_mfgr"],
    "supplier": [],
    "partsupp": [],
    "customer": ["c_mktsegment"],
    "nation": ["n_name"],
    "region": ["r_name"],
}

TPCH_PARTITION_DEFAULTS: dict[str, str] = {
    "lineitem": "MONTH",
    "orders": "MONTH",
}

TPCH_DATE_COLUMNS: dict[str, list[str]] = {
    "lineitem": ["l_shipdate", "l_commitdate", "l_receiptdate"],
    "orders": ["o_orderdate"],
}


def _http_get(url: str, **kwargs: Any) -> Any:
    import requests

    return requests.get(url, **kwargs)


def _http_post(url: str, **kwargs: Any) -> Any:
    import requests

    return requests.post(url, **kwargs)


class QuestDBAdapter(PsycopgConnectionMixin, PlatformAdapter):
    marks_server_database = True
    stores_load_layout = False
    resets_tables_in_place = True
    plan_capture_phase_eligible = True
    default_service_port = 8812

    driver_isolation_capability = DriverIsolationCapability.FEASIBLE_CLIENT_ONLY
    _max_identifier_length = 127

    @property
    def platform_name(self) -> str:
        return "QuestDB"

    def loaded_column_types(self, connection: Any, table: str) -> list[tuple[str, str]]:
        if not self._validate_identifier(table):
            return []
        return [(row[0], row[1]) for row in read_rows(self, connection, f'SHOW COLUMNS FROM "{table}"')]

    def get_target_dialect(self) -> str:
        return QUESTDB_DIALECT

    @staticmethod
    def add_cli_arguments(parser) -> None:
        if not hasattr(parser, "add_argument"):
            return
        try:
            parser.add_argument(
                "--questdb-host",
                dest="host",
                default="localhost",
                help="QuestDB server hostname",
            )
            parser.add_argument(
                "--questdb-pg-port",
                dest="pg_port",
                type=int,
                default=8812,
                help="QuestDB PostgreSQL wire protocol port",
            )
            parser.add_argument(
                "--questdb-http-port",
                dest="http_port",
                type=int,
                default=9000,
                help="QuestDB REST API HTTP port",
            )
            parser.add_argument(
                "--questdb-ilp-port",
                dest="ilp_port",
                type=int,
                default=9009,
                help="QuestDB ILP (InfluxDB Line Protocol) port",
            )
            parser.add_argument(
                "--questdb-username",
                dest="username",
                default="admin",
                help="QuestDB username",
            )
            parser.add_argument(
                "--questdb-password",
                dest="password",
                default="quest",
                help="QuestDB password",
            )
            parser.add_argument(
                "--questdb-database",
                dest="database",
                default="qdb",
                help="QuestDB database name",
            )
            parser.add_argument(
                "--questdb-use-tls",
                dest="use_tls",
                action="store_true",
                default=False,
                help="Use HTTPS for REST API endpoints (default: HTTP)",
            )
            parser.add_argument(
                "--questdb-loading-method",
                dest="loading_method",
                choices=["rest", "ilp"],
                default="rest",
                help="Data loading method: 'rest' (CSV import, default) or 'ilp' (InfluxDB Line Protocol)",
            )
            parser.add_argument(
                "--questdb-partition-by",
                dest="partition_by",
                choices=["DAY", "MONTH", "YEAR", "NONE"],
                default=None,
                help="Partition granularity for time-series tables (default: auto per table)",
            )
        except Exception:
            pass

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> QuestDBAdapter:
        adapter_config = {}

        adapter_config["host"] = config.get("host", "localhost")
        adapter_config["pg_port"] = config.get("pg_port", config.get("port", 8812))
        adapter_config["http_port"] = config.get("http_port", 9000)
        adapter_config["ilp_port"] = config.get("ilp_port", 9009)
        adapter_config["ilp_host"] = config.get("ilp_host", config.get("host", "localhost"))
        adapter_config["username"] = config.get("username", "admin")
        adapter_config["password"] = config.get("password", "quest")
        adapter_config["database"] = config.get("database", "qdb")

        adapter_config["connect_timeout"] = config.get("connect_timeout", 10)
        adapter_config["use_tls"] = config.get("use_tls", False)

        adapter_config["loading_method"] = config.get("loading_method", "rest")
        adapter_config["partition_by"] = config.get("partition_by")
        adapter_config["parquet_chunk_rows"] = config.get("parquet_chunk_rows", 200_000)

        adapter_config["force_recreate"] = config.get("force", False)

        for key in [
            "tuning_config",
            "tuning_enabled",
            "unified_tuning_configuration",
            "tuning_source",
            "tuning_source_file",
            "verbose_enabled",
            "very_verbose",
            "capture_plans",
            "show_query_plans",
            "enable_validation",
        ]:
            if key in config:
                adapter_config[key] = config[key]

        return cls(**adapter_config)

    def __init__(self, **config):
        super().__init__(**config)

        if psycopg is None:
            available, missing = check_platform_dependencies("questdb", packages=["psycopg"])
            if not available:
                error_msg = get_dependency_error_message("questdb", missing)
                raise ImportError(error_msg)

        self._dialect = QUESTDB_DIALECT

        self.host = config.get("host", "localhost")
        self.pg_port = config.get("pg_port", 8812)
        self.http_port = config.get("http_port", 9000)
        self.ilp_port = config.get("ilp_port", 9009)
        self.ilp_host = config.get("ilp_host", config.get("host", "localhost"))
        self.database = config.get("database", "qdb")
        self.username = config.get("username", "admin")
        self.password = config.get("password", "quest")

        self.connect_timeout = config.get("connect_timeout", 10)
        self.use_tls = config.get("use_tls", False)

        self.loading_method = config.get("loading_method", "rest")
        self.partition_by = config.get("partition_by")
        self.parquet_chunk_rows = int(config.get("parquet_chunk_rows", 200_000))

        self.skip_database_management = True
        self._table_column_cache: dict[str, frozenset[str]] = {}
        self._decimal_columns: frozenset[str] = frozenset()

    def write_database_marker(self, connection: Any, *, commit_marker: bool = True, defer: bool = False) -> None:
        if not self.is_dry_run:
            self._mark_new_server_database(connection, commit_marker=commit_marker, defer=defer)

    def _replacement_advice(self, action: str) -> str:
        return f" (on QuestDB, another server), or re-run with --force datagen to {action}."

    def _table_columns(self, table_name: str) -> frozenset[str] | None:
        if table_name not in self._table_column_cache:
            columns = self._get_table_columns(table_name)
            if not columns:
                return None
            self._table_column_cache[table_name] = frozenset(column.lower() for column in columns)
        return self._table_column_cache[table_name]

    def _get_connection_params(self) -> dict[str, Any]:
        params = {
            "host": self.host,
            "port": self.pg_port,
            "dbname": self.database,
            "user": self.username,
            "connect_timeout": self.connect_timeout,
        }

        if self.password:
            params["password"] = self.password

        return {k: v for k, v in params.items() if v is not None}

    def _open_connection(self) -> Any:
        conn = psycopg.connect(**self._get_connection_params())
        conn.dialect = self.get_target_dialect()
        conn.autocommit = True
        conn.prepare_threshold = None
        return conn

    def create_connection(self, **connection_config) -> Any:
        self.log_operation_start("QuestDB connection")

        self.handle_existing_database(**connection_config)

        conn = self._open_connection()

        cursor = conn.cursor()
        cursor.execute("SELECT 1")
        cursor.fetchone()
        cursor.close()

        self.log_operation_complete(
            "QuestDB connection",
            details=f"Connected to {self.host}:{self.pg_port}",
        )
        return conn

    def new_stream_connection(self, connection: Any, *, benchmark_type: str | None = None) -> Any:
        del connection
        conn = self._open_connection()
        try:
            cursor = conn.cursor()
            try:
                cursor.execute("SELECT 1")
                cursor.fetchone()
            finally:
                cursor.close()
            if benchmark_type is not None:
                self.configure_for_benchmark(conn, benchmark_type)
            return conn
        except Exception:
            conn.close()
            raise

    def check_benchmark_tables_exist(self, **connection_config) -> bool | None:
        if psycopg is None:
            msg = "psycopg is required for QuestDB but is not installed"
            raise ImportError(msg)

        if self.force_recreate:
            self.log_verbose("Force recreate enabled - will recreate schema and reload data")
            return False

        try:
            test_conn = self._open_connection()

            try:
                benchmark = getattr(self, "benchmark", None) or getattr(self, "benchmark_instance", None)
                if benchmark is None:
                    self.log_verbose("Benchmark not available - treating as fresh database")
                    return False

                expected_tables = self._get_expected_tables(benchmark)
                if not expected_tables:
                    self.log_verbose("Benchmark has no tables - treating as fresh database")
                    return False
                expected_tables = set(expected_tables)

                with test_conn.cursor() as cursor:
                    cursor.execute("SELECT table_name FROM tables()")
                    existing_tables = {str(row[0]).lower() for row in cursor.fetchall()}

                missing_tables = expected_tables - existing_tables
                if missing_tables:
                    self.log_verbose(
                        f"Expected benchmark tables not found: {', '.join(sorted(missing_tables))} "
                        "- treating as fresh database (will create schema)"
                    )
                    return False

                empty_tables = []
                with test_conn.cursor() as row_cursor:
                    for tname in sorted(expected_tables):
                        if not self._validate_identifier(tname.lower()):
                            continue
                        row_cursor.execute(f'SELECT 1 FROM "{tname}" LIMIT 1')
                        if row_cursor.fetchone() is None:
                            empty_tables.append(tname)

                if empty_tables:
                    self.log_verbose(
                        f"Tables exist but are empty: {', '.join(empty_tables)} "
                        "- treating as fresh database (will reload data)"
                    )
                    return False

                expected_columns = self._benchmark_columns(benchmark)
                if not expected_columns:
                    return True
                with test_conn.cursor() as column_cursor:
                    for table, columns in expected_columns.items():
                        if table not in expected_tables or not self._validate_identifier(table):
                            continue
                        column_cursor.execute(f'SHOW COLUMNS FROM "{table}"')
                        actual = {
                            str(row[0]).lower(): str(row[1]).upper().replace(" ", "")
                            for row in column_cursor.fetchall()
                        }
                        for column in columns:
                            name = column["name"].lower()
                            if name not in actual:
                                return False
                            if name in self._decimal_columns:
                                expected = column["type"].upper().replace(" ", "").replace("NUMERIC", "DECIMAL")
                                if actual[name] != expected:
                                    self.log_verbose(
                                        f"{table}.{name} needs {expected}, found {actual[name]}; reload required"
                                    )
                                    return False

                self.log_verbose(
                    f"Found all {len(expected_tables)} expected benchmark tables with data - "
                    "attempting to reuse existing database"
                )
                return True

            finally:
                test_conn.close()

        except (psycopg.Error, OSError) as e:
            raise RuntimeError(
                f"Could not check existing tables: {str(e) or type(e).__name__}. "
                "BenchBox will not replace tables it could not inspect. Fix the problem and re-run."
            ) from e

    def _benchmark_columns(self, benchmark: Any) -> dict[str, list[dict[str, str]]]:
        from benchbox.core.dataframe.schema_utils import get_benchmark_schema_columns

        tables = get_benchmark_schema_columns(benchmark)
        self._decimal_columns = frozenset(
            column["name"].lower()
            for columns in tables.values()
            for column in columns
            if column["type"].upper().startswith(("DECIMAL", "NUMERIC"))
        )
        return tables

    def _replace_benchmark_tables(self, connection: Any, cursor: Any, tables: Sequence[str]) -> None:
        existing = set(self._get_existing_tables(connection))
        present = [table for table in tables if table.lower() in existing]
        self.require_ownership(connection, present, existing)
        for table_name in present:
            self.log_notice(f'Dropping table if it exists: "{table_name}"')
            cursor.execute(f'DROP TABLE IF EXISTS "{table_name}"')

        metadata = "benchbox_tuning_metadata"
        if metadata in existing:
            reset_tables = {table.lower() for table in tables}
            for sql in self._clear_tuning_records_statements(metadata, existing, reset_tables=reset_tables):
                cursor.execute(sql)

    def _prepare_tuned_schema(self, benchmark: Any, connection: Any) -> float | None:
        if not self.is_dry_run and not self.database_was_reused:
            tables = sorted(table for table in self._tables_to_reset() if self._validate_identifier(table))
            cursor = connection.cursor()
            try:
                self._replace_benchmark_tables(connection, cursor, tables)
            finally:
                cursor.close()
        return super()._prepare_tuned_schema(benchmark, connection)

    def create_schema(self, benchmark, connection: Any) -> float:
        start_time = mono_time()
        self._table_column_cache.clear()
        self._benchmark_columns(benchmark)
        self.log_operation_start("Schema creation", f"benchmark: {benchmark.__class__.__name__}")

        schema_sql = self._create_schema_with_tuning(benchmark, source_dialect=QUESTDB_DIALECT)

        self.log_very_verbose(f"Executing schema creation script ({len(schema_sql)} characters)")

        statements = [s.strip() for s in schema_sql.split(";") if s.strip()]
        cursor = connection.cursor()
        critical_failures = []
        try:
            if (
                not self.is_dry_run
                and not self.database_was_reused
                and not getattr(self, "_pending_tuning_generation", None)
            ):
                self.benchmark = self.benchmark_instance = benchmark
                self.write_database_marker(connection, defer=True)
                benchmark_tables = getattr(benchmark, "tables", None)
                candidates = list(benchmark_tables) if isinstance(benchmark_tables, dict) else []
                candidates.extend(name for stmt in statements for name in [self._extract_table_name(stmt)] if name)
                droppable = list(
                    dict.fromkeys(
                        name for name in candidates if isinstance(name, str) and self._validate_identifier(name.lower())
                    )
                )
                self._replace_benchmark_tables(connection, cursor, droppable)

            if statements and not self.may_replace_schema_tables(connection):
                statements = self.schema_statements(statements)

            for stmt in statements:
                stmt_upper = stmt.upper()

                if "ALTER" in stmt_upper and "FOREIGN KEY" in stmt_upper:
                    self.log_verbose("Skipping ALTER TABLE foreign key constraint (unsupported by QuestDB)")
                    continue

                if "CREATE TABLE" in stmt_upper:
                    if "FOREIGN KEY" in stmt_upper or "REFERENCES" in stmt_upper:
                        self.log_verbose("Stripping foreign key constraints from CREATE TABLE (unsupported by QuestDB)")
                    if "PRIMARY KEY" in stmt_upper:
                        self.log_verbose("Stripping primary key constraints from CREATE TABLE (unsupported by QuestDB)")
                    to_run = translate_ddl(
                        stmt,
                        QUESTDB_DIALECT,
                        strip_primary_keys=True,
                        strip_foreign_keys=True,
                        type_map=QUESTDB_TYPE_MAP,
                        drop_type_parameters=QUESTDB_PARAMETERLESS_TYPES,
                        default_layout=self._questdb_table_layout(stmt),
                    )
                elif "DROP TABLE" in stmt_upper:
                    to_run = [self._adapt_drop_table(stmt)]
                else:
                    to_run = [stmt]

                for statement in to_run:
                    try:
                        cursor.execute(statement)
                        self._record_primitive_ddl(benchmark, connection, statement)
                    except Exception as e:
                        if statement.strip().upper().startswith("CREATE TABLE"):
                            critical_failures.append((statement[:80], str(e)))
                        self.logger.warning(f"Schema statement failed: {e}")
        finally:
            cursor.close()

        if critical_failures:
            failed_summary = "; ".join(f"{s}: {err}" for s, err in critical_failures)
            raise RuntimeError(f"{len(critical_failures)} critical CREATE TABLE statement(s) failed: {failed_summary}")

        duration = elapsed_seconds(start_time)
        self.log_operation_complete("Schema creation", duration, "Schema and tables created")
        return duration

    def _questdb_table_layout(self, stmt: str) -> dict[str, Any]:
        table_name = self._extract_table_name(stmt)
        if not table_name:
            return {}
        table_name_lower = table_name.lower()
        designated = TPCH_TIMESTAMP_COLUMNS.get(table_name_lower)
        if designated and not re.search(rf"\b{re.escape(designated)}\b", stmt, re.IGNORECASE):
            designated = None
        return {
            "symbol_columns": self._symbol_columns_for_table(table_name_lower),
            "timestamp_columns": TPCH_DATE_COLUMNS.get(table_name_lower, []),
            "designated_timestamp": designated,
            "time_partition": self._get_partition_for_table(table_name_lower) if designated else None,
        }

    @staticmethod
    def _symbol_columns_for_table(table_name_lower: str) -> list[str]:
        from benchbox.core.tpcds.schema.models import DataType
        from benchbox.core.tpcds_obt.schema import OBT_TABLE_NAME, get_obt_columns

        if table_name_lower == OBT_TABLE_NAME:
            return [c.name for c in get_obt_columns() if c.data_type in (DataType.CHAR, DataType.VARCHAR)]
        return TPCH_SYMBOL_COLUMNS.get(table_name_lower, [])

    def _extract_table_name(self, stmt: str) -> str | None:
        match = re.search(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[\"']?(\w+)[\"']?", stmt, re.IGNORECASE)
        return match.group(1) if match else None

    def _get_partition_for_table(self, table_name_lower: str) -> str:
        if self.partition_by is not None:
            return self.partition_by
        return TPCH_PARTITION_DEFAULTS.get(table_name_lower, "NONE")

    def _adapt_drop_table(self, stmt: str) -> str:
        stmt_upper = stmt.upper().strip()
        if "DROP TABLE" in stmt_upper and "IF EXISTS" not in stmt_upper:
            stmt = re.sub(r"(?i)(DROP\s+TABLE)\s+", r"\1 IF EXISTS ", stmt, count=1)
        return stmt

    CONNECTION_KEEPALIVE_SECONDS = 60.0

    @contextmanager
    def _keep_connection_alive(self, connection: Any) -> Iterator[None]:
        stop = threading.Event()

        def ping() -> None:
            while not stop.wait(self.CONNECTION_KEEPALIVE_SECONDS):
                try:
                    connection.execute("SELECT 1").fetchone()
                except Exception as exc:
                    self.logger.debug(f"QuestDB connection keepalive stopped: {exc}")
                    return

        thread = threading.Thread(target=ping, name="questdb-connection-keepalive", daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join(timeout=5)

    def load_data(
        self,
        benchmark,
        connection: Any,
        data_dir: Path,
    ) -> tuple[dict[str, int], float, dict[str, Any] | None]:
        with self._keep_connection_alive(connection):
            return self._load_data(benchmark, connection, data_dir)

    def _load_data(
        self,
        benchmark,
        connection: Any,
        data_dir: Path,
    ) -> tuple[dict[str, int], float, dict[str, Any] | None]:
        start_time = mono_time()
        table_stats = {}

        method = self.loading_method
        self.log_operation_start("Data loading", f"source: {data_dir}, method: {method}")

        resolver = DataSourceResolver(
            platform_name=self.platform_name,
            table_mode=self.table_mode,
            platform_config=self.platform_config,
            requested_format=self.requested_table_format,
        )
        data_source = resolver.resolve(benchmark, data_dir)
        if not data_source or not data_source.tables:
            self.logger.warning("No data files found. Ensure benchmark.generate_data() was called first.")
            loading_time = elapsed_seconds(start_time)
            self.log_operation_complete("Data loading", loading_time, "Loaded 0 total rows")
            return {}, loading_time, None

        self.require_ownership_to_load(benchmark, connection, data_source.tables)
        load_failures: dict[str, Exception] = {}
        for table_name, table_path in data_source.tables.items():
            table_name_lower = table_name.lower()

            if not self._validate_identifier(table_name_lower):
                self.logger.warning(f"Skipping table with invalid identifier: {table_name}")
                table_stats[table_name_lower] = 0
                continue

            data_files = [f for f in normalize_table_paths(table_path) if f.exists()]
            if not data_files:
                self.logger.warning(f"Data file(s) not found for table: {table_name}")
                table_stats[table_name_lower] = 0
                continue

            total_rows = 0
            if method == "ilp":
                try:
                    total_rows = self._load_table_files_via_ilp(table_name_lower, data_files, data_source, benchmark)
                except Exception as e:
                    self.logger.error(f"Failed to load {table_name_lower} via ILP: {e}")
                    load_failures[table_name_lower] = e
                    continue
                table_stats[table_name_lower] = total_rows
                continue

            for data_file in data_files:
                try:
                    dialect = resolve_csv_dialect(data_source, table_name_lower, data_file, benchmark)
                    if get_data_extension(data_file) == ".parquet":
                        rows = self._load_parquet_via_chunked_csv(table_name_lower, data_file)
                        source = "REST/parquet-csv"
                    else:
                        rows = self._load_table_via_rest_api(
                            table_name_lower, data_file, replace(dialect, normalize_booleans=False)
                        )
                        source = "REST"
                except Exception as e:
                    chunk_error = RuntimeError(f"chunk {data_file.name}: {e}")
                    chunk_error.__cause__ = e
                    self.logger.error(f"Failed to load {table_name_lower} {chunk_error}")
                    load_failures[table_name_lower] = chunk_error
                    break
                total_rows += rows
                self.log_verbose(f"Loaded {rows:,} rows into {table_name_lower} from {data_file.name} (via {source})")

            table_stats[table_name_lower] = total_rows

        if load_failures:
            details = "; ".join(f"{name}: {error}" for name, error in load_failures.items())
            raise RuntimeError(
                f"QuestDB {method.upper()} load failed for {len(load_failures)} table(s): {details}"
            ) from next(iter(load_failures.values()))

        loading_time = elapsed_seconds(start_time)

        total_rows = sum(table_stats.values())
        self.log_operation_complete("Data loading", loading_time, f"Loaded {total_rows:,} total rows")

        self._populate_transactional_staging_tables(benchmark, connection)

        return table_stats, loading_time, None

    def _populate_transactional_staging_tables(self, benchmark: Any, connection: Any) -> None:
        staging_tables = getattr(benchmark, "_staging_tables", None)
        if not isinstance(staging_tables, dict) or not callable(getattr(benchmark, "_populate_staging_table", None)):
            return

        staging_source: dict[str, str] = {
            "txn_orders": "orders",
            "txn_lineitem": "lineitem",
            "txn_customer": "customer",
        }

        for staging_name, source_name in staging_source.items():
            if staging_name not in staging_tables:
                continue
            try:
                result = connection.execute(f"SELECT COUNT(*) FROM {staging_name}").fetchone()
                if result and result[0] > 0:
                    self.log_verbose(f"{staging_name} already populated ({result[0]:,} rows), skipping")
                    continue
            except Exception:
                pass
            try:
                self.log_verbose(f"Populating {staging_name} from {source_name}...")
                benchmark._populate_staging_table(connection, staging_name, source_name)
                count_result = connection.execute(f"SELECT COUNT(*) FROM {staging_name}").fetchone()
                count = count_result[0] if count_result else 0
                self.log_verbose(f"Populated {staging_name} ({count:,} rows)")
            except Exception as e:
                self.logger.warning(f"Failed to populate staging table {staging_name}: {e}")

    def _load_table_via_rest_api(self, table_name: str, data_file: Path, dialect: CsvDialect) -> int:
        url = f"{'https' if self.use_tls else 'http'}://{self.host}:{self.http_port}/imp"

        params = {
            "name": table_name,
            "overwrite": "false",
            "durable": "true",
            "delimiter": dialect.delimiter,
        }
        if dialect.has_header:
            params["forceHeader"] = "true"

        extension = get_data_extension(data_file)
        strip_trailing_delim = extension == ".tbl"
        if extension == ".dat":
            column_names = self._get_table_columns(table_name)
            strip_trailing_delim = bool(column_names) and has_trailing_delimiter(
                data_file, dialect.delimiter, column_names
            )
        with prepare_local_load_file(
            data_file, dialect=dialect, strip_trailing_delim=strip_trailing_delim
        ) as load_path:
            with open(load_path, "rb") as upload_stream:
                files = {"data": (f"{table_name}.csv", upload_stream, "text/csv")}
                schema = self._import_schema(table_name, named_only=dialect.has_header)
                if schema:
                    files = {"schema": (None, schema, "application/json"), **files}
                timestamp_columns = (
                    self._unpatterned_timestamp_columns(table_name, schema) if dialect.has_header else []
                )
                before = self._non_null_counts(table_name, timestamp_columns) if timestamp_columns else []
                response = _http_post(url, params=params, files=files, timeout=300)
            response.raise_for_status()
            _check_import_value_errors(
                response.text,
                table_name,
                open_source=lambda: open(load_path, "rb"),
                delimiter=dialect.delimiter,
                has_header=dialect.has_header,
                encoding=dialect.encoding,
            )
            if timestamp_columns:
                _check_timestamps_not_nulled(
                    table_name,
                    timestamp_columns,
                    before,
                    self._non_null_counts(table_name, timestamp_columns),
                    open_source=lambda: open(load_path, "rb"),
                    delimiter=dialect.delimiter,
                    encoding=dialect.encoding,
                )

        imported = _imported_rows(response.text)
        if imported is not None:
            return imported

        return self._count_table_rows_via_http(table_name)

    def _load_parquet_via_chunked_csv(self, table_name: str, data_file: Path) -> int:
        try:
            import pyarrow.csv as pacsv
            import pyarrow.parquet as pq
        except ImportError as exc:
            raise ImportError(
                "pyarrow is required to load parquet files into QuestDB. Install it with: uv add pyarrow"
            ) from exc

        url = f"{'https' if self.use_tls else 'http'}://{self.host}:{self.http_port}/imp"
        total_rows = 0

        schema = self._import_schema(table_name, named_only=True)
        pf = pq.ParquetFile(data_file)
        for batch_number, batch in enumerate(pf.iter_batches(batch_size=self.parquet_chunk_rows), start=1):
            first_row = total_rows + 1
            try:
                csv_buf = io.BytesIO()
                pacsv.write_csv(batch, csv_buf, write_options=pacsv.WriteOptions(include_header=True))
                csv_buf.seek(0)

                params = {
                    "name": table_name,
                    "overwrite": "false",
                    "durable": "true",
                    "delimiter": ",",
                    "forceHeader": "true",
                }
                files = {"data": (f"{table_name}.csv", csv_buf, "text/csv")}
                if schema:
                    files = {"schema": (None, schema, "application/json"), **files}
                timestamp_columns = self._unpatterned_timestamp_columns(table_name, schema)
                before = self._non_null_counts(table_name, timestamp_columns) if timestamp_columns else []
                response = _http_post(url, params=params, files=files, timeout=600)
                response.raise_for_status()
                _check_import_value_errors(
                    response.text,
                    table_name,
                    open_source=lambda: io.BytesIO(csv_buf.getvalue()),
                    delimiter=",",
                    has_header=True,
                    row_offset=total_rows,
                )
                if timestamp_columns:
                    _check_timestamps_not_nulled(
                        table_name,
                        timestamp_columns,
                        before,
                        self._non_null_counts(table_name, timestamp_columns),
                        open_source=lambda: io.BytesIO(csv_buf.getvalue()),
                        delimiter=",",
                        row_offset=total_rows,
                    )
                imported = _imported_rows(response.text, expected=len(batch))
            except Exception as exc:
                raise RuntimeError(
                    f"batch {batch_number} (rows {first_row:,}-{first_row + len(batch) - 1:,}) failed after "
                    f"{total_rows:,} rows of {data_file.name} were imported: {exc}"
                ) from exc
            chunk_rows = len(batch) if imported is None else imported
            total_rows += chunk_rows
            self.log_verbose(f"Loaded chunk of {chunk_rows:,} rows into {table_name} (parquet → CSV)")

        return total_rows

    def _load_table_files_via_ilp(
        self, table_name: str, data_files: list[Path], data_source: Any, benchmark: Any
    ) -> int:
        rows_before = self._ilp_table_row_count(table_name)
        total_rows = 0
        sock = self._open_ilp_socket()
        try:
            for data_file in data_files:
                dialect = resolve_csv_dialect(data_source, table_name, data_file, benchmark)
                rows = self._load_table_via_ilp(table_name, data_file, dialect, sock)
                total_rows += rows
                self.log_verbose(f"Sent {rows:,} rows into {table_name} from {data_file.name} (via ILP)")
        finally:
            sock.close()
        self._await_ilp_row_count(table_name, rows_before + total_rows, total_rows)
        return total_rows

    def _open_ilp_socket(self) -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(30)
        try:
            sock.connect((self.ilp_host, self.ilp_port))
        except BaseException:
            sock.close()
            raise
        return sock

    def _ilp_table_row_count(self, table_name: str) -> int:
        if not self._validate_identifier(table_name):
            raise ValueError(f"Invalid table identifier for QuestDB ILP load: {table_name!r}")
        url = f"{'https' if self.use_tls else 'http'}://{self.host}:{self.http_port}/exec"
        try:
            response = _http_get(url, params={"query": f'SELECT count() FROM "{table_name}"'}, timeout=30)
            response.raise_for_status()
            return int(response.json()["dataset"][0][0])
        except Exception as exc:
            raise RuntimeError(
                f"Cannot count rows of QuestDB table '{table_name}' to verify the ILP load: {exc}"
            ) from exc

    def _await_ilp_row_count(self, table_name: str, expected: int, rows_sent: int) -> None:
        deadline = mono_time() + _ILP_VERIFY_TIMEOUT_SECONDS
        previous = -1
        while True:
            actual = self._ilp_table_row_count(table_name)
            if actual >= expected:
                break
            if actual > previous:
                previous = actual
                deadline = mono_time() + _ILP_VERIFY_TIMEOUT_SECONDS
            if mono_time() >= deadline:
                raise RuntimeError(
                    f"QuestDB ILP load of '{table_name}' lost rows: sent {rows_sent:,}, "
                    f"table holds {actual:,} but {expected:,} were expected after "
                    f"{_ILP_VERIFY_TIMEOUT_SECONDS:.0f}s without progress (ILP gives no acknowledgement; "
                    "check the QuestDB server log for rejected lines)"
                )
            time.sleep(_ILP_VERIFY_POLL_SECONDS)
        if actual != expected:
            raise RuntimeError(
                f"QuestDB ILP load of '{table_name}' row count mismatch: sent {rows_sent:,}, "
                f"table holds {actual:,} but {expected:,} were expected"
            )

    def _load_table_via_ilp(
        self, table_name: str, data_file: Path, dialect: CsvDialect, sock: socket.socket | None = None
    ) -> int:
        rows_sent = 0

        column_names = self._get_table_columns(table_name)
        if not column_names:
            raise RuntimeError(f"Cannot determine column names for table '{table_name}' (needed for ILP)")

        ts_col = TPCH_TIMESTAMP_COLUMNS.get(table_name.lower())
        timestamp_columns, decimal_columns = self._ilp_typed_columns(table_name, ts_col)

        owns_socket = sock is None
        if owns_socket:
            sock = self._open_ilp_socket()
        try:
            strip_trailing_delim = get_data_extension(data_file) == ".tbl"
            with prepare_local_load_file(
                data_file, dialect=dialect, strip_trailing_delim=strip_trailing_delim
            ) as load_path:
                for lines in _ilp_line_batches(
                    table_name, column_names, load_path, dialect.delimiter, ts_col, timestamp_columns, decimal_columns
                ):
                    for start in range(0, len(lines), _ILP_SEND_ROWS):
                        chunk = lines.slice(start, _ILP_SEND_ROWS).to_pylist()
                        sock.sendall(("\n".join(chunk) + "\n").encode("utf-8"))
                    rows_sent += len(lines)
        finally:
            if owns_socket:
                sock.close()

        return rows_sent

    def _import_schema(self, table_name: str, *, named_only: bool) -> str | None:
        if not self._validate_identifier(table_name):
            raise ValueError(f"Invalid table identifier for QuestDB import: {table_name!r}")
        url = f"{'https' if self.use_tls else 'http'}://{self.host}:{self.http_port}/exec"
        try:
            response = _http_get(url, params={"query": f'SHOW COLUMNS FROM "{table_name}"'}, timeout=30)
            response.raise_for_status()
            rows = [row for row in response.json().get("dataset", []) if len(row) >= 2]
        except Exception as exc:
            raise RuntimeError(
                f"Cannot read the column types of '{table_name}' to build the QuestDB import schema: {exc}"
            ) from exc
        date_only_timestamps = table_name.lower() in TPCH_DATE_COLUMNS
        columns = []
        for name, type_name in ((row[0], str(row[1]).upper()) for row in rows):
            entry: dict[str, str] = {"name": name, "type": type_name}
            if type_name == "DATE" or (type_name == "TIMESTAMP" and date_only_timestamps):
                entry["pattern"] = "yyyy-MM-dd"
            elif type_name == "TIMESTAMP" and not named_only:
                entry["pattern"] = "yyyy-MM-dd HH:mm:ss"
            if named_only and "pattern" not in entry and not type_name.startswith("DECIMAL"):
                continue
            columns.append(entry)
        return json.dumps(columns) if columns else None

    def _unpatterned_timestamp_columns(self, table_name: str, schema: str | None) -> list[str]:
        url = f"{'https' if self.use_tls else 'http'}://{self.host}:{self.http_port}/exec"
        try:
            response = _http_get(url, params={"query": f'SHOW COLUMNS FROM "{table_name}"'}, timeout=30)
            response.raise_for_status()
            rows = [row for row in response.json().get("dataset", []) if len(row) >= 2]
        except Exception as exc:
            raise RuntimeError(f"Cannot read the column types of '{table_name}' to verify the import: {exc}") from exc
        patterned = {entry["name"] for entry in json.loads(schema) if "pattern" in entry} if schema else set()
        return [row[0] for row in rows if str(row[1]).upper() == "TIMESTAMP" and row[0] not in patterned]

    def _non_null_counts(self, table_name: str, column_names: list[str]) -> list[int]:
        url = f"{'https' if self.use_tls else 'http'}://{self.host}:{self.http_port}/exec"
        select = ", ".join('count("' + name.replace('"', '""') + '")' for name in column_names)
        try:
            response = _http_get(url, params={"query": f'SELECT {select} FROM "{table_name}"'}, timeout=300)
            response.raise_for_status()
            return [int(value) for value in response.json()["dataset"][0]]
        except Exception as exc:
            raise RuntimeError(f"Cannot count non-null values of '{table_name}' to verify the import: {exc}") from exc

    def _ilp_typed_columns(self, table_name: str, designated: str | None) -> tuple[frozenset[str], frozenset[str]]:
        if not self._validate_identifier(table_name):
            raise ValueError(f"Invalid table identifier for QuestDB ILP load: {table_name!r}")
        url = f"{'https' if self.use_tls else 'http'}://{self.host}:{self.http_port}/exec"
        try:
            response = _http_get(url, params={"query": f'SHOW COLUMNS FROM "{table_name}"'}, timeout=30)
            response.raise_for_status()
            rows = [row for row in response.json().get("dataset", []) if len(row) >= 2]
        except Exception as exc:
            raise RuntimeError(f"Cannot read the column types of '{table_name}' for the ILP load: {exc}") from exc
        timestamps = frozenset(
            row[0]
            for row in rows
            if str(row[1]).upper() in ("TIMESTAMP", "TIMESTAMP_NS", "DATE") and row[0] != designated
        )
        decimals = frozenset(row[0] for row in rows if str(row[1]).upper().startswith("DECIMAL"))
        return timestamps, decimals

    def _get_table_columns(self, table_name: str) -> list[str]:
        if not self._validate_identifier(table_name):
            return []

        url = f"{'https' if self.use_tls else 'http'}://{self.host}:{self.http_port}/exec"
        params = {"query": f'SHOW COLUMNS FROM "{table_name}"'}

        try:
            response = _http_get(url, params=params, timeout=30)
            response.raise_for_status()
            result = response.json()
            dataset = result.get("dataset", [])
            return [row[0] for row in dataset if row]
        except Exception:
            return []

    def _count_table_rows_via_http(self, table_name: str) -> int:
        if not self._validate_identifier(table_name):
            return 0

        url = f"{'https' if self.use_tls else 'http'}://{self.host}:{self.http_port}/exec"
        params = {"query": f'SELECT count() FROM "{table_name}"'}

        try:
            response = _http_get(url, params=params, timeout=30)
            response.raise_for_status()
            result = response.json()
            dataset = result.get("dataset", [])
            if dataset and len(dataset) > 0:
                return int(dataset[0][0])
        except Exception:
            pass
        return 0

    def configure_for_benchmark(self, connection: Any, benchmark_type: str) -> None:
        self.log_verbose(f"Configuring QuestDB for {benchmark_type} benchmark")

        cursor = connection.cursor()
        try:
            if benchmark_type in ("olap", "tpch", "tpcds"):
                try:
                    cursor.execute("SET cairo.sql.parallel.filter.enabled = true")
                except Exception as e:
                    self.logger.debug(f"Could not set parallel filter: {e}")

                try:
                    cursor.execute("SET cairo.page.frame.max.rows = 1000000")
                except Exception as e:
                    self.logger.debug(f"Could not set page frame max rows: {e}")

            elif benchmark_type == "timeseries":
                try:
                    cursor.execute("SET cairo.sql.parallel.filter.enabled = true")
                except Exception as e:
                    self.logger.debug(f"Could not set parallel filter: {e}")
        finally:
            cursor.close()

    def apply_platform_optimizations(
        self,
        platform_config: PlatformOptimizationConfiguration,
        connection: Any,
    ) -> None:
        self.log_verbose("Applying QuestDB platform optimizations")

        cursor = connection.cursor()
        try:
            try:
                cursor.execute("SET cairo.sql.parallel.filter.enabled = true")
            except Exception as e:
                self.logger.debug(f"Could not set parallel filter: {e}")

            try:
                cursor.execute("SET cairo.sql.jit.mode = on")
            except Exception as e:
                self.logger.debug(f"Could not set JIT mode: {e}")

            try:
                cursor.execute("SET cairo.page.frame.max.rows = 1000000")
            except Exception as e:
                self.logger.debug(f"Could not set page frame max rows: {e}")
        finally:
            cursor.close()

    def apply_constraint_configuration(
        self,
        primary_key_config: PrimaryKeyConfiguration,
        foreign_key_config: ForeignKeyConfiguration,
        connection: Any,
    ) -> None:
        pass

    def execute_query(
        self,
        connection: Any,
        query: str,
        query_id: str,
        benchmark_type: str | None = None,
        scale_factor: float | None = None,
        validate_row_count: bool = True,
        stream_id: int | None = None,
    ) -> dict[str, Any]:
        with outside_query_timer():
            execution_sql = rewrite_query(query, self._table_columns, self._decimal_columns)
        result = execute_sql_query(
            connection,
            execution_sql,
            query_id,
            log_verbose=self.log_verbose,
            build_query_result_with_validation=self._build_query_result_with_validation,
            benchmark_type=benchmark_type,
            scale_factor=scale_factor,
            validate_row_count=validate_row_count,
            stream_id=stream_id,
            timing_fields_for=self._timing_fields_with_begin(connection),
        )

        self._merge_plan_capture_into_result(result, connection, query, query_id)

        return result

    def get_query_plan(
        self,
        connection: Any,
        query: str,
        explain_options: dict[str, Any] | None = None,
    ) -> str | None:
        _owns_cursor = callable(getattr(connection, "cursor", None))
        cursor = connection.cursor() if _owns_cursor else connection

        explain_query = f"EXPLAIN {rewrite_query(query, self._table_columns, self._decimal_columns)}"

        try:
            cursor.execute(explain_query)
            plan_rows = cursor.fetchall()
            if _owns_cursor:
                cursor.close()

            return "\n".join(str(row[0]) for row in plan_rows)

        except Exception as e:
            from benchbox.platforms.base.result_capture import note_explain_error

            note_explain_error(e)
            if _owns_cursor:
                cursor.close()
            self.logger.warning(f"Failed to get query plan: {e}")
            return None

    def get_query_plan_parser(self):
        from benchbox.core.query_plans.parsers.questdb import QuestDBQueryPlanParser

        return QuestDBQueryPlanParser()

    def get_platform_info(self, connection: Any = None) -> dict[str, Any]:
        platform_info = {
            "platform_type": "questdb",
            "platform_name": "QuestDB",
            "host": self.host,
            "pg_port": self.pg_port,
            "http_port": self.http_port,
            "dialect": QUESTDB_DIALECT,
            "configuration": {
                "database": self.database,
                "loading_method": self.loading_method,
                "partition_by": self.partition_by,
                "ilp_port": self.ilp_port,
            },
        }

        if connection:
            try:
                cursor = connection.cursor()

                cursor.execute("SELECT build")
                version_row = cursor.fetchone()
                if version_row:
                    platform_info["version"] = str(version_row[0])

                cursor.close()
            except Exception as e:
                self.logger.debug(f"Could not get QuestDB version: {e}")
                platform_info["version"] = "unknown"

        return platform_info

    def check_database_exists(self, **connection_config) -> bool:
        try:
            conn = self._open_connection()
            cursor = conn.cursor()
            cursor.execute("SELECT 1")
            cursor.fetchone()
            cursor.close()
            conn.close()
            return True
        except Exception as e:
            return self._existence_check_failed(e)

    def get_database_path(self, **connection_config) -> str | None:
        return None

    def table_exists(self, connection: Any, table_name: str) -> bool:
        if not self._validate_identifier(table_name):
            return False

        try:
            cursor = connection.cursor()
            cursor.execute("SELECT table_name FROM tables() WHERE table_name = %s", (table_name,))
            result = cursor.fetchone()
            cursor.close()
            return result is not None
        except Exception:
            return False

    def _get_existing_tables(self, connection: Any) -> list[str]:
        cursor = connection.cursor()
        try:
            cursor.execute("SELECT table_name FROM tables()")
            return [row[0].lower() for row in cursor.fetchall()]
        finally:
            cursor.close()

    def drop_table(self, connection: Any, table_name: str) -> None:
        if not self._validate_identifier(table_name):
            self.logger.warning(f"Invalid table identifier: {table_name}")
            return

        try:
            cursor = connection.cursor()
            self.log_notice(f'Dropping table if it exists: "{table_name}"')
            cursor.execute(f'DROP TABLE IF EXISTS "{table_name}"')
            cursor.close()
        except Exception as e:
            self.logger.warning(f"Failed to drop table {table_name}: {e}")


def _ilp_escape_measurement(measurement: str) -> str:
    return measurement.replace(",", r"\,").replace(" ", r"\ ").replace("=", r"\=")


def _ilp_escape_tag_key(key: str) -> str:
    return key.replace(",", r"\,").replace("=", r"\=").replace(" ", r"\ ")


def _ilp_str(value: str) -> Any:
    import pyarrow as pa

    return pa.scalar(value)


def _ilp_field_values(key: str, values: Any) -> Any:
    import pyarrow as pa
    import pyarrow.compute as pc

    is_int = pc.match_substring_regex(values, r"^[+-]?[0-9]{1,18}$")
    is_float = pc.match_substring_regex(
        values, r"(?i)^[+-]?(([0-9]+\.?[0-9]*|\.[0-9]+)(e[+-]?[0-9]+)?|inf|infinity|nan)$"
    )
    as_int = pc.cast(pc.if_else(is_int, values, "0"), pa.int64())
    int_token = pc.if_else(is_int, pc.binary_join_element_wise(pc.cast(as_int, pa.string()), "i", ""), None)
    as_float = pc.cast(pc.if_else(is_float, values, "0"), pa.float64())
    float_token = pc.if_else(is_float, pc.cast(as_float, pa.string()), None)
    quoted = pc.binary_join_element_wise(
        '"', pc.replace_substring(pc.replace_substring(values, "\\", "\\\\"), '"', '\\"'), '"', ""
    )
    token = pc.coalesce(int_token, float_token, quoted)
    part = pc.binary_join_element_wise(
        ",", _ilp_str(_ilp_escape_tag_key(key) + "="), token, "", null_handling="emit_null"
    )
    return pc.fill_null(part, "")


def _ilp_epoch_seconds(name: str, values: Any) -> Any:
    import pyarrow as pa
    import pyarrow.compute as pc

    parsed = pc.coalesce(
        *(
            pc.strptime(values, fmt, unit="s", error_is_null=True)
            for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S")
        )
    )
    unparsed = pc.filter(values, pc.and_(pc.is_valid(values), pc.is_null(parsed)))
    if len(unparsed):
        raise ValueError(f"Column '{name}' holds a value that is not a date or timestamp: {unparsed[0].as_py()!r}")
    return pc.cast(parsed, pa.int64())


def _ilp_epoch_ns(name: str, values: Any) -> Any:
    import pyarrow as pa
    import pyarrow.compute as pc

    return pc.cast(pc.multiply(_ilp_epoch_seconds(name, values), 1_000_000_000), pa.string())


def _ilp_timestamp_field(key: str, values: Any) -> Any:
    import pyarrow as pa
    import pyarrow.compute as pc

    micros = pc.cast(pc.multiply(_ilp_epoch_seconds(key, values), 1_000_000), pa.string())
    part = pc.binary_join_element_wise(
        ",", _ilp_str(_ilp_escape_tag_key(key) + "="), micros, "t", "", null_handling="emit_null"
    )
    return pc.fill_null(part, "")


def _ilp_lines_from_strings(
    measurement: str,
    column_names: list[str],
    columns: list[Any],
    ts_column: str | None,
    timestamp_columns: frozenset[str] = frozenset(),
    decimal_columns: frozenset[str] = frozenset(),
) -> Any:
    import pyarrow as pa
    import pyarrow.compute as pc

    field_parts = []
    timestamp = None
    for name, column in zip(column_names, columns):
        trimmed = pc.utf8_trim_whitespace(column)
        values = pc.if_else(pc.equal(trimmed, ""), None, trimmed)
        if ts_column and name == ts_column:
            timestamp = _ilp_epoch_ns(name, values)
            continue
        if name in decimal_columns:
            if pc.any(pc.invert(pc.match_substring_regex(values, r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)$"))).as_py():
                raise ValueError(f"Invalid DECIMAL value for {name}")
            token = pc.binary_join_element_wise(_ilp_str(f",{_ilp_escape_tag_key(name)}="), values, "d", "")
            field_parts.append(pc.fill_null(token, ""))
            continue
        if name in timestamp_columns:
            field_parts.append(_ilp_timestamp_field(name, values))
            continue
        field_parts.append(_ilp_field_values(name, values))

    rows = len(columns[0])
    fields = pc.utf8_slice_codeunits(pc.binary_join_element_wise(*field_parts, ""), 1)
    if timestamp is None:
        suffix = pa.array([""] * rows, type=pa.string())
    else:
        suffix = pc.fill_null(pc.binary_join_element_wise(" ", timestamp, "", null_handling="emit_null"), "")
    lines = pc.binary_join_element_wise(_ilp_str(_ilp_escape_measurement(measurement) + " "), fields, suffix, "")
    return pc.filter(lines, pc.not_equal(fields, ""))


def _ilp_line_batches(
    measurement: str,
    column_names: list[str],
    path: Path,
    delimiter: str,
    ts_column: str | None,
    timestamp_columns: frozenset[str] = frozenset(),
    decimal_columns: frozenset[str] = frozenset(),
) -> Iterator[Any]:
    import pyarrow as pa
    import pyarrow.csv as pacsv

    width = len(column_names)
    with open(path, encoding="utf-8", newline="") as stream:
        first = next(csv.reader([stream.readline()], delimiter=delimiter), [])
    if len(first) == width + 1 and not first[-1]:
        width += 1
    names = column_names + ["__trailing"] if width > len(column_names) else column_names
    salvage: list[str] = []

    def keep_neighbor_width(row: Any) -> str:
        if row.actual_columns in (len(column_names), len(column_names) + 1):
            salvage.append(row.text)
        return "skip"

    reader = pacsv.open_csv(
        path,
        read_options=pacsv.ReadOptions(column_names=names),
        parse_options=pacsv.ParseOptions(
            delimiter=delimiter, newlines_in_values=True, invalid_row_handler=keep_neighbor_width
        ),
        convert_options=pacsv.ConvertOptions(
            column_types={name: pa.string() for name in names}, strings_can_be_null=False, null_values=[]
        ),
    )

    def emit(columns: list[Any]) -> Any:
        return _ilp_lines_from_strings(
            measurement, column_names, columns[: len(column_names)], ts_column, timestamp_columns, decimal_columns
        )

    for batch in reader:
        if batch.num_rows:
            yield emit(batch.columns)
        if salvage:
            rows = [
                row[: len(column_names)]
                for row in csv.reader(salvage, delimiter=delimiter)
                if len(row) == len(column_names) or (len(row) == len(column_names) + 1 and not row[-1])
            ]
            salvage.clear()
            if rows:
                yield emit([pa.array(list(col), type=pa.string()) for col in zip(*rows)])


def _build_questdb_config(
    platform: str,
    options: dict[str, Any],
    overrides: dict[str, Any],
    info: Any,
) -> Any:
    import os

    from benchbox.core.schemas import DatabaseConfig

    merged: dict[str, Any] = {}
    merged.update(options)
    merged.update(overrides)

    name = info.display_name if info else "QuestDB"
    driver_package = info.driver_package if info else "psycopg"

    config_dict: dict[str, Any] = {
        "type": "questdb",
        "name": name,
        "options": merged,
        "driver_package": driver_package,
        "driver_version": overrides.get("driver_version") or options.get("driver_version"),
        "driver_auto_install": bool(overrides.get("driver_auto_install", options.get("driver_auto_install", False))),
        "host": merged.get("host") or os.environ.get("QUESTDB_HOST", "localhost"),
        "pg_port": int(merged.get("pg_port") or os.environ.get("QUESTDB_PG_PORT", "8812")),
        "http_port": int(merged.get("http_port") or os.environ.get("QUESTDB_HTTP_PORT", "9000")),
        "ilp_port": int(merged.get("ilp_port") or os.environ.get("QUESTDB_ILP_PORT", "9009")),
        "username": merged.get("username") or os.environ.get("QUESTDB_USER", "admin"),
        "password": merged.get("password") or os.environ.get("QUESTDB_PASSWORD", "quest"),
        "database": merged.get("database") or os.environ.get("QUESTDB_DATABASE", "qdb"),
        "loading_method": merged.get("loading_method", "rest"),
    }
    return DatabaseConfig(**config_dict)
