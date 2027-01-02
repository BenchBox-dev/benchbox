from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from benchbox.core.cost.integration import add_cost_estimation_to_results
from benchbox.core.cost.pricing import resolve_snowflake_credit_price
from benchbox.core.results.database import ResultDatabase
from benchbox.core.results.platform_timing import (
    DeferredPlatformTiming,
    DeferredPlatformTimingEntry,
    unavailable_platform_timing,
)
from benchbox.core.results.query_execution import PHASE_INSTRUMENTATION_FIELDS, iter_phase_query_executions
from benchbox.core.throughput.result import ThroughputStreamResult, timed_out_query_rows
from benchbox.core.tpcds.throughput_test import TPCDSThroughputTest, TPCDSThroughputTestConfig
from benchbox.core.tpch.throughput_test import TPCHThroughputTest, TPCHThroughputTestConfig
from benchbox.platforms.base.execution import TestDriversMixin as _TestDriversMixin
from benchbox.platforms.base.result_capture import ResultCaptureMixin
from tests.fixtures.result_dict_fixtures import make_benchmark_results

pytestmark = [pytest.mark.unit, pytest.mark.fast]

CREDITS = {
    "power_test": [1, 2],
    "throughput_test": [4, 8],
    "data_maintenance": [16, 32],
    "power_test_2": [64, 128],
    "throughput_test_2": [256, 512],
    "data_maintenance_2": [1024, 2048],
}
INSTRUMENTATION = {
    "fetch_mode": "arrow",
    "execution_engine": "streaming",
    "request_count": 3,
    "result_bytes": 512,
    "platform_timing": {"source": "history", "status": "unavailable", "reason": "not recorded"},
    "result_digest": "digest-1",
    "resource_usage": {"credits_used": 1.0},
    "row_count_validation": {"status": "PASSED", "expected": 1, "actual": 1},
}


class _Capture(ResultCaptureMixin):
    capture_plans = False
    _infer_query_result_run_type = staticmethod(_TestDriversMixin._infer_query_result_run_type)


def _row(test_type: str, credits: int, *, stream_id: int = 0, run: int | None = None) -> dict[str, Any]:
    return {
        "query_id": str(credits),
        "execution_time_seconds": 1.0,
        "status": "SUCCESS",
        "rows_returned": 1,
        "test_type": test_type,
        "stream_id": stream_id,
        "resource_usage": {"credits_used": float(credits)},
        **({"run": run} if run else {}),
    }


def _throughput(credits: list[int], first_stream_id: int) -> tuple[Any, list[dict[str, Any]]]:
    rows = [_row("throughput", value, stream_id=first_stream_id + index) for index, value in enumerate(credits)]
    streams = [
        ThroughputStreamResult(
            stream_id=row["stream_id"],
            start_time=0.0,
            end_time=1.0,
            duration=1.0,
            queries_executed=1,
            queries_successful=1,
            queries_failed=0,
            query_results=[
                {
                    "query_id": row["query_id"],
                    "success": True,
                    "execution_time_seconds": 1.0,
                    "result_count": 1,
                    "resource_usage": row["resource_usage"],
                }
            ],
        )
        for row in rows
    ]
    result = SimpleNamespace(
        stream_results=streams,
        total_time=1.0,
        start_time="2026-01-01T00:00:00",
        end_time="2026-01-01T00:00:01",
        config=SimpleNamespace(num_streams=len(streams)),
    )
    return result, rows


def _combined_phases(
    *, second_power: bool, second_throughput_credits: list[int] = CREDITS["throughput_test_2"]
) -> tuple[Any, list[dict[str, Any]]]:
    capture = _Capture()
    maintenance = {"operations": [], "total_time": 1.0, "success": True}
    capture._last_power_test_result = SimpleNamespace(power_at_size=1.0)
    capture._last_throughput_test_result, first_throughput = _throughput(CREDITS["throughput_test"], 1)
    capture._second_throughput_test_result, second_throughput = _throughput(second_throughput_credits, 3)
    capture._last_maintenance_test_result = {**maintenance, "query_row_count": len(CREDITS["data_maintenance"])}
    capture._second_maintenance_test_result = {**maintenance, "query_row_count": len(CREDITS["data_maintenance_2"])}
    rows = [_row("power", value) for value in CREDITS["power_test"]] + first_throughput
    rows += [_row("maintenance", value) for value in CREDITS["data_maintenance"]]
    if second_power:
        capture._second_power_test_result = SimpleNamespace(power_at_size=2.0)
        rows += [_row("power", value, run=2) for value in CREDITS["power_test_2"]]
    rows += second_throughput + [_row("maintenance", value) for value in CREDITS["data_maintenance_2"]]
    phases, *_ = capture._build_execution_phases(
        rows, capture._create_standard_execution_phase(rows), {"test_execution_type": "combined"}, None
    )
    return phases, rows


