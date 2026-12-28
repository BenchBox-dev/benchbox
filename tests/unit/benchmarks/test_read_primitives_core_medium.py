import pytest

from benchbox.core.read_primitives.benchmark import ReadPrimitivesBenchmark

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


@pytest.mark.unit
class TestReadPrimitivesBenchmark:
    def test_benchmark_info(self):

        benchmark = ReadPrimitivesBenchmark(scale_factor=2.0)

        info = benchmark.get_benchmark_info()
        assert info["name"] == "Read Primitives Benchmark"
        assert info["version"] == f"{benchmark.query_manager.catalog_version}.0"
        assert info["scale_factor"] == 2.0
        assert info["schema"] == "TPC-H"
        assert "aggregation" in info["categories"]
        assert len(info["tables"]) == 8
        assert info["total_queries"] > 0
