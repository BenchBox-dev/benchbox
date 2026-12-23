from __future__ import annotations

from benchbox.platforms.spark_sql_tpcdi import SparkSQLTPCDIHooks


class LakeSailTPCDIHooks(SparkSQLTPCDIHooks):
    platform = "lakesail"
