from __future__ import annotations

import re
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any

from benchbox.core.tpcdi.hooks import TPCDIHooks
from benchbox.core.tpcdi.platform_profile import SHARED_APPEND_TABLE
from benchbox.platforms.clickhouse.statements import (
    CREATE_PLAIN,
    CREATE_READY,
    DROP,
    prepare_clickhouse_statements,
    table_lifecycle,
)
from benchbox.sql_compat.rules.ddl_optimize.clickhouse_ddl_rewrites import LOWERCASE_IDENTIFIERS
from benchbox.utils.compression import DEFAULT_OUTPUT_COMPRESSION_TYPE
from benchbox.utils.dialect_utils import apply_rewrite

if TYPE_CHECKING:
    import pyarrow as pa

    from benchbox.core.tpcdi.etl.ingest_spec import IngestSpec

PLATFORM = "clickhouse-local"
TPCDI_BENCHMARK_ID = "tpcdi"
SESSION_SETTINGS = {"session_timezone": "UTC", "join_use_nulls": 1}
_CREATE_TABLE = re.compile(r"^\s*CREATE\s+TABLE\b", re.IGNORECASE)
_DROP_TABLE = re.compile(r"^\s*DROP\s+TABLE\b", re.IGNORECASE)
_SQL_TYPES = {
    "VARCHAR": "String",
    "BOOLEAN": "Bool",
    "SMALLINT": "Int16",
    "INTEGER": "Int32",
    "BIGINT": "Int64",
    "DATE": "Date32",
    "TIME": "Time",
    "TIMESTAMP": "DateTime64(6)",
}
WIDE_DECIMAL_PRECISION = 18
REBUILD_SUFFIX = "__rebuilt"
_DECIMAL = re.compile(r"^DECIMAL\((\d+),\s*(\d+)\)$")


def _column_type(sql_type: str) -> str:
    decimal = _DECIMAL.match(sql_type)
    base = f"Decimal({max(int(decimal[1]), WIDE_DECIMAL_PRECISION)}, {decimal[2]})" if decimal else _SQL_TYPES[sql_type]
    return f"Nullable({base})"


def _client(connection: Any) -> Any:
    return connection.client if isinstance(connection, _WriterSession) else connection


def _literal(text: str) -> str:
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


class _WriterSession:
    def __init__(self, client: Any):
        self.client = client

    def execute(self, sql: str, parameters: Mapping[str, Any] | None = None) -> Any:
        folded = apply_rewrite("lowercase_identifiers", sql, "clickhouse", patterns=[r"^.*$"])
        return self.client.execute(folded, dict(parameters) if parameters else None)


class _VisibilitySession:
    def __init__(self, client: Any):
        self.client = client

    def close(self) -> None:
        self.client.close()


def _as_declared(client: Any, table: str, clone: str) -> str:
    declared = client.execute(f"DESCRIBE {table}")
    if client.execute(f"DESCRIBE {clone}") == declared:
        return clone
    relation = f"{clone}__declared"
    client.execute(f"DROP TABLE IF EXISTS {relation}")
    client.execute(f"CREATE TABLE {relation} AS {table}")
    try:
        client.execute(f"INSERT INTO {relation} SELECT * FROM {clone} SETTINGS insert_null_as_default = 0")
    except BaseException:
        client.execute(f"DROP TABLE {relation}")
        raise
    return relation


