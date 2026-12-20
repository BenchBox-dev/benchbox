from __future__ import annotations

import os
from typing import Any

import polars as pl

from benchbox.core.tpcdi.dataframe.delta_warehouse import DELTA_TABLES, DeltaWarehouse
from benchbox.core.tpcdi.hooks import TPCDIHooks, TPCDIRuntime
from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.core.tpcdi.schema import TPCDISchemaManager

AUDIT_ENGINE_PROFILE = "duckdb"
DELTA_EXTENSION_STATEMENTS = ("INSTALL delta", "LOAD delta")
DUCKDB_MESSAGES_STATEMENT = "INSERT INTO DImessages SELECT * FROM {relation}"
DELTA_ENGINE_THREADS_ENV = "TOKIO_WORKER_THREADS"
DELTA_ENGINE_THREADS = "2"


def _quoted(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


class DuckDBExportSession:
    def __init__(self, warehouse: DeltaWarehouse) -> None:
        profile = profile_for(AUDIT_ENGINE_PROFILE)
        assert profile is not None
        self.runtime = TPCDIRuntime(profile, TPCDIHooks())
        self._previous_threads = os.environ.get(DELTA_ENGINE_THREADS_ENV)
        if self._previous_threads is None:
            os.environ[DELTA_ENGINE_THREADS_ENV] = DELTA_ENGINE_THREADS
        import duckdb

        self.connection = duckdb.connect()
        for statement in DELTA_EXTENSION_STATEMENTS:
            self.connection.execute(statement)
        schema = TPCDISchemaManager()
        for statement in schema.get_create_table_ddl(profile.dialect, profile):
            self.connection.execute(statement)
        for table in DELTA_TABLES:
            self._expose(table, warehouse)

    def _expose(self, table: str, warehouse: DeltaWarehouse) -> None:
        columns = self.connection.execute(f"DESCRIBE {table}").fetchall()
        projection = ", ".join(
            f"CAST({_quoted(name)} AS {sql_type}) AS {_quoted(name)}" for name, sql_type, *_ in columns
        )
        self.connection.execute(f"DROP TABLE {table}")
        self.connection.execute(
            f"CREATE VIEW {table} AS SELECT {projection} FROM delta_scan({_literal(str(warehouse.path(table)))})"
        )

    def append_messages(self, messages: pl.DataFrame) -> None:
        cursor = self.connection.cursor()
        try:
            cursor.register("incoming_messages", messages.to_arrow())
            cursor.execute(DUCKDB_MESSAGES_STATEMENT.format(relation="incoming_messages"))
        finally:
            cursor.close()

    def visibility_session(self) -> Any:
        return self.connection.cursor()

    def export_arrow(self, table: str) -> Any:
        cursor = self.connection.cursor()
        try:
            return cursor.sql(f"SELECT * FROM {table}").to_arrow_table()
        finally:
            cursor.close()

    def row_count(self, table: str) -> int:
        cursor = self.connection.cursor()
        try:
            return int(cursor.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
        finally:
            cursor.close()

    def close(self) -> None:
        self.connection.close()
        if self._previous_threads is None:
            os.environ.pop(DELTA_ENGINE_THREADS_ENV, None)


class ExportHooks(TPCDIHooks):
    def __init__(self, platform: str, session: DuckDBExportSession) -> None:
        self.platform = platform
        self._session = session

    def export_arrow(self, connection: Any, table: str) -> Any:
        return self._session.export_arrow(table)
