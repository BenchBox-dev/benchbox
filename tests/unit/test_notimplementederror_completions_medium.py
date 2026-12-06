import pytest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


@pytest.mark.integration
class TestNotImplementedErrorResolution:
    def test_no_runtime_notimplementederrors_in_basic_usage(self):
        from benchbox import TPCH

        benchmark = TPCH(scale_factor=0.01)

        queries = benchmark.get_queries()
        assert isinstance(queries, dict)

        query1 = benchmark.get_query(1)
        assert isinstance(query1, str)

        data_files = benchmark.generate_data()
        assert isinstance(data_files, list)
