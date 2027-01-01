import cProfile
import io
import pstats
import sys
import time
import warnings
from pathlib import Path

import duckdb
import pyarrow.parquet as pq

root, label = sys.argv[1:3]
sys.path.insert(0, root)
warnings.filterwarnings("ignore")

from benchbox.core.dataframe import pandas_ops
from benchbox.core.equivalence.dataframe_surface import materialize_rows
from benchbox.core.tpch.benchmark import TPCHBenchmark
from benchbox.core.tpch.dataframe_queries import get_query
from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter

if not pandas_ops.__file__.startswith(root):
    raise SystemExit(f"imported {pandas_ops.__file__}, not {root}")
folder = Path("/tmp/tpch-text")
if not folder.exists():
    folder.mkdir()
    with duckdb.connect() as connection:
        for statement in ("install tpch", "load tpch", "call dbgen(sf=1)"):
            connection.sql(statement)
        for (table,) in connection.sql("select table_name from information_schema.tables").fetchall():
            connection.sql(f"copy (from {table} limit 0) to '{folder}/{table}.parquet' (format parquet)")
            connection.sql(f"copy {table} to '{folder}/{table}.tbl' (format csv, delimiter '|', header false)")
adapter = PandasDataFrameAdapter()
context = adapter.create_context()
benchmark = TPCHBenchmark(scale_factor=1.0)
for path in sorted(folder.glob("*.parquet")):
    names = pq.read_schema(path).names
    text = path.with_suffix(".tbl")
    adapter.load_table(context, path.stem, [text], column_names=names, delimiter="|", benchmark=benchmark)


def run(query_id):
    result = get_query(query_id).get_impl_for_family("pandas")(context)
    return materialize_rows(pandas_ops.materialize_result(getattr(result, "native", result)))


for query_id in ("Q1", "Q18", "Q19", "Q21", "Q20", "Q17", "Q6", "Q7"):
    times = []
    for _ in range(3):
        started = time.perf_counter()
        run(query_id)
        times.append(time.perf_counter() - started)
    print(f"TIME {label} {query_id} {min(times):.2f}", flush=True)
    profile = cProfile.Profile()
    profile.runcall(run, query_id)
    text = io.StringIO()
    pstats.Stats(profile, stream=text).sort_stats("tottime").print_stats(9)
    for line in text.getvalue().splitlines()[7:17]:
        if line.strip():
            print(f"PROF {label} {query_id} {line.strip()[:170]}", flush=True)
