import datetime as dt
from collections import Counter
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from probe import edge_rows
from pyspark.sql import SparkSession

from benchbox.core.tpcdi.etl.render import render_sql
from benchbox.sql_compat.rules.query_adapter.pyspark_tpcdi_rewrites import TPCDI_PROFILE

spark = SparkSession.builder.getOrCreate()
rows = [
    (
        dt.date.fromisoformat(day),
        symbol,
        Decimal(1),
        Decimal(high) if high else None,
        Decimal(low) if low else None,
        1,
        1,
    )
    for day, symbol, high, low in edge_rows()
]
spark.createDataFrame(
    rows,
    "dm_date DATE, dm_s_symb STRING, dm_close DECIMAL(8,2), dm_high DECIMAL(8,2), dm_low DECIMAL(8,2), dm_vol BIGINT, batchid INT",
).createOrReplaceTempView("DailyMarketRaw")
text = Path("benchbox/core/tpcdi/etl/historical/fact_market_history.sql").read_text(encoding="utf-8")
query = text[text.index("WITH market AS (") : text.index("),\npriced AS (")] + ") SELECT * FROM market"
rule = ("year_window_extremes_to_month_joins", {"columns": {"DailyMarketRaw": {"dm_date": "DATE"}}})
profile = replace(
    TPCDI_PROFILE,
    etl_rewrites=tuple(
        rule if name == "range_windows_to_self_join" else (name, options)
        for name, options in TPCDI_PROFILE.etl_rewrites
    ),
)
results = []
for candidate in (TPCDI_PROFILE, profile):
    sql = render_sql(query, candidate)[0]
    print(sql, flush=True)
    results.append(Counter(spark.sql(sql).collect()))
a, c = results
print(
    "rows", len(rows), "A", a.total(), "C", c.total(), "missing", (a - c).total(), "extra", (c - a).total(), flush=True
)
assert a == c and c.total() == len(rows), ((a - c).most_common(3), (c - a).most_common(3))
spark.stop()
