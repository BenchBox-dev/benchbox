from __future__ import annotations

from benchbox.platforms.trino_tpcdi import TrinoTPCDIHooks


class PrestoTPCDIHooks(TrinoTPCDIHooks):
    platform = "presto"
    insert_batch_rows = 100

    def value_literal(self, value: str | None, sql_type: str) -> str:
        literal = super().value_literal(value, sql_type)
        upper = sql_type.upper()
        if value is None or not (upper == "SMALLINT" or upper.startswith("DECIMAL")):
            return literal
        return f"CAST({literal} AS {upper})"
