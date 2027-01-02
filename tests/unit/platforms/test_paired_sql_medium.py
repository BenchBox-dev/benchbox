from __future__ import annotations

import duckdb
import pytest

from benchbox.core.read_primitives.benchmark import ReadPrimitivesBenchmark
from benchbox.platforms import paired_sql
from benchbox.platforms.duckdb import DuckDBAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.mark.parametrize("paired", [True, False])
def test_only_paired_runs_build_the_query_mapping_after_measurement(tmp_path, monkeypatch, paired):
    benchmark = ReadPrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path, paired=True, quiet=True)
    adapter = DuckDBAdapter()
    built = []
    build = adapter._get_dialect_queries
    monkeypatch.setattr(
        adapter, "_get_dialect_queries", lambda *args, **kwargs: built.append(build(*args, **kwargs)) or built[-1]
    )
    received = []
    monkeypatch.setattr(paired_sql, "run_paired_diagnostics", lambda *args: received.append(args[3]) or {"version": 1})

    with duckdb.connect(":memory:") as connection:
        _, report = adapter._post_measurement_queries(
            benchmark, connection, {"benchmark_name": "read_primitives"}, paired
        )

    assert received == built
    assert len(built) == int(paired)
    assert report == ({"version": 1} if paired else None)
    if paired:
        assert {"optimizer_simplify_redundant_lower", "optimizer_simplify_ref_quantity"} <= set(received[0])
