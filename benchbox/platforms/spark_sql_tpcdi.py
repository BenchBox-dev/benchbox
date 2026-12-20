from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from benchbox.core.tpcdi.database_hooks import DatabaseAPIHooks, Rows


class SparkSQLTPCDIHooks(DatabaseAPIHooks):
    quote = "`"
    backslash_escapes = True
    text_type = "STRING"
    column_types: Mapping[str, str] = {"VARCHAR": "STRING", "TIME": "STRING"}

    def open_visibility_connection(self, connection: Any) -> Any:
        return self.shared_visibility_connection(connection)

    def run(self, raw: Any, sql: str, parameters: Mapping[str, Any] | None = None) -> Rows:
        frame = raw.sql(sql, args=dict(parameters)) if parameters else raw.sql(sql)
        return Rows(frame.collect())
