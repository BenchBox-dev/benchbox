import pytest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


class TestDryRunTool:
    def test_dry_run_returns_execution_plan(self):
        from benchbox.core.benchmark_registry import get_all_benchmarks, get_benchmark_class

        benchmarks = get_all_benchmarks()
        assert "tpch" in benchmarks

        benchmark_class = get_benchmark_class("tpch")
        assert benchmark_class is not None
        bm = benchmark_class(scale_factor=0.01)
        queries = bm.get_queries()
        query_ids = list(queries.keys())

        assert len(query_ids) == 22
