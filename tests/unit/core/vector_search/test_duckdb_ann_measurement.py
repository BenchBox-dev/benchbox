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
    def prepare(_connection, candidate, exact, _tuning):
        calls.append((candidate, exact))
        yield ann.AnnProbe(
            candidate, REFERENCE, copy_seconds=0.25, build_seconds=2, probe_recalls=lambda: [1.0, 0.3, 0.8]
        )

    plan = [("Q1", Q1, "measurement"), ("Q5", Q5, "warmup"), ("Q5", Q5, "measurement"), ("Q5", Q5, "measurement")]
    benchmark, _ = _execute(plan, prepare)

    assert calls == [(Q5, Q1)]
    metrics = benchmark.ann_metrics
    assert metrics["measurements"] == 2
    assert metrics["recall_probes"] == 3
    assert metrics["recall_at_10"] == pytest.approx(0.7)
    assert metrics["min_recall_at_10"] == 0.3
    assert (metrics["table_copy_ms"], metrics["index_build_ms"]) == (250, 2000)
    assert metrics["operator"] == "HNSW_INDEX_SCAN"


def test_recall_is_scored_after_timing_and_a_failure_fails_every_measured_q5():
    events = []

    def fail() -> list[float]:
        events.append("score")
        raise QuerySkippedError("index not selected for probe 7")

    @contextmanager
    def prepare(_connection, candidate, _exact, _tuning):
        yield ann.AnnProbe(candidate, REFERENCE, probe_recalls=fail)
        events.append("drop index")

    benchmark, results = _execute(
        [("Q5", Q5, "warmup"), ("Q5", Q5, "measurement"), ("Q1", Q1, "measurement"), ("Q5", Q5, "measurement")], prepare
    )

    assert events == ["score", "drop index"]
    assert [row["status"] for row in results] == ["SUCCESS", "FAILED", "SUCCESS", "FAILED"]
    assert "probe 7" in results[1]["error"]
    assert benchmark.ann_metrics is None


def test_failed_and_unmeasured_rows_never_contribute_to_ann_statistics(tmp_path):
    from benchbox.core.results.schema import build_result_payload
    from benchbox.core.vector_search import VectorSearchBenchmark as Benchmark

    adapter = DuckDBAdapter()
    benchmark = Benchmark(output_dir=tmp_path)
    excluded = [
        {"query_id": "Q5", "status": "FAILED"},
        {"query_id": "Q5", "status": "SKIPPED"},
        {"query_id": "Q5", "status": "SUCCESS", "run_type": "warmup"},
        {"query_id": "Q1", "status": "SUCCESS"},
    ]
    measured = [
        {"query_id": "Q5", "status": "SUCCESS", "run_type": "measurement", "execution_time_seconds": ms / 1000}
        for ms in (9, 1, 7, 3)
    ]

    def dispatch(_self, _benchmark, _connection, _config):
        adapter._resolve_vector_probe("Q5", Q5)
        return rows

    @contextmanager
    def prepare(_connection, _candidate, _exact, _tuning):
        yield ann.AnnProbe(Q5, REFERENCE, probe_recalls=lambda: [0.2, 0.8] * 50)

    for samples in (measured, []):
        rows = [row.copy() for row in excluded] + samples
        with (
            patch.object(ann, "prepare_ann", prepare),
            patch.object(DuckDBAdapter, "_dispatch_queries_by_type", dispatch),
        ):
            results = adapter._execute_queries_by_type(benchmark, None, {"test_execution_type": "standard"})
        if samples:
            metrics = benchmark.ann_metrics
            assert metrics["measurements"] == 4
            assert metrics["recall_at_10"] == pytest.approx(0.5)
            assert metrics["queries_per_second"] == pytest.approx(200)
            assert metrics["latency_ms"] == pytest.approx({"p50": 3})
            exported = benchmark.create_enhanced_benchmark_result(platform="duckdb", query_results=results)
            assert build_result_payload(exported)["benchmark"]["vector_search"] == metrics
        else:
            assert benchmark.ann_metrics is None


@pytest.mark.parametrize("seconds", [0, -1, float("nan")])
def test_invalid_latency_cannot_produce_ann_evidence(seconds):
    with pytest.raises(ValueError, match="positive measured latency"):
        ann.ann_metrics([seconds], ann.AnnProbe(Q5, REFERENCE, probe_recalls=lambda: [0.8]))


@pytest.mark.parametrize(
    "count,percentiles",
    [(19, {"p50"}), (20, {"p50", "p95"}), (99, {"p50", "p95"}), (100, {"p50", "p95", "p99"})],
)
def test_tail_percentiles_need_enough_samples(count, percentiles):
    metrics = ann.ann_metrics([0.001] * count, ann.AnnProbe(Q5, REFERENCE, probe_recalls=lambda: [0.8]))
    assert set(metrics["latency_ms"]) == percentiles


def test_direct_run_reports_a_scoring_failure_and_continues(tmp_path):
    from benchbox.core.vector_search import VectorSearchBenchmark as Benchmark

    def fail() -> list[float]:
        raise QuerySkippedError("index not selected for probe 7")

    @contextmanager
    def prepare(_connection, sql, _dialect):
        yield ann.AnnProbe(sql, REFERENCE, probe_recalls=fail)

    benchmark = Benchmark(output_dir=tmp_path)
    rows = [(i, 1 - i / 100) for i in range(10)]
    with (
        patch.object(benchmark, "prepare_indexed_query", prepare),
        patch.object(benchmark, "_execute_sql", return_value=rows),
    ):
        result = benchmark.run_benchmark(None, queries=["Q5", "Q1"])
    assert result["queries"]["Q5"]["status"] == "FAILED"
    assert "probe 7" in result["queries"]["Q5"]["error"]
    assert "vector_search" not in result
    assert result["queries"]["Q1"]["rows_returned"] == 10


def test_unverified_index_skips_every_q5_call_once_prepared():
    calls = []

    def prepare(_connection, _candidate, _exact, _tuning):
        calls.append(1)
        raise QuerySkippedError("VSS is not installed")

    plan = [("Q5", Q5, "warmup"), ("Q5", Q5, "measurement"), ("Q1", Q1, "measurement")]
    benchmark, results = _execute(plan, prepare)

    assert calls == [1]
    assert [row["status"] for row in results] == ["SKIPPED", "SKIPPED", "SUCCESS"]
    assert results[0]["error"] == "VSS is not installed"
    assert benchmark.ann_metrics is None


def test_setup_failure_survives_warmup_without_another_build():
    plan = [("Q5", Q5, "warmup"), ("Q5", Q5, "measurement"), ("Q1", Q1, "measurement")]
    with patch.object(ann, "prepare_ann", side_effect=ValueError("index setup failed")) as prepare:
        benchmark, rows = _execute(plan, prepare)
    assert prepare.call_count == 1
    assert [(row["run_type"], row["status"]) for row in rows] == [
        ("warmup", "FAILED"),
        ("measurement", "FAILED"),
        ("measurement", "SUCCESS"),
    ]
    assert rows[0]["error"] == rows[1]["error"] == "index setup failed"
    assert benchmark.ann_metrics is None


def test_q5_sql_differing_from_the_verified_plan_is_refused():
    @contextmanager
    def prepare(_connection, candidate, _exact, _tuning):
        yield ann.AnnProbe(candidate, REFERENCE)

    with pytest.raises(ValueError, match="differs from the verified HNSW plan"):
        _execute([("Q5", Q5 + " LIMIT 10", "measurement")], prepare)