class ClickHouseLocalTPCDIHooks(TPCDIHooks):
    platform = PLATFORM

    def __init__(self, adapter: Any) -> None:
        self._adapter = adapter
        self._visibility_lock = Lock()

    def harness_settings(self) -> Mapping[str, str | int]:
        return SESSION_SETTINGS

    def prepare_session(self, connection: Any) -> None:
        from benchbox.core.run_service import RunRefusedError

        config = self._adapter.user_tuning_configuration()
        requested = config.platform_optimizations.clickhouse_settings if config else {}
        for setting, value in self.harness_settings().items():
            if setting in requested and requested[setting] != value and str(requested[setting]) != str(value):
                raise RunRefusedError(f"TPC-DI requires {setting}={value}; remove the conflicting ClickHouse setting.")
        for setting, value in self.harness_settings().items():
            connection.execute(f"SET {setting} = {_literal(value) if isinstance(value, str) else value}")

    def writer_session(self, connection: Any) -> _WriterSession:
        return _WriterSession(connection)

    def visibility_session(self, connection: Any) -> _VisibilitySession:
        client = self._adapter.new_stream_connection(connection, benchmark_type=TPCDI_BENCHMARK_ID)
        self.prepare_session(client)
        return _VisibilitySession(client)

    def execute(self, connection: Any, sql: str, parameters: Mapping[str, Any] | None = None) -> Any:
        bound = dict(parameters) if parameters else None
        if isinstance(connection, _WriterSession):
            return self._run(connection.client, sql, bound)
        if isinstance(connection, _VisibilitySession):
            with self._visibility_lock:
                return self._run(connection.client, sql, bound)
        return self._run(connection, sql, bound)

    @staticmethod
    def _run(client: Any, sql: str, bound: dict[str, Any] | None) -> Any:
        if any(
            event[0] in (CREATE_READY, CREATE_PLAIN, DROP) and event[1].endswith(REBUILD_SUFFIX)
            for event in table_lifecycle(sql)
        ):
            return client.execute(sql, bound)
        result = None
        dropping_table = _DROP_TABLE.match(sql)
        if dropping_table or _CREATE_TABLE.match(sql):
            folded = apply_rewrite(LOWERCASE_IDENTIFIERS, sql, "clickhouse", patterns=[r"^.*$"])
            statements = [sql, folded] if dropping_table else [folded]
        else:
            statements = [sql]
        for statement in dict.fromkeys(statements):
            for prepared in prepare_clickhouse_statements(statement):
                result = client.execute(prepared, bound)
        return result

    def load_files(self, connection: Any, relation: str, spec: IngestSpec, paths: Sequence[str]) -> None:
        client = _client(connection)
        if not paths:
            raise FileNotFoundError(f"No input matches {spec.parameter}")
        columns = [(name.lower(), _column_type(sql_type)) for name, sql_type in spec.columns]
        definition = [f"{name} {column_type}" for name, column_type in columns]
        if spec.filename:
            definition.append("filename String")
        client.execute(f"CREATE TABLE {relation} ({', '.join(definition)}) ENGINE = MergeTree ORDER BY tuple()")
        structure = _literal(", ".join(f"{name} {column_type}" for name, column_type in columns))
        double_quotes = spec.quote == '"'
        single_quotes = spec.quote == "'"
        settings = [
            f"format_csv_delimiter = {_literal(spec.delimiter)}",
            f"format_csv_allow_double_quotes = {int(double_quotes)}",
            f"format_csv_allow_single_quotes = {int(single_quotes)}",
            "input_format_csv_allow_variable_number_of_columns = 1",
            "input_format_csv_trim_whitespaces = 0",
            f"input_format_csv_skip_first_lines = {int(spec.header)}",
        ]
        if spec.null_string is not None:
            settings.append(f"format_csv_null_representation = {_literal(spec.null_string)}")
        names = ", ".join(name for name, _ in columns)
        for path in paths:
            tagged = f", {_literal(path)} AS filename" if spec.filename else ""
            source = (
                f"file({_literal(path)}, 'Parquet')"
                if path.endswith(".parquet")
                else f"file({_literal(path)}, 'CSV', {structure}) SETTINGS {', '.join(settings)}"
            )
            client.execute(f"INSERT INTO {relation} SELECT {names}{tagged} FROM {source}")

    def load_arrow(self, connection: Any, relation: str, table: pa.Table) -> None:
        client = _client(connection)
        import pyarrow.parquet as parquet

        definition = ", ".join(f"{name} Nullable(String)" for name in table.column_names)
        client.execute(f"CREATE TABLE {relation} ({definition}) ENGINE = MergeTree ORDER BY tuple()")
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "source.parquet"
            parquet.write_table(table, path, compression=DEFAULT_OUTPUT_COMPRESSION_TYPE)
            client.execute(f"INSERT INTO {relation} SELECT * FROM file({_literal(str(path))}, 'Parquet')")

    def clone_table(self, connection: Any, table: str, clone: str) -> None:
        client = _client(connection)
        source = table.lower()
        client.execute(f"DROP TABLE IF EXISTS {clone}")
        client.execute(f"CREATE TABLE {clone} AS {source}")
        if source != SHARED_APPEND_TABLE:
            client.execute(f"INSERT INTO {clone} SELECT * FROM {source}")

    def publish(self, connection: Any, swaps: Mapping[str, str]) -> None:
        client = _client(connection)
        declared: dict[str, str] = {}
        try:
            for table, clone in swaps.items():
                if table.lower() != SHARED_APPEND_TABLE:
                    declared[table.lower()] = _as_declared(client, table.lower(), clone)
            with self._visibility_lock:
                exchanged = []
                try:
                    for table, relation in declared.items():
                        exchange = f"EXCHANGE TABLES {table} AND {relation}"
                        client.execute(exchange)
                        exchanged.append(exchange)
                    for table, clone in swaps.items():
                        if table.lower() == SHARED_APPEND_TABLE:
                            client.execute(f"INSERT INTO {SHARED_APPEND_TABLE} SELECT * FROM {clone}")
                except BaseException:
                    for exchange in reversed(exchanged):
                        client.execute(exchange)
                    raise
        finally:
            for relation in set(declared.values()).difference(swaps.values()):
                self.drop_table(connection, relation)
        for clone in swaps.values():
            self.drop_table(connection, clone)

    def drop_table(self, connection: Any, table: str) -> None:
        client = _client(connection)
        client.execute(f"DROP TABLE IF EXISTS {table}")
        client.execute(f"DROP TABLE IF EXISTS {table}{REBUILD_SUFFIX}")

    def export_arrow(self, connection: Any, table: str) -> Any:
        client = _client(connection)
        import pyarrow as pa

        arrow = client.execute_arrow(f"SELECT * FROM {table.lower()}")
        naive = [
            pa.field(field.name, pa.timestamp(field.type.unit), field.nullable)
            if pa.types.is_timestamp(field.type)
            else field
            for field in arrow.schema
        ]
        return arrow.cast(pa.schema(naive))
