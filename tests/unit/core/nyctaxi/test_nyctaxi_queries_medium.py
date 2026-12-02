import pytest

from tests.unit.core.nyctaxi.test_nyctaxi_queries import queries_by_dialect

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


class TestCloudTranslation:
    def test_no_dow_or_epoch_residuals(self, queries_by_dialect):
        for dialect, queries in queries_by_dialect.items():
            for qid, sql in queries.items():
                assert "DOW" not in sql, (dialect, qid)
                assert "EPOCH" not in sql, (dialect, qid)
