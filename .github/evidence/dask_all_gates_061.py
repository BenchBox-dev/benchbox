import json
import logging
import os
import signal
import sys
import warnings
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, sys.argv[1])
import benchbox
from benchbox.core.equivalence import cross_surface as g
from benchbox.platforms.dataframe.benchmark_mixin import DataFrameRunOptions
from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter
from benchbox.utils.clock import elapsed_seconds, mono_time

logging.disable(logging.INFO)
warnings.filterwarnings("ignore")
LIMIT_SECONDS = 600
TEXT_ONLY = os.environ.get("TEXT_ONLY") == "1"


class TooSlow(BaseException):
    pass


def expire(*_):
    raise TooSlow


signal.signal(signal.SIGALRM, expire)
print("source", benchbox.__file__, flush=True)
names = sys.argv[2:] or list(g.GATES)
summary = {}
for name in names:
    gate = g.get_gate(name)
    scale = 0.01 if name in {"tpch", "tpcds", "ssb", "tpch_skew"} else gate.scale_factor
    with TemporaryDirectory(prefix="dask-gate-", dir="/tmp/exact") as tmp:
        started = mono_time()
        try:
            data = gate.build(scale, Path(tmp))
        except Exception as error:
            summary[name] = {"not_built": f"{type(error).__name__}: {error}"[:300]}
            print(name, summary[name], flush=True)
            continue
        with closing(data.connection) as connection:
            adapter = DaskDataFrameAdapter(working_dir=Path(tmp) / "work", execution_engine="threaded")
            try:
                loading = {"options": DataFrameRunOptions(prefer_parquet=False)} if TEXT_ONLY else {}
                context = adapter.load_benchmark_into_context(
                    data.benchmark, data.data_dir, scale_factor=scale, **loading
                )
            except Exception as error:
                summary[name] = {"load_refused": f"{type(error).__name__}: {error}"[:400]}
                print(name, summary[name], flush=True)
                adapter.close()
                continue
            matched, known, different, slow, absent, times = [], [], [], [], [], {}
            for query_id in data.query_ids:
                begin = mono_time()
                signal.alarm(LIMIT_SECONDS)
                statuses = {}
                try:
                    found = g.find_cross_surface_divergences(
                        connection,
                        query_ids=[query_id],
                        reference_sql=data.reference_sql,
                        dataframe_query=data.dataframe_query,
                        contexts={"pandas": context},
                        validator=gate.build_validator(),
                        backends=("pandas",),
                        order_statuses=statuses,
                    )
                except TooSlow:
                    slow.append(query_id)
                    continue
                finally:
                    signal.alarm(0)
                times[str(query_id)] = round(elapsed_seconds(begin), 2)
                for item in found:
                    kind = g._classification(gate.known_divergences, item)
                    (known if kind is not None else different).append(query_id)
                    print(name, query_id, "KNOWN" if kind is not None else "DIFFERENT", str(item)[:420], flush=True)
                if not found:
                    (matched if statuses else absent).append(query_id)
            adapter.close()
            summary[name] = {
                "scale": scale,
                "queries": len(list(data.query_ids)),
                "matched": len(matched),
                "known": known,
                "different": different,
                "over_limit": slow,
                "no_pandas_implementation": absent,
                "slowest": sorted(times.items(), key=lambda row: -row[1])[:4],
                "seconds": round(elapsed_seconds(started), 1),
            }
            print(name, json.dumps(summary[name], default=str), flush=True)
bad = {
    k: v
    for k, v in summary.items()
    if v.get("different") or v.get("over_limit") or "not_built" in v or "load_refused" in v
}
print("RESULT", "CLEAN" if not bad else "REVIEW " + ", ".join(bad), flush=True)
