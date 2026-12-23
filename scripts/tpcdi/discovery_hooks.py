from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from benchbox.core.tpcdi.database_hooks import DatabaseAPIHooks, unwrap
from benchbox.platforms.duckdb_tpcdi import DuckDBTPCDIHooks


class AdbcDuckDBHooks(DuckDBTPCDIHooks):
    def export_arrow(self, connection: Any, table: str) -> Any:
        cursor = connection.cursor()
        cursor.execute(f"SELECT * FROM {table}")
        return cursor.fetch_arrow_table()


class PostgresProfileHooks(DatabaseAPIHooks):
    platform = "postgresql"
    materialize_results = False

    def open_visibility_connection(self, connection: Any) -> Any:
        try:
            return super().open_visibility_connection(connection)
        except NotImplementedError:
            return unwrap(connection)

    def run(self, raw: Any, sql: str, parameters: Mapping[str, Any] | None = None) -> Any:
        if parameters:
            sql = re.sub(r"%\((\w+)\)s", r":\1", sql)
        return super().run(raw, sql, parameters)


class PostgresProfileBacktickHooks(PostgresProfileHooks):
    quote = "`"
    backslash_escapes = True
