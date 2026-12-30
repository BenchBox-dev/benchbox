from __future__ import annotations

import sys
import tempfile
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

from benchbox.core.equivalence import cross_surface
from benchbox.platforms.dataframe.pyspark_df import PySparkDataFrameAdapter


def compare(name: str) -> int:
    gate = cross_surface.get_gate(name)
    with tempfile.TemporaryDirectory() as folder:
        data = gate.build(0.01, Path(folder))
        adapter = PySparkDataFrameAdapter()
        context = adapter.load_benchmark_into_context(data.benchmark, data.data_dir, scale_factor=0.01)
        compared: dict = {}
        with closing(data.connection):
            found = cross_surface.find_cross_surface_divergences(
                data.connection,
                query_ids=data.query_ids,
                reference_sql=data.reference_sql,
                dataframe_query=data.dataframe_query,
                contexts={"expression": context},
                validator=gate.build_validator(),
                backends=("expression",),
                order_statuses=compared,
            )
    ran = {query for query, _ in compared}
    bad = {str(item.key) for item in found}
    print(f"RESULT {name}: {len(data.query_ids)} queries, {len(ran)} compared, {len(found)} differ", flush=True)
    for item in found:
        print(f"  {item.key}: {str(item.detail)[:300]}", flush=True)
    return len(bad) + len(set(data.query_ids) - ran)


if __name__ == "__main__":
    original = cross_surface.materialize_rows
    cross_surface.materialize_rows = lambda result: original(
        SimpleNamespace(native=getattr(result, "native", result).toArrow())
    )
    sys.exit(1 if sum(compare(name) for name in sys.argv[1:]) else 0)
