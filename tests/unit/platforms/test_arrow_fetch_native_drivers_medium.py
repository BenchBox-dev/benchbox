from __future__ import annotations

from decimal import Decimal

import pytest

from benchbox.core.results.fetch_mode import FETCH_MODE_ARROW, FETCH_MODE_ROWS
from benchbox.core.results.result_digest import compute_result_digest
from benchbox.platforms.base.result_capture import materialized_result_validation

pytestmark = [pytest.mark.unit, pytest.mark.medium]

AVERAGE_TOLERANCE = {1: Decimal("0.000001"), 14: Decimal("0.0000000001")}


def _assert_matches_duckdb(number, rows, expected):
    assert len(rows) == len(expected), number
    for row, reference in zip(rows, expected, strict=True):
        for value, known in zip(row, reference, strict=True):
            if isinstance(value, Decimal) and isinstance(known, float):
                assert abs(value - Decimal(repr(known))) <= AVERAGE_TOLERANCE.get(number, 0), (number, value, known)
            else:
                assert (type(value), value) == (type(known), known), number


class TestDataFusionFetchMode:
    def _adapter(self, tmp_path, mode=None):
        pytest.importorskip("datafusion")
        from benchbox.platforms.datafusion import DataFusionAdapter

        config = {"data_format": "parquet", "output_dir": str(tmp_path)}
        if mode is not None:
            config["fetch_mode"] = mode
        return DataFusionAdapter(**config)

    def test_all_22_tpch_queries_digest_identically(self, tmp_path, tpch_sf001_duckdb):
        source, query_map = tpch_sf001_duckdb
        tables = [row[0] for row in source.execute("SHOW TABLES").fetchall()]
        assert len(tables) == 8
        for table in tables:
            source.execute(f"COPY {table} TO '{tmp_path}/{table}.parquet' (FORMAT parquet)")
        queries = sorted(query_map.items())
        assert len(queries) == 22

        outcomes: dict[str, dict[int, list]] = {}
        for mode in (FETCH_MODE_ROWS, FETCH_MODE_ARROW):
            adapter = self._adapter(tmp_path, mode)
            connection = adapter.create_connection()
            for table in tables:
                connection.register_parquet(table, f"{tmp_path}/{table}.parquet")
            outcomes[mode] = {}
            for number, sql in queries:
                seen: dict[str, list] = {}
                with materialized_result_validation(
                    lambda query_id, rows, seen=seen: seen.setdefault(query_id, list(rows))
                ):
                    result = adapter.execute_query(
                        connection, sql, f"Q{number}", benchmark_type="tpch", validate_row_count=False
                    )
                assert result["status"] == "SUCCESS", number
                assert result["fetch_mode"] == mode
                outcomes[mode][number] = seen[f"Q{number}"]
                assert result["rows_returned"] == len(outcomes[mode][number])
        for number, sql in queries:
            rows = outcomes[FETCH_MODE_ROWS][number]
            arrow = outcomes[FETCH_MODE_ARROW][number]
            assert repr(rows) == repr(arrow), number
            assert compute_result_digest(rows) == compute_result_digest(arrow), number
            _assert_matches_duckdb(number, rows, source.execute(sql).fetchall())
