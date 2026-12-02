import pytest

from benchbox.platforms.duckdb import DuckDBAdapter

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


class TestDuckDBFingerprintIntegration:
    @pytest.fixture
    def adapter(self):
        return DuckDBAdapter(capture_plans=True)

    def test_fingerprint_stable_across_row_count_change(self, adapter):

        query = "SELECT grp, sum(amount) AS s FROM sized GROUP BY grp ORDER BY grp"

        def fingerprint_for(row_count: int) -> str:
            connection = adapter.create_connection()
            try:
                connection.execute("CREATE TABLE sized (id INTEGER, amount DOUBLE, grp INTEGER)")
                connection.executemany(
                    "INSERT INTO sized VALUES (?, ?, ?)",
                    [(i, float(i), i % 5) for i in range(1, row_count)],
                )
                plan, _ = adapter.capture_query_plan(connection, query, f"grp_{row_count}")
                assert plan is not None
                return plan.plan_fingerprint
            finally:
                adapter.close_connection(connection)

        small = fingerprint_for(500)
        large = fingerprint_for(5000)
        assert small == large, (
            "GROUP BY fingerprint changed with row count; cardinality estimates must "
            "not leak into the structural signature"
        )
