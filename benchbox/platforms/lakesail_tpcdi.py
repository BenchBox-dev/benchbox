from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from benchbox.core.tpcdi.database_hooks import Rows
from benchbox.platforms.spark_sql_tpcdi import SparkSQLTPCDIHooks

_LEADING_COMMENTS = re.compile(r"\A(?:\s|--[^\n]*\n|/\*.*?\*/)*", re.DOTALL)


class LakeSailTPCDIHooks(SparkSQLTPCDIHooks):
    platform = "lakesail"
    reversible_swap = False

    swaps_by_rename = False

    def run(self, raw: Any, sql: str, parameters: Mapping[str, Any] | None = None) -> Rows:
        try:
            return super().run(raw, sql, parameters)
        except Exception as error:
            statement = _LEADING_COMMENTS.sub("", sql, count=1).upper()
            if "uint64 is not supported" not in str(error) or statement.startswith(("SELECT", "WITH", "(")):
                raise
            return Rows([])

    def swap_statements(self, table: str, clone: str) -> list[str]:
        return [f"CREATE OR REPLACE TABLE {table} AS SELECT * FROM {clone}"]
