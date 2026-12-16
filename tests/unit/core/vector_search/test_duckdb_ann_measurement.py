from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import patch

import duckdb
import pytest

from benchbox.core.query_catalog_base import QuerySkippedError
from benchbox.core.vector_search import ann
from benchbox.platforms.duckdb import DuckDBAdapter

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]

Q1 = "SELECT 1 AS id"
Q5 = "SELECT i AS id, 1.0 - i / 100.0 AS similarity FROM range(10) t(i) ORDER BY similarity DESC"
REFERENCE = [*range(9), 99]


class VectorSearchBenchmark:
    def get_query(self, query_id: str) -> str:
        return {"Q1": Q1, "Q5": Q5}[query_id]


def _run_rows(adapter: DuckDBAdapter, connection, plan: list[tuple[str, str, str]]) -> list[dict]:
    rows = []
    for query_id, sql, run_type in plan:
        row = adapter.execute_query(connection, sql, query_id)
        row["run_type"] = run_type
        rows.append(row)
    return rows


def _execute(plan: list[tuple[str, str, str]], prepare) -> tuple[VectorSearchBenchmark, list[dict]]:
    adapter = DuckDBAdapter()
    connection = duckdb.connect(":memory:")
    benchmark = VectorSearchBenchmark()
    with (
        patch.object(ann, "prepare_ann", prepare),
        patch.object(
            DuckDBAdapter,
            "_dispatch_queries_by_type",
            lambda self, _benchmark, conn, _config: _run_rows(self, conn, plan),
        ),
    ):
        results = adapter._execute_queries_by_type(benchmark, connection, {"test_execution_type": "standard"})
    assert adapter._vector_probe is None
    return benchmark, results


def test_ann_metrics_count_only_successful_measurements():
    calls = []

    @contextmanager
    def prepare(_connection, candidate, exact):
        calls.append((candidate, exact))
        yield ann.AnnProbe(candidate, REFERENCE)

    plan = [("Q1", Q1, "measurement"), ("Q5", Q5, "warmup"), ("Q5", Q5, "measurement"), ("Q5", Q5, "measurement")]
    benchmark, results = _execute(plan, prepare)

    assert calls == [(Q5, Q1)]
    assert all("ann_recall" not in row for row in results)
    metrics = benchmark.ann_metrics
    assert metrics["measurements"] == 2
    assert metrics["recall_at_10"] == pytest.approx(0.9)
    assert metrics["operator"] == "HNSW_INDEX_SCAN"


def test_unverified_index_skips_every_q5_call_once_prepared():
    calls = []

    def prepare(_connection, _candidate, _exact):
        calls.append(1)
        raise QuerySkippedError("VSS is not installed")

    plan = [("Q5", Q5, "warmup"), ("Q5", Q5, "measurement"), ("Q1", Q1, "measurement")]
    benchmark, results = _execute(plan, prepare)

    assert calls == [1]
    assert [row["status"] for row in results] == ["SKIPPED", "SKIPPED", "SUCCESS"]
    assert results[0]["error"] == "VSS is not installed"
    assert benchmark.ann_metrics is None


def test_q5_sql_differing_from_the_verified_plan_is_refused():
    @contextmanager
    def prepare(_connection, candidate, _exact):
        yield ann.AnnProbe(candidate, REFERENCE)

    with pytest.raises(ValueError, match="differs from the verified HNSW plan"):
        _execute([("Q5", Q5 + " LIMIT 10", "measurement")], prepare)
