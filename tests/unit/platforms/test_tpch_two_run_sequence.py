from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from benchbox.core.power_harnesses import resolve_combined_harness
from benchbox.core.throughput.result import ThroughputStreamResult
from benchbox.core.tpch.platform_power import _power_query_result, _power_test_error_result
from benchbox.core.tpch.throughput_test import TPCHThroughputTestResult
from benchbox.platforms.base.execution import (
    _combined_phase_plan,
    _official_combined_plan,
    _tpch_run_refresh_first_set,
)
from tests.unit.platforms.test_adapter_lifecycle import _LifecycleAdapter, _LifecycleBenchmark

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpch]

STREAMS = 3
FIRST_SET = 4
ALL_PHASES = {"power", "throughput", "maintenance"}
HARNESS = resolve_combined_harness("tpch")


class TestPlan:
    def test_official_plan_runs_both_performance_runs(self) -> None:
        plan = _combined_phase_plan(HARNESS, {"power", "throughput"}, spec_order=True, official=True)

        assert plan == [("power", 1), ("throughput", 1), ("power", 2), ("throughput", 2)]

    def test_non_official_plan_is_unchanged(self) -> None:
        assert _combined_phase_plan(HARNESS, ALL_PHASES, spec_order=True) == [
            ("power", None),
            ("throughput", None),
            ("maintenance", None),
        ]
        assert _combined_phase_plan(HARNESS, {"power", "throughput"}, spec_order=True) == [
            ("power", None),
            ("throughput", None),
        ]

    def test_official_flag_is_ignored_when_spec_order_is_declined(self) -> None:
        plan = _combined_phase_plan(HARNESS, {"power", "throughput"}, spec_order=False, official=True)

        assert plan == [("power", None), ("throughput", None)]

    def test_only_official_runs_use_the_two_run_plan(self) -> None:
        phases = {"power", "throughput"}

        assert _official_combined_plan(HARNESS, {"official": True}, phases, spec_order=True)
        assert not _official_combined_plan(HARNESS, {"official": False}, phases, spec_order=True)
        assert not _official_combined_plan(
            resolve_combined_harness("tpcds"), {"official": True}, phases, spec_order=True
        )

    def test_official_run_requesting_maintenance_is_refused(self) -> None:
        run_config = {"official": True, "options": {"requested_phases": ["power", "throughput", "maintenance"]}}

        with pytest.raises(ValueError, match="no separate maintenance phase"):
            _official_combined_plan(HARNESS, run_config, ALL_PHASES, spec_order=True)


class TestRefreshSets:
    def test_run_two_continues_after_every_run_one_set(self) -> None:
        run_config = {"num_streams": STREAMS, "tpch_refresh_first_set": FIRST_SET}
        run_two_first_set = _tpch_run_refresh_first_set(run_config, SimpleNamespace(), 2)

        assert _tpch_run_refresh_first_set(run_config, SimpleNamespace(), 1) == FIRST_SET
        assert run_two_first_set == FIRST_SET + STREAMS + 1

    def test_the_benchmark_default_is_the_starting_set(self) -> None:
        benchmark = SimpleNamespace(tpch_refresh_first_set=7)

        assert _tpch_run_refresh_first_set({"num_streams": 2}, benchmark, 2) == 10


class TestRowRunMarker:
    row = {"query_id": 1, "execution_time_seconds": 0.1, "success": True}

    def test_run_two_power_rows_carry_the_marker(self) -> None:
        row = _power_query_result(self.row, stream_id=0, iteration=1, run_type="measurement", run=2)

        assert row["run"] == 2
        assert row["test_type"] == "power"
        assert row["stream_id"] == 0

    def test_run_one_power_rows_carry_no_marker(self) -> None:
        row = _power_query_result(self.row, stream_id=0, iteration=1, run_type="measurement")

        assert "run" not in row

    def test_run_two_power_error_rows_carry_the_marker(self) -> None:
        assert _power_test_error_result("boom", run=2)["run"] == 2
        assert "run" not in _power_test_error_result("boom")


class _RecordingAdapter(_LifecycleAdapter):
    supports_refresh_functions = True

    def __init__(self, order: list[str], power_configs: list[dict[str, Any]], **config: Any) -> None:
        super().__init__(**config)
        self.order = order
        self.power_configs = power_configs

    def _execute_tpch_power_test(self, benchmark: Any, connection: Any, run_config: dict) -> list[dict[str, Any]]:
        run_number = run_config.get("_tpch_run", 1)
        self.order.append(f"power {run_number}")
        self.power_configs.append(dict(run_config))
        self._last_power_test_result = SimpleNamespace(
            power_at_size=float(run_number),
            query_results=[],
            queries_executed=1,
            success=True,
            start_time="2026-01-01T00:00:00",
            end_time="2026-01-01T00:00:01",
        )
        row = {
            "query_id": 1,
            "execution_time_seconds": 0.5 * run_number,
            "status": "SUCCESS",
            "rows_returned": 1,
            "test_type": "power",
            "stream_id": 0,
            "iteration": 1,
            "run_type": "measurement",
        }
        return [{**row, "run": 2} if run_number == 2 else row]


