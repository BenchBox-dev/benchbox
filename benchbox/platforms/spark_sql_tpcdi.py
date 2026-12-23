from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from benchbox.core.tpcdi.database_hooks import ReplacingHooks, Rows, bind_named_parameters


class SparkSQLTPCDIHooks(ReplacingHooks):
    quote = "`"
    backslash_escapes = True
    text_type = "STRING"
    table_using = " USING delta"
    column_types: Mapping[str, str] = {"VARCHAR": "STRING", "TIME": "STRING"}

    def staging_suffix(self, columns: Sequence[str]) -> str:
        return self.table_using

    def clone_statements(self, table: str, clone: str) -> list[str]:
        drop, create = super().clone_statements(table, clone)
        return [drop, create.replace(f"CREATE TABLE {clone} AS", f"CREATE TABLE {clone}{self.table_using} AS")]

    def open_visibility_connection(self, connection: Any) -> Any:
        return self.shared_visibility_connection(connection)

    def run(self, raw: Any, sql: str, parameters: Mapping[str, Any] | None = None) -> Rows:
        if parameters:
            sql = bind_named_parameters(sql, parameters, backslash_escapes=self.backslash_escapes)
        frame = raw.sql(sql)
        return Rows(frame.collect())
