from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from threading import RLock
from typing import Any

from benchbox.core.tpcdi.database_hooks import bind_named_parameters, sql_literal
from benchbox.core.tpcdi.platform_profile import SHARED_APPEND_TABLE
from benchbox.platforms.shadow_publication_tpcdi import Rows, ShadowPublicationHooks

_SHARED_APPEND_INSERT = re.compile(rf"\bINSERT\s+INTO\s+{SHARED_APPEND_TABLE}\b", re.IGNORECASE)


class SparkSQLTPCDIHooks(ShadowPublicationHooks):
    quote = "`"
    text_type = "STRING"
    table_using = " USING delta"
    column_types: Mapping[str, str] = {"VARCHAR": "STRING", "TIME": "STRING", "TIMESTAMP": "TIMESTAMP_NTZ"}

    def __init__(self, adapter: Any) -> None:
        super().__init__(adapter)
        self._shared_append_lock = RLock()

    def staging_suffix(self, columns: Sequence[str]) -> str:
        return self.table_using

    def execute(self, connection: Any, sql: str, parameters: Mapping[str, Any] | None = None) -> Any:
        if _SHARED_APPEND_INSERT.search(sql):
            with self._shared_append_lock:
                return super().execute(connection, sql, parameters)
        return super().execute(connection, sql, parameters)

    def run(self, raw: Any, sql: str, parameters: Mapping[str, Any] | None = None) -> Rows:
        if parameters:
            sql = bind_named_parameters(sql, parameters, sql_literal, backslash_escapes=True)
        return Rows(raw.sql(sql).collect())

    load_arrow = ShadowPublicationHooks.insert_arrow

    def restore_point(self, connection: Any, table: str) -> int:
        return self.execute(connection, f"DESCRIBE HISTORY {table} LIMIT 1").fetchone()[0]

    def restore_statement(self, table: str, point: int) -> str:
        return f"RESTORE TABLE {table} TO VERSION AS OF {point}"

    def swap_statement(self, table: str, clone: str) -> str:
        return f"INSERT OVERWRITE TABLE {table} SELECT * FROM {clone}"

    def publish(self, connection: Any, swaps: Mapping[str, str]) -> None:
        with self._shared_append_lock:
            super().publish(connection, swaps)
