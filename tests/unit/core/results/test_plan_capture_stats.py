from __future__ import annotations

import pytest

from benchbox.core.results.schema import compute_plan_capture_stats

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


def test_plan_errors_do_not_cross_phases_or_runs():
    row = {"query_id": "Q1", "iteration": 1, "stream_id": 0, "test_type": "power", "run": 2, "status": "SUCCESS"}
    failed = {**row, "reason": "timeout"}
    errors = [{**failed, "test_type": "throughput"}, {**failed, "run": 1}, failed]
    assert compute_plan_capture_stats([row], True, existing_errors=errors) == (0, 1, [failed])


def test_compute_plan_capture_stats_uses_measurement_when_present() -> None:
    query_results = [
        {"query_id": "Q1", "status": "SUCCESS", "run_type": "warmup", "query_plan": {"p": 1}},
        {"query_id": "Q1", "status": "SUCCESS", "run_type": "measurement", "query_plan": {"p": 1}},
        {"query_id": "Q2", "status": "SUCCESS", "run_type": "measurement"},
    ]

    plans_captured, failures, errors = compute_plan_capture_stats(query_results, capture_plans=True)

    assert plans_captured == 1
    assert failures == 1
    assert errors == [{"query_id": "Q2", "error": "Query plan not captured"}]


def test_compute_plan_capture_stats_falls_back_when_run_type_missing() -> None:
    query_results = [
        {"query_id": "Q1", "status": "SUCCESS", "query_plan": {"p": 1}},
        {"query_id": "Q2", "status": "SUCCESS"},
        {"query_id": "Q3", "status": "FAILED"},
    ]
    existing_errors = [
        {"query_id": "Q2", "error": "EXPLAIN timeout", "reason": "timeout"},
        {"query_id": "Q3", "error": "planner crashed", "reason": "planner_error"},
    ]

    plans_captured, failures, errors = compute_plan_capture_stats(
        query_results,
        capture_plans=True,
        existing_errors=existing_errors,
    )

    assert plans_captured == 1
    assert failures == 1
    assert errors == [{"query_id": "Q2", "error": "EXPLAIN timeout", "reason": "timeout"}]


def test_compute_plan_capture_stats_capture_disabled() -> None:
    query_results = [
        {"query_id": "Q1", "status": "SUCCESS", "query_plan": {"p": 1}},
        {"query_id": "Q2", "status": "SUCCESS"},
    ]

    plans_captured, failures, errors = compute_plan_capture_stats(query_results, capture_plans=False)

    assert plans_captured == 1
    assert failures == 0
    assert errors == []


def test_compute_plan_capture_stats_skips_rows_without_a_plannable_statement() -> None:
    query_results = [
        {
            "query_id": "TDI_HISTORICAL",
            "status": "SUCCESS",
            "run_type": "measurement",
            "plan_capture_not_applicable": True,
        },
        {"query_id": "Q2", "status": "SUCCESS", "run_type": "measurement"},
    ]

    plans_captured, failures, errors = compute_plan_capture_stats(query_results, capture_plans=True)

    assert plans_captured == 0
    assert failures == 1
    assert [error["query_id"] for error in errors] == ["Q2"]


def test_tpcdi_power_rows_are_exempt_from_plan_capture_failures() -> None:
    from benchbox.core.tpcdi.platform_power import timed_row

    phase = type("Phase", (), {"completed_mono": 1.0, "rows": 5})()
    rows = [timed_row(name, phase, phase, index, {}) for index, name in enumerate(("A", "B", "C"), 1)]

    plans_captured, failures, errors = compute_plan_capture_stats(rows, capture_plans=True)

    assert (plans_captured, failures, errors) == (0, 0, [])