@pytest.mark.parametrize("second_power", [True, False], ids=["six-phases", "single-power"])
def test_combined_run_charges_every_execution_once_in_its_own_phase(second_power: bool) -> None:
    phases, rows = _combined_phases(second_power=second_power)
    price = resolve_snowflake_credit_price("standard", "aws", "us-east-1").value
    results = make_benchmark_results(
        platform="snowflake",
        platform_info={"platform_type": "snowflake"},
        query_results=rows,
        execution_phases=phases,
    )

    summary = add_cost_estimation_to_results(
        results, {"edition": "standard", "cloud": "aws", "region": "us-east-1"}
    ).cost_summary

    expected = {name: credits for name, credits in CREDITS.items() if second_power or name != "power_test_2"}
    assert {phase["phase_name"]: phase["total_cost"] for phase in summary["phase_costs"]} == {
        name: pytest.approx(sum(credits) * price) for name, credits in expected.items()
    }
    assert {phase["phase_name"]: phase["query_count"] for phase in summary["phase_costs"]} == dict.fromkeys(expected, 2)
    assert summary["total_cost"] == pytest.approx(sum(row["cost"] for row in rows))
    assert summary["total_cost"] == pytest.approx(sum(map(sum, expected.values())) * price)


@pytest.mark.parametrize("second_power", [True, False], ids=["six-phases", "single-power"])
def test_stored_queries_of_a_combined_run_keep_the_order_of_the_phases(second_power: bool, tmp_path: Path) -> None:
    phases, rows = _combined_phases(second_power=second_power)
    database = ResultDatabase(tmp_path / "results.db")

    stored = database.get_queries(
        database.store_result(make_benchmark_results(query_results=rows, execution_phases=phases))
    )

    assert [query.query_id for query in stored] == [row["query_id"] for row in rows]
    assert [query.execution_order for query in stored] == list(range(1, len(rows) + 1))


def test_maintenance_rounds_stay_apart_when_the_throughput_test_between_them_returns_no_rows() -> None:
    phases, _rows = _combined_phases(second_power=False, second_throughput_credits=[])

    rounds = [phases.maintenance_test, phases.maintenance_test_2]
    assert [[execution.query_id for execution in phase.query_executions] for phase in rounds] == [
        ["16", "32"],
        ["1024", "2048"],
    ]


@pytest.mark.parametrize("maintenance_recorded", [True, False])
def test_power_phase_times_only_its_own_queries(maintenance_recorded: bool) -> None:
    capture = _Capture()
    capture._last_power_test_result = SimpleNamespace(power_at_size=1.0)
    capture._last_throughput_test_result, throughput_rows = _throughput([4, 8], 1)
    capture._second_power_test_result = SimpleNamespace(power_at_size=2.0)
    if maintenance_recorded:
        capture._last_maintenance_test_result = {"operations": [], "total_time": 1.0, "success": True}
    rows = [
        {**_row("power", 1), "execution_time_seconds": 2.0},
        {**_row("power", 2), "execution_time_seconds": 4.0},
        *throughput_rows,
        {**_row("maintenance", 16), "execution_time_seconds": 50.0},
        {**_row("power", 64, run=2), "execution_time_seconds": 7.0},
    ]

    phases, *_ = capture._build_execution_phases(
        rows, capture._create_standard_execution_phase(rows), {"test_execution_type": "combined"}, None
    )

    assert (phases.power_test.duration_ms, phases.power_test.geometric_mean_time) == (6000, 3.0)
    assert (phases.power_test_2.duration_ms, phases.power_test_2.geometric_mean_time) == (7000, 7.0)


def test_queries_stopped_at_the_time_limit_stay_in_the_throughput_phase() -> None:
    capture = _Capture()
    capture._last_throughput_test_result, rows = _throughput([1], 1)
    capture._last_throughput_test_result.stream_results[0].query_results[0].update(success=False, timed_out=True)
    capture._last_throughput_test_result.timed_out_queries = [{"stream_id": 2, "query_id": "9"}]
    rows[0]["status"] = "TIMEOUT"
    rows += timed_out_query_rows(capture._last_throughput_test_result)

    phases, *_ = capture._build_execution_phases(
        rows, capture._create_standard_execution_phase(rows), {"test_execution_type": "combined"}, None
    )

    ((_, _, executions),) = iter_phase_query_executions(phases)
    assert [(query.query_id, query.stream_id, query.status) for query in executions] == [
        ("1", "1", "TIMEOUT"),
        ("9", "2", "TIMEOUT"),
    ]
    assert [(stream.stream_id, stream.success) for stream in phases.throughput_test.streams] == [(1, True), (2, False)]


