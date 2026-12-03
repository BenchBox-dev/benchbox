from __future__ import annotations

import pytest

duckdb = pytest.importorskip("duckdb")
pytest.importorskip("pyarrow")

from benchbox.core.results.fetch_mode import FETCH_MODE_ARROW, FETCH_MODE_ROWS
from benchbox.platforms.duckdb import DuckDBAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.fixture
def digest_env(monkeypatch):
    monkeypatch.setenv("BENCHBOX_EMIT_RESULT_DIGEST", "1")


def _adapter(mode: str | None = None) -> DuckDBAdapter:
    config = {"database_path": ":memory:"}
    if mode is not None:
        config["fetch_mode"] = mode
    return DuckDBAdapter(**config)


class TestDigestParity:
    def test_all_22_tpch_queries_digest_identically(self, tpch_sf001_duckdb, digest_env):
        tpch_connection, query_map = tpch_sf001_duckdb
        queries = sorted(query_map.items())
        assert len(queries) == 22
        rows_adapter, arrow_adapter = _adapter(FETCH_MODE_ROWS), _adapter(FETCH_MODE_ARROW)
        for number, sql in queries:
            rows = rows_adapter.execute_query(tpch_connection, sql, f"Q{number}", validate_row_count=False)
            arrow = arrow_adapter.execute_query(tpch_connection, sql, f"Q{number}", validate_row_count=False)
            assert rows["status"] == arrow["status"] == "SUCCESS", number
            assert rows["fetch_mode"] == FETCH_MODE_ROWS
            assert arrow["fetch_mode"] == FETCH_MODE_ARROW
            assert arrow["rows_returned"] == rows["rows_returned"], number
            assert arrow["result_digest"] == rows["result_digest"], number

    def test_materialized_validation_sees_the_same_rows(self, tpch_sf001_duckdb):
        tpch_connection, _ = tpch_sf001_duckdb
        from benchbox.platforms.base.result_capture import materialized_result_validation

        seen: dict[str, list] = {}
        sql = "SELECT l_returnflag, SUM(l_quantity) FROM lineitem GROUP BY 1 ORDER BY 1"
        with materialized_result_validation(lambda query_id, rows: seen.setdefault(query_id, list(rows))):
            _adapter(FETCH_MODE_ROWS).execute_query(tpch_connection, sql, "rows", validate_row_count=False)
            _adapter(FETCH_MODE_ARROW).execute_query(tpch_connection, sql, "arrow", validate_row_count=False)
        assert seen["rows"] == seen["arrow"]
        assert len(seen["arrow"]) == 3

    @pytest.mark.parametrize("mode", [FETCH_MODE_ROWS, FETCH_MODE_ARROW])
    def test_read_primitives_struct_preserves_every_contact_field(self, mode, digest_env):
        from benchbox.core.read_primitives.benchmark import ReadPrimitivesBenchmark
        from benchbox.platforms.base.result_capture import materialized_result_validation

        contacts = [
            (2, "Second Customer", "Second Address", "22-222-2222", 250.5, 1),
            (1, "First Customer", "First Address", "11-111-1111", 125.25, 1),
            (3, "Excluded Customer", "Excluded Address", "33-333-3333", 500.0, 2),
        ]
        expected = [
            (key, {"c_name": name, "c_address": address, "c_phone": phone}, balance)
            for key, name, address, phone, balance, nation in sorted(contacts)
            if nation == 1
        ]
        sql = ReadPrimitivesBenchmark().get_queries(dialect="duckdb")["struct_construction"]
        seen = {}
        with duckdb.connect() as connection:
            connection.execute(
                "CREATE TABLE customer (c_custkey INTEGER, c_name VARCHAR, c_address VARCHAR, "
                "c_phone VARCHAR, c_acctbal DOUBLE, c_nationkey INTEGER)"
            )
            connection.executemany("INSERT INTO customer VALUES (?, ?, ?, ?, ?, ?)", contacts)
            with materialized_result_validation(lambda query_id, rows: seen.setdefault(query_id, list(rows))):
                result = _adapter(mode).execute_query(connection, sql, "struct_construction", validate_row_count=False)

        assert result["status"] == "SUCCESS", result.get("error")
        assert result["fetch_mode"] == mode
        assert result["rows_returned"] == len(expected)
        assert result["first_row"] == expected[0]
        assert result["result_digest"]
        assert seen["struct_construction"] == expected
