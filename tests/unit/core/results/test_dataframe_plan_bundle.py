from __future__ import annotations

from datetime import datetime

import pytest

from benchbox.cli.commands.show_plan import _find_query
from benchbox.core.query_plans.comparison import build_execution_map
from benchbox.core.results.loader import _reconstruct_query_results
from benchbox.core.results.query_plan_models import LogicalOperator, LogicalOperatorType, QueryPlanDAG
from benchbox.core.results.schema import build_plans_payload
from tests.fixtures.result_dict_fixtures import make_benchmark_results

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _plan(table: str) -> QueryPlanDAG:
    return QueryPlanDAG(
        query_id="Q1",
        platform="spark",
        logical_root=LogicalOperator(operator_type=LogicalOperatorType.SCAN, operator_id="s", table_name=table),
    )


def _rows() -> list[dict]:
    plan_a, plan_b = _plan("a"), _plan("b")
    return [
        {"query_id": "Q1", "status": "SUCCESS", "stream_id": 0, "iteration": 0, "run_type": "warmup"},
        {
            "query_id": "Q1",
            "status": "SUCCESS",
            "stream_id": 0,
            "iteration": 1,
            "run_type": "measurement",
            "query_plan": plan_a,
            "plan_fingerprint": plan_a.plan_fingerprint,
        },
        {
            "query_id": "Q1",
            "status": "SUCCESS",
            "stream_id": 0,
            "iteration": 2,
            "run_type": "measurement",
            "query_plan": plan_b,
            "plan_fingerprint": plan_b.plan_fingerprint,
        },
    ]


def _results():
    return make_benchmark_results(
        benchmark_id="tpch",
        benchmark_name="tpch",
        platform="datafusion-df",
        scale_factor=1.0,
        execution_id="df_bundle",
        timestamp=datetime(2025, 1, 1),
        duration_seconds=1.0,
        total_queries=3,
        successful_queries=3,
        query_plans_captured=1,
        query_results=_rows(),
    )


def test_distinct_iteration_bodies_retain_their_execution():
    queries = build_plans_payload(_results())["queries"]
    assert list(queries) == ["Q1#0::i1", "Q1#0::i2"]
    for iteration, table in enumerate(("a", "b"), 1):
        entry = queries[f"Q1#0::i{iteration}"]
        assert entry["iteration"] == iteration
        assert entry["plan"]["logical_root"]["table_name"] == table
        assert entry["fingerprint"] == _plan(table).plan_fingerprint


def test_identical_iteration_fingerprints_are_not_flagged():
    rows = _rows()
    rows[1]["query_plan"] = rows[2]["query_plan"]
    rows[1]["plan_fingerprint"] = rows[2]["plan_fingerprint"]
    results = make_benchmark_results(
        benchmark_id="tpch",
        benchmark_name="tpch",
        platform="datafusion-df",
        scale_factor=1.0,
        execution_id="df_bundle",
        timestamp=datetime(2025, 1, 1),
        duration_seconds=1.0,
        total_queries=3,
        successful_queries=3,
        query_plans_captured=1,
        query_results=rows,
    )

    entry = build_plans_payload(results)["queries"]["Q1#0:"]

    assert "fingerprint_varied" not in entry
    assert "fingerprint_variants" not in entry


def test_loader_attaches_plan_only_to_the_recorded_execution():
    payload = build_plans_payload(_results())
    compact = [
        {"id": "1", "iter": 0, "stream": 0, "run_type": "warmup", "status": "SUCCESS", "ms": 1.0},
        {"id": "1", "iter": 1, "stream": 0, "run_type": "measurement", "status": "SUCCESS", "ms": 1.0},
        {"id": "1", "iter": 2, "stream": 0, "run_type": "measurement", "status": "SUCCESS", "ms": 1.0},
    ]

    rows = _reconstruct_query_results(compact, [], payload)

    assert [row.get("query_plan") is not None for row in rows] == [False, True, True]
    assert rows[1]["query_plan"].logical_root.table_name == "a"
    assert rows[2]["query_plan"].logical_root.table_name == "b"
    assert rows[2]["plan_fingerprint"] == _plan("b").plan_fingerprint
    assert "plan_capture_time_ms" not in rows[0]


def test_loader_keeps_raw_text_plans_out_of_the_dag_slot():
    payload = {"queries": {"Q1": {"plan": {"platform": "polars", "plan_text": "SCAN"}, "plan_format": "text"}}}
    compact = [{"id": "1", "iter": 1, "stream": 0, "run_type": "measurement", "status": "SUCCESS", "ms": 1.0}]

    rows = _reconstruct_query_results(compact, [], payload)

    assert rows[0].get("query_plan") is None
    assert rows[0]["query_plan_raw"]["plan_text"] == "SCAN"


def test_plan_lookups_skip_warmup_rows_without_plans():
    rows = _rows()
    results = make_benchmark_results(
        benchmark_id="tpch",
        benchmark_name="tpch",
        platform="datafusion-df",
        scale_factor=1.0,
        execution_id="df_bundle",
        timestamp=datetime(2025, 1, 1),
        duration_seconds=1.0,
        total_queries=3,
        successful_queries=3,
        query_results=rows,
    )

    assert build_execution_map(results)["Q1"]["query_plan"] is rows[1]["query_plan"]
    assert _find_query(results, "Q1")["query_plan"] is rows[1]["query_plan"]


def _power_row(run: int | None, plan: QueryPlanDAG) -> dict:
    row = {
        "query_id": "Q1",
        "status": "SUCCESS",
        "stream_id": 0,
        "iteration": 1,
        "run_type": "measurement",
        "test_type": "power",
        "query_plan": plan,
        "plan_fingerprint": plan.plan_fingerprint,
    }
    if run is not None:
        row["run"] = run
    return row


@pytest.mark.parametrize("phase", ["power", ""])
def test_second_run_power_plans_get_their_own_entries_and_reattach_by_run(phase):

    plan_a, plan_b = _plan("a"), _plan("b")
    results = make_benchmark_results(
        benchmark_id="tpch",
        benchmark_name="tpch",
        platform="datafusion-df",
        scale_factor=1.0,
        execution_id="two_run",
        timestamp=datetime(2025, 1, 1),
        duration_seconds=1.0,
        total_queries=2,
        successful_queries=2,
        query_plans_captured=1,
        query_results=[_power_row(None, plan_a), _power_row(2, plan_b)],
    )

    for row in results.query_results:
        row["test_type"] = phase
    payload = build_plans_payload(results)
    assert sorted(payload["queries"]) == [f"Q1#0:{phase}", f"Q1#0:{phase}:2"]
    row = {"id": "Q1", "stream": 0, "iter": 1, "test_type": phase, "run_type": "measurement"}
    rows = _reconstruct_query_results([row, dict(row, run=2)], [], payload)
    assert [r["plan_fingerprint"] for r in rows] == [plan_a.plan_fingerprint, plan_b.plan_fingerprint]
