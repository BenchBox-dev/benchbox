import importlib
import json
import logging
import signal
import sys
import warnings
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

root, engine, output = sys.argv[1], sys.argv[2], Path(sys.argv[3])
sys.path.insert(0, root)
import benchbox
from benchbox.core.equivalence import cross_surface as g
from benchbox.utils.clock import elapsed_seconds, mono_time

assert Path(benchbox.__file__).is_relative_to(Path(root).resolve()), benchbox.__file__
logging.disable(logging.INFO)
warnings.filterwarnings("ignore")
ENGINES = {
    "pandas": ("pandas_df", "PandasDataFrameAdapter", "pandas"),
    "dask": ("dask_df", "DaskDataFrameAdapter", "pandas"),
    "polars": ("polars_df", "PolarsDataFrameAdapter", "expression"),
    "datafusion": ("datafusion_df", "DataFusionDataFrameAdapter", "datafusion"),
    "pyspark": ("pyspark_df", "PySparkDataFrameAdapter", "expression"),
    "lakesail": ("lakesail_df", "LakeSailDataFrameAdapter", "expression"),
}
SMALL = {"tpch", "tpcds", "ssb", "tpch_skew"}
module, adapter_class, surface = ENGINES[engine]


class TooSlow(BaseException):
    pass


class SparkResult:
    def __init__(self, table):
        self.native = table


plain_rows = g.materialize_rows
if engine in ("pyspark", "lakesail"):
    g.materialize_rows = lambda result: plain_rows(SparkResult(getattr(result, "native", result).toArrow()))


def expire(*_):
    raise TooSlow


signal.signal(signal.SIGALRM, expire)
results = {}
for name in sys.argv[4:]:
    gate = g.get_gate(name)
    scale = 0.01 if name in SMALL else gate.scale_factor
    rows = results.setdefault(name, {})
    with TemporaryDirectory(prefix="surface-") as tmp:
        data = gate.build(scale, Path(tmp) / "data")
        with closing(data.connection) as connection:
            options = {"working_dir": Path(tmp) / "work", "execution_engine": "threaded"} if engine == "dask" else {}
            loaded = importlib.import_module(f"benchbox.platforms.dataframe.{module}")
            adapter = getattr(loaded, adapter_class)(**options)
            try:
                context = adapter.load_benchmark_into_context(data.benchmark, data.data_dir, scale_factor=scale)
            except Exception as error:
                rows["load"] = f"{type(error).__name__}: {error}"[:300]
                print(engine, name, "LOAD FAILED", rows["load"], flush=True)
                continue
            for query_id in data.query_ids:
                begin = mono_time()
                statuses = {}
                signal.alarm(420)
                try:
                    found = g.find_cross_surface_divergences(
                        connection,
                        query_ids=[query_id],
                        reference_sql=data.reference_sql,
                        dataframe_query=data.dataframe_query,
                        contexts={surface: context},
                        validator=gate.build_validator(),
                        backends=(surface,),
                        order_statuses=statuses,
                    )
                    state = "match" if statuses and not found else "absent" if not found else str(found[0].detail)[:300]
                except TooSlow:
                    state = "over 420 s"
                except Exception as error:
                    state = f"{type(error).__name__}: {error}"[:300]
                finally:
                    signal.alarm(0)
                rows[str(query_id)] = state
                rows[f"{query_id} seconds"] = round(elapsed_seconds(begin), 2)
            if hasattr(adapter, "close"):
                adapter.close()
    matched = sum(value == "match" for value in rows.values())
    print(engine, name, "matched", matched, "of", sum("seconds" not in key for key in rows), flush=True)
    output.write_text(json.dumps(results, indent=1), encoding="utf-8")
output.write_text(json.dumps(results, indent=1), encoding="utf-8")
