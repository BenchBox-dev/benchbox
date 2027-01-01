from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

import pyarrow as pa

from benchbox.core.tpcdi.dataframe.delta_warehouse import DELTA_TABLES, DeltaWarehouse
from benchbox.core.tpcdi.hooks import TPCDIHooks, TPCDIRuntime
from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.core.tpcdi.schema import TPCDISchemaManager

AUDIT_ENGINE_PROFILE = "duckdb"
DELTA_EXTENSION_STATEMENTS = ("INSTALL delta", "LOAD delta")
DUCKDB_MESSAGES_STATEMENT = "INSERT INTO DImessages SELECT * FROM {relation}"


def _quoted(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def open_connection() -> Any:
    import duckdb

    return duckdb.connect()


class DuckDBExportSession:
    def __init__(self, warehouse: DeltaWarehouse, environment: Mapping[str, str | int] | None = None) -> None:
        profile = profile_for(AUDIT_ENGINE_PROFILE)
        assert profile is not None
        self.runtime = TPCDIRuntime(profile, TPCDIHooks())
        self._environment = {name: str(value) for name, value in (environment or {}).items()}
        self._previous = {name: os.environ.get(name) for name in self._environment}
        os.environ.update(self._environment)
        self.connection = None
        try:
            self.connection = open_connection()
            for statement in DELTA_EXTENSION_STATEMENTS:
                self.connection.execute(statement)
            schema = TPCDISchemaManager()
            for statement in schema.get_create_table_ddl(profile.dialect, profile):
                self.connection.execute(statement)
            for table in DELTA_TABLES:
                self._expose(table, warehouse)
        except BaseException:
            self.close()
            raise

    def _expose(self, table: str, warehouse: DeltaWarehouse) -> None:
        columns = self.connection.execute(f"DESCRIBE {table}").fetchall()
        projection = ", ".join(
            f"CAST({_quoted(name)} AS {sql_type}) AS {_quoted(name)}" for name, sql_type, *_ in columns
        )
        self.connection.execute(f"DROP TABLE {table}")
        self.connection.execute(
            f"CREATE VIEW {table} AS SELECT {projection} FROM delta_scan({_literal(str(warehouse.path(table)))})"
        )

    def append_messages(self, messages: pa.Table) -> None:
        cursor = self.connection.cursor()
        try:
            cursor.register("incoming_messages", messages)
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
        try:
            if self.connection is not None:
                self.connection.close()
        finally:
            for name, value in self._previous.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value


class ExportHooks(TPCDIHooks):
    def __init__(self, platform: str, session: DuckDBExportSession) -> None:
        self.platform = platform
        self._session = session

    def export_arrow(self, connection: Any, table: str) -> Any:
        return self._session.export_arrow(table)
