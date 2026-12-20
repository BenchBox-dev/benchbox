from __future__ import annotations

from decimal import Decimal

import pytest

from benchbox.core.read_primitives.benchmark import ReadPrimitivesBenchmark
from benchbox.core.read_primitives.sampling import sampling_draws
from benchbox.platforms.clickhouse.adapter import ClickHouseAdapter

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_cloud_draw_whitelists_metrics_and_excludes_warmup():
    result = {
        "query_id": "sampling_system",
        "iteration": 1,
        "run_type": "measurement",
        "status": "SUCCESS",
        "first_row": (7, Decimal("12.5"), 1, 2, 4),
        "execution_time_seconds": 0.05,
        "resource_usage": {"bytes_processed": 100, "bytes_billed": 200, "slot_ms": 12, "job_id": "private"},
        "platform_timing": {"cache_hit": False},
    }
    draws = sampling_draws([{**result, "run_type": "warmup"}, {**result, "query_id": "limit"}, result])
    assert draws == [
        {
            "query_id": "sampling_system",
            "iteration": 1,
            "status": "SUCCESS",
            "elapsed_ms": 50,
            "sampled_rows": 7,
            "avg_price": 12.5,
            "flag_a": 1,
            "flag_n": 2,
            "flag_r": 4,
            "bytes_processed": 100,
            "bytes_billed": 200,
            "slot_ms": 12,
            "cache_hit": False,
        }
    ]


def test_clickhouse_category_respects_physical_key_and_dialect(monkeypatch):
    class Catalog:
        def execute(self, sql):
            assert "sampling_key" in sql and "system.tables" in sql
            return [(key,)]

    adapter = ClickHouseAdapter.__new__(ClickHouseAdapter)
    adapter.verbose = False
    adapter.deployment_mode = "local"
    benchmark = ReadPrimitivesBenchmark()
    sampling = benchmark.get_queries_by_category("sampling")
    monkeypatch.setattr(benchmark.query_manager, "get_all_queries", lambda: sampling)
    for key in ("", "intHash32(l_orderkey)"):
        queries = adapter._get_dialect_queries(benchmark, "read_primitives", Catalog())
        selected = adapter._filter_queries(queries, benchmark, "read_primitives", {"categories": ["sampling"]})
        assert ("sampling_key" in selected) == bool(key)
        assert "sampling_system" not in selected
        assert "randCanonical()" in selected["sampling_random_filter"]
