import pytest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


class TestCloudTranslation:
    @pytest.fixture
    def queries_by_dialect(self):
        import tempfile

        from benchbox.core.nyctaxi.benchmark import NYCTaxiBenchmark

        with tempfile.TemporaryDirectory() as tmp:
            bm = NYCTaxiBenchmark(scale_factor=0.1, output_dir=tmp)
            return {
                d: bm.get_queries(dialect=d) for d in ("bigquery", "snowflake", "databricks", "sqlite", "singlestore")
            }

    def test_no_dow_or_epoch_residuals(self, queries_by_dialect):
        for dialect, queries in queries_by_dialect.items():
            for qid, sql in queries.items():
                assert "DOW" not in sql, (dialect, qid)
                assert "EPOCH" not in sql, (dialect, qid)