class _FakeThroughputTest:
    order: list[str] = []
    configs: list[Any] = []

    def __init__(self, *, num_streams: int, **_kwargs: Any) -> None:
        self.num_streams = num_streams

    def run(self, config: Any) -> TPCHThroughputTestResult:
        self.configs.append(config)
        self.order.append(f"throughput {config.run}")
        streams = [
            ThroughputStreamResult(
                stream_id=stream_id,
                start_time=0.0,
                end_time=1.0,
                duration=1.0,
                queries_executed=1,
                queries_successful=1,
                queries_failed=0,
                success=True,
                query_results=[{"query_id": 1, "success": True, "execution_time_seconds": 1.0, "result_count": 1}],
            )
            for stream_id in range(config.first_stream_id, config.first_stream_id + config.num_streams)
        ]
        return TPCHThroughputTestResult(
            config=config,
            start_time="2026-01-01T00:00:00",
            end_time="2026-01-01T00:10:00",
            total_time=10.0,
            throughput_at_size=1.0,
            streams_executed=config.num_streams,
            streams_successful=config.num_streams,
            stream_results=streams,
            success=True,
            stream_numbering={"basis": "tpc_spec_throughput_streams_1_to_s", "first_stream_id": config.first_stream_id},
        )


def _run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, official: bool
) -> tuple[Any, list[str], list[dict[str, Any]], Any]:
    order: list[str] = []
    _FakeThroughputTest.order = order
    _FakeThroughputTest.configs = []
    power_configs: list[dict[str, Any]] = []
    monkeypatch.setattr("benchbox.core.tpch.throughput_test.TPCHThroughputTest", _FakeThroughputTest)
    monkeypatch.setattr("benchbox.platforms.base.execution.require_throughput_stream_capability", lambda *a, **k: None)

    adapter = _RecordingAdapter(order, power_configs, existing_databases=[False])
    benchmark = _LifecycleBenchmark(tmp_path)
    benchmark.tpch_refresh_first_set = FIRST_SET
    result = adapter.run_benchmark(
        benchmark,
        benchmark_name="tpch",
        test_execution_type="combined",
        scale_factor=1.0,
        num_streams=STREAMS,
        output_dir=tmp_path,
        official=official,
        options={"requested_phases": ["power", "throughput"]},
    )
    return result, order, power_configs, adapter


@pytest.fixture
def official_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Any, list[str], list[dict[str, Any]], Any]:
    return _run(monkeypatch, tmp_path, official=True)


class TestOfficialRun:
    def test_phases_run_power_throughput_power_throughput(self, official_run: tuple[Any, ...]) -> None:
        _result, order, _power_configs, _adapter = official_run

        assert order == ["power 1", "throughput 1", "power 2", "throughput 2"]

    def test_both_runs_reach_the_result(self, official_run: tuple[Any, ...]) -> None:
        result, _order, _power_configs, _adapter = official_run
        phases = result.phases

        assert phases.power_test.power_at_size == 1.0
        assert phases.power_test_2.power_at_size == 2.0
        run_one_power = [e.execution_time_ms for e in phases.power_test.query_executions if e.test_type == "power"]
        assert run_one_power == [500.0]
        assert len(phases.power_test.query_executions) == 1 + STREAMS
        assert [execution.execution_time_ms for execution in phases.power_test_2.query_executions] == [1000.0]
        assert [stream.stream_id for stream in phases.throughput_test.streams] == [1, 2, 3]
        assert [stream.stream_id for stream in phases.throughput_test_2.streams] == [4, 5, 6]

    def test_run_two_state_does_not_leak_into_the_next_run(self, official_run: tuple[Any, ...]) -> None:
        _result, _order, _power_configs, adapter = official_run

        assert adapter._second_power_test_result is None
        assert adapter._second_throughput_test_result is None
        assert adapter._last_power_test_result is None

    def test_refresh_sets_continue_across_the_two_runs(self, official_run: tuple[Any, ...]) -> None:
        _result, _order, power_configs, _adapter = official_run
        throughput_first_sets = [config.refresh_first_set for config in _FakeThroughputTest.configs]

        assert [config.get("tpch_refresh_first_set") for config in power_configs] == [None, FIRST_SET + STREAMS + 1]
        assert throughput_first_sets == [FIRST_SET, FIRST_SET + STREAMS + 1]

    def test_run_two_throughput_streams_follow_run_one(self, official_run: tuple[Any, ...]) -> None:
        _result, _order, _power_configs, _adapter = official_run
        first, second = _FakeThroughputTest.configs

        assert (first.first_stream_id, first.run) == (1, 1)
        assert (second.first_stream_id, second.run) == (STREAMS + 1, 2)

    def test_non_official_run_keeps_a_single_power_and_throughput(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        result, order, power_configs, _adapter = _run(monkeypatch, tmp_path, official=False)

        assert order == ["power 1", "throughput 1"]
        assert "_tpch_run" not in power_configs[0]
        assert result.phases.power_test_2 is None
        assert result.phases.throughput_test_2 is None
        assert _FakeThroughputTest.configs[0].run == 1


@pytest.mark.parametrize(("run_number", "marker", "stream_ids"), [(1, None, {1, 2, 3}), (2, 2, {4, 5, 6})])
def test_throughput_rows_carry_the_run_marker_only_for_run_two(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, run_number: int, marker: int | None, stream_ids: set[int]
) -> None:
    _FakeThroughputTest.order = []
    _FakeThroughputTest.configs = []
    monkeypatch.setattr("benchbox.core.tpch.throughput_test.TPCHThroughputTest", _FakeThroughputTest)
    monkeypatch.setattr("benchbox.platforms.base.execution.require_throughput_stream_capability", lambda *a, **k: None)
    adapter = _RecordingAdapter([], [])

    rows = adapter._execute_tpch_throughput_test(
        SimpleNamespace(), SimpleNamespace(), {"scale_factor": 1.0, "num_streams": STREAMS, "_tpch_run": run_number}
    )

    assert {row["stream_id"] for row in rows} == stream_ids
    assert {row.get("run") for row in rows} == {marker}
