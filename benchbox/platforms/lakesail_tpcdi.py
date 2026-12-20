from __future__ import annotations

from benchbox.platforms.spark_sql_tpcdi import SparkSQLTPCDIHooks


class LakeSailTPCDIHooks(SparkSQLTPCDIHooks):
    platform = "lakesail"
    reversible_swap = False

    swaps_by_rename = False

    def swap_statements(self, table: str, clone: str) -> list[str]:
        return [f"CREATE OR REPLACE TABLE {table} AS SELECT * FROM {clone}"]
