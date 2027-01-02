# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import re
import time
from collections.abc import Sequence
from typing import Any

from benchbox.core.results.timer_scope import outside_query_timer
from benchbox.utils.clock import elapsed_seconds, mono_time

from .base.config_utils import (
    POSTGRES_CONNECTION_PLATFORM_FIELDS,
    POSTGRES_FAMILY_BASE_OPTIONS,
    make_platform_config_builder,
)
from .postgresql import (
    POSTGRES_DIALECT,
    PostgreSQLAdapter,
    _add_postgres_compatible_arguments,
    _build_postgres_connection_kwargs,
)

CEDARDB_DEFAULT_PORT = 5432
_CEDARDB_RELEASE_TAG = re.compile(r"\bv\d{4}-\d{2}-\d{2}\b")
_CEDARDB_NAMED_VERSION = re.compile(r"\bCedarDB\s+v?(\S+)", re.IGNORECASE)
_DATABASE_IN_USE = "connections rely on it"
_DATABASE_IN_USE_WAIT_SECONDS = 10.0
_DATABASE_IN_USE_RETRY_SECONDS = 0.25


def _drop_when_unused(cursor: Any, db_name: str) -> None:
    started = mono_time()
    while True:
        try:
            cursor.execute(f'DROP DATABASE IF EXISTS "{db_name}"')
            return
        except Exception as error:
            if _DATABASE_IN_USE not in str(error) or elapsed_seconds(started) >= _DATABASE_IN_USE_WAIT_SECONDS:
                raise
        time.sleep(_DATABASE_IN_USE_RETRY_SECONDS)


def parse_cedardb_version(version_string: str) -> str:
    text = version_string.strip()
    release = _CEDARDB_RELEASE_TAG.search(text)
    if release is not None:
        return release.group(0)
    named = _CEDARDB_NAMED_VERSION.search(text)
    if named is not None:
        return named.group(1).strip("(),;")
    return text


