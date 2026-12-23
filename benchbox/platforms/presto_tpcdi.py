from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from benchbox.core.tpcdi.profile_columns import table_column_types
from benchbox.platforms.trino_tpcdi import TrinoTPCDIHooks

_STAGING_COPY = re.compile(r"\s*INSERT INTO (\w+) SELECT \* FROM (\w+)\s*")


class PrestoTPCDIHooks(TrinoTPCDIHooks):
    platform = "presto"
    insert_batch_rows = 100

    def run(self, raw: Any, sql: str, parameters: Mapping[str, Any] | None = None) -> Any:
        copy = _STAGING_COPY.fullmatch(sql)
        if copy:
            columns = next(types for name, types in table_column_types().items() if name.lower() == copy[1].lower())
            casts = ", ".join(f"CAST({name} AS {sql_type}) AS {name}" for name, sql_type in columns.items())
            sql = f"INSERT INTO {copy[1]} SELECT {casts} FROM {copy[2]}"
        return super().run(raw, sql, parameters)

    def value_literal(self, value: str | None, sql_type: str) -> str:
        literal = super().value_literal(value, sql_type)
        upper = sql_type.upper()
        if value is None or not (upper == "SMALLINT" or upper.startswith("DECIMAL")):
            return literal
        return f"CAST({literal} AS {upper})"