def test_maintenance_only_run_does_not_report_a_power_test() -> None:
    capture = _Capture()
    capture._last_maintenance_test_result = {"operations": [], "total_time": 1.0, "success": True}
    rows = [_row("maintenance", 1)]

    phases, *_ = capture._build_execution_phases(
        rows, capture._create_standard_execution_phase(rows), {"test_execution_type": "maintenance"}, None
    )

    assert phases.power_test is None
    assert [execution.query_id for execution in phases.maintenance_test.query_executions] == ["1"]


def test_rows_without_a_recorded_phase_stay_billable() -> None:
    capture = _Capture()
    rows = [_row("power", 1), _row("maintenance", 2)]

    phases, *_ = capture._build_execution_phases(
        rows, capture._create_standard_execution_phase(rows), {"test_execution_type": "combined"}, None
    )

    assert phases.maintenance_test is None
    assert [execution.query_id for execution in phases.power_test.query_executions] == ["1", "2"]


def test_throughput_phase_keeps_only_approved_instrumentation() -> None:
    result, _rows = _throughput([1], 1)
    result.stream_results[0].query_results[0].update(
        INSTRUMENTATION, query_plan={"raw": "secret"}, plan_fingerprint="fp", unapproved_field="secret"
    )

    (execution,) = _Capture()._create_throughput_phase(result).streams[0].query_executions

    assert {field: getattr(execution, field) for field in PHASE_INSTRUMENTATION_FIELDS} == INSTRUMENTATION
    assert execution.query_plan is None
    assert execution.plan_fingerprint is None
    assert not hasattr(execution, "unapproved_field")


class _InstrumentedConnection:
    def execute(self, _query: str) -> SimpleNamespace:
        return SimpleNamespace(
            platform_result={"status": "SUCCESS", **INSTRUMENTATION, "unapproved_field": "secret"},
            fetchall=lambda: [(1,)],
        )

    def close(self) -> None:
        return None


def _tpcds_harness_row() -> dict[str, Any]:
    query = SimpleNamespace(query_id=1, variant=None)
    harness = TPCDSThroughputTest(
        benchmark=SimpleNamespace(), connection_factory=_InstrumentedConnection, scale_factor=1.0
    )
    harness._pregenerated_queries = {1: [(query, "SELECT 1")]}
    stream = _throughput([1], 1)[0].stream_results[0]
    stream.query_results = []
    harness._execute_single_query(_InstrumentedConnection(), 1, 0, query, TPCDSThroughputTestConfig(), stream)
    (row,) = stream.query_results
    return row


def _tpch_harness_row() -> dict[str, Any]:
    harness = TPCHThroughputTest(
        benchmark=SimpleNamespace(get_query=lambda _query_id, **_kwargs: "SELECT 1"),
        connection_factory=_InstrumentedConnection,
        scale_factor=0.01,
    )
    config = TPCHThroughputTestConfig(scale_factor=0.01, num_streams=1, query_subset=["1"])
    (row,) = harness._execute_stream(1, 42, config).query_results
    return row


@pytest.mark.parametrize("harness_row", [_tpch_harness_row, _tpcds_harness_row])
def test_throughput_harness_keeps_adapter_instrumentation_into_the_phase(harness_row: Any) -> None:
    result, _rows = _throughput([1], 1)
    result.stream_results[0].query_results = [harness_row()]

    (execution,) = _Capture()._create_throughput_phase(result).streams[0].query_executions

    assert execution.status == "SUCCESS", execution.error_message
    assert {field: getattr(execution, field) for field in PHASE_INSTRUMENTATION_FIELDS} == INSTRUMENTATION
    assert not hasattr(execution, "unapproved_field")


def test_phases_hold_resolved_deferred_platform_timing() -> None:
    record = unavailable_platform_timing("history", "platform history lookup deferred until the measured phase ends")
    resolved = {"source": "history", "status": "unavailable", "reason": "resolved after the phase"}

    class _Owner:
        def resolve_deferred_platform_timing(self, _connection: Any, entries: Any) -> None:
            for entry in entries:
                entry.record.clear()
                entry.record.update(resolved)

    capture = _Capture()
    capture._last_throughput_test_result, rows = _throughput([1], 1)
    capture._last_throughput_test_result.stream_results[0].query_results[0]["platform_timing"] = record
    deferred = DeferredPlatformTiming()
    deferred.add(DeferredPlatformTimingEntry(_Owner(), None, [], 1.0, record))
    deferred.resolve()

    phases, *_ = capture._build_execution_phases(
        rows, capture._create_standard_execution_phase(rows), {"test_execution_type": "throughput"}, None
    )

    assert phases.throughput_test.streams[0].query_executions[0].platform_timing == resolved