class CedarDBAdapter(PostgreSQLAdapter):
    execution_partitioning_supported = True
    partitioning_generator_platform = "cedardb"
    partitioning_conflicts_with_keys = False
    forced_partition_strategy = "HASH"
    post_load_index_cluster_supported = False
    supports_refresh_functions = True
    supports_extensions = False
    plan_capture_phase_eligible = True
    explain_analyze_options = ("ANALYZE",)

    def tpcdi_hooks(self) -> Any:
        if type(self) is not CedarDBAdapter:
            return None
        from benchbox.platforms.postgresql_tpcdi import CedarDBTPCDIHooks

        return CedarDBTPCDIHooks(self)

    @property
    def platform_name(self) -> str:
        return "CedarDB"

    def get_query_plan_parser(self):
        from benchbox.core.query_plans.parsers.cedardb import CedarDBQueryPlanParser

        return CedarDBQueryPlanParser()

    tpcds_query_target = "cedardb"

    def get_target_dialect(self) -> str:
        return POSTGRES_DIALECT

    @staticmethod
    def add_cli_arguments(parser) -> None:
        if not hasattr(parser, "add_argument"):
            return
        try:
            _add_postgres_compatible_arguments(
                parser,
                prefix="cedardb",
                platform_label="CedarDB",
            )
        except Exception as e:
            import logging

            logging.getLogger(__name__).debug("Failed to register CedarDB CLI arguments: %s", e)

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> CedarDBAdapter:
        adapter_config = _build_postgres_connection_kwargs(config, default_port=CEDARDB_DEFAULT_PORT)
        return cls(**adapter_config)

    def prepare_sql_for_execution(self, sql: str) -> str:
        from benchbox.utils.dialect_utils import apply_rewrites_or_original

        if "/" not in sql or not self._workload_expects_true_division():
            return sql
        return apply_rewrites_or_original(
            sql,
            POSTGRES_DIALECT,
            [("decimal_division_to_double", {})],
            lambda error: self.log_very_verbose(f"Division rewrite skipped (unparseable CedarDB SQL): {error}"),
        )

    def _workload_expects_true_division(self) -> bool:
        from benchbox.core.query_catalog_base import is_native_dialect

        benchmark = getattr(self, "benchmark", None)
        if benchmark is None:
            return False
        source_dialect = getattr(benchmark, "_source_dialect", None)
        if source_dialect is None:
            source_dialect = getattr(getattr(benchmark, "_impl", None), "_source_dialect", None)
        return not (isinstance(source_dialect, str) and is_native_dialect(source_dialect, POSTGRES_DIALECT))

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
            query = self.prepare_sql_for_execution(query)
        return super().execute_query(
            connection,
            query,
            query_id,
            benchmark_type=benchmark_type,
            scale_factor=scale_factor,
            validate_row_count=validate_row_count,
            stream_id=stream_id,
        )

    def get_platform_info(self, connection: Any = None) -> dict[str, Any]:
        platform_info = super().get_platform_info(connection)

        platform_info["platform_type"] = "cedardb"
        platform_info["platform_name"] = "CedarDB"

        if connection:
            try:
                connection.rollback()
                cursor = connection.cursor()

                cursor.execute("SELECT version()")
                result = cursor.fetchone()
                if result and result[0]:
                    platform_info["cedardb_version_string"] = result[0]
                    platform_info["platform_version"] = parse_cedardb_version(str(result[0]))

                cursor.close()
            except Exception as e:
                self.logger.debug(f"Error getting CedarDB version info: {e}")

        return platform_info

    def enforced_primary_key_tables(self, connection: Any, tables: Sequence[str]) -> list[str]:
        try:
            return super().enforced_primary_key_tables(connection, tables)
        except Exception:
            connection.rollback()
        rows = connection.execute(
            "SELECT DISTINCT table_name FROM information_schema.table_constraints "
            "WHERE constraint_type = 'PRIMARY KEY' AND table_schema = current_schema()"
        ).fetchall()
        wanted = {table.lower() for table in tables}
        return sorted(name.lower() for (name,) in rows if name.lower() in wanted)

    def configure_for_benchmark(self, connection: Any, benchmark_type: str) -> None:
        if not self.tuning_enabled:
            return

        import psycopg

        cursor = connection.cursor()
        guc_statements = []
        if benchmark_type == "olap":
            guc_statements = [
                "SET enable_seqscan = on",
                "SET enable_hashjoin = on",
                "SET enable_mergejoin = on",
                "SET cpu_tuple_cost = 0.01",
            ]
        elif benchmark_type == "oltp":
            guc_statements = ["SET synchronous_commit = on"]

        for stmt in guc_statements:
            try:
                cursor.execute(stmt)
                connection.commit()
            except (psycopg.Error, Exception):
                connection.rollback()
                self.logger.debug(f"Skipping unsupported GUC in CedarDB: {stmt}")
        cursor.close()

    _strip_tpc_trailing_pipe: bool = False

    def _copy_options_for_tpc(self, delimiter: str) -> str:
        return f"FORMAT csv, DELIMITER '{delimiter}', NULL ''"

    def drop_database(
        self,
        schema: str | None = None,
        catalog: str | None = None,
        database: str | None = None,
        **_kwargs,
    ) -> None:
        import psycopg

        db_name = database or self.database
        if not self._validate_identifier(db_name):
            raise ValueError(f"Invalid database identifier: {db_name}")

        try:
            admin_params = self._get_connection_params(database=self.admin_database)
            admin_conn = psycopg.connect(**admin_params)
            admin_conn.autocommit = True
            admin_cursor = admin_conn.cursor()
            admin_cursor.execute("SELECT 1 FROM pg_database WHERE datname = %s", (db_name,))
            if not admin_cursor.fetchone():
                admin_cursor.close()
                admin_conn.close()
                return
            admin_cursor.close()
            admin_conn.close()

            db_params = self._get_connection_params(database=db_name)
            db_conn = psycopg.connect(**db_params)
            db_conn.autocommit = True
            db_cursor = db_conn.cursor()

            db_cursor.execute(
                """
                SELECT schema_name FROM information_schema.schemata
                WHERE schema_name NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
                  AND schema_name NOT LIKE 'pg_temp%'
                  AND schema_name NOT LIKE 'pg_toast%'
                """
            )
            schemas = [row[0] for row in db_cursor.fetchall()]

            for s in schemas:
                db_cursor.execute(
                    """
                    SELECT table_name FROM information_schema.tables
                    WHERE table_schema = %s AND table_type = 'BASE TABLE'
                    """,
                    (s,),
                )
                tables = [row[0] for row in db_cursor.fetchall()]
                for t in tables:
                    self.log_notice(f'Dropping table if it exists: "{s}"."{t}"')
                    db_cursor.execute(f'DROP TABLE IF EXISTS "{s}"."{t}"')

                db_cursor.execute(f'DROP SCHEMA IF EXISTS "{s}"')
                self.logger.info(f'Dropped schema (if existed): "{s}"')

            db_cursor.close()
            db_conn.close()

            admin_conn2 = psycopg.connect(**admin_params)
            admin_conn2.autocommit = True
            admin_cursor2 = admin_conn2.cursor()
            _drop_when_unused(admin_cursor2, db_name)
            admin_cursor2.close()
            admin_conn2.close()
            self.logger.info(f"Dropped database: {db_name}")
        except Exception as e:
            self.logger.warning(f"Failed to drop database {db_name}: {e}")
            raise

    _supported_tuning_type_names = ("PARTITIONING", "PRIMARY_KEYS", "FOREIGN_KEYS")


_build_cedardb_config = make_platform_config_builder(
    "cedardb",
    __name__,
    "CedarDB",
    "psycopg",
    (*POSTGRES_CONNECTION_PLATFORM_FIELDS, "schema"),
    base_options={"schema": "public"},
    field_defaults={**POSTGRES_FAMILY_BASE_OPTIONS, "port": CEDARDB_DEFAULT_PORT},
    consume_explicit_options=True,
)
