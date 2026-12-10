from __future__ import annotations

import tempfile
from types import SimpleNamespace
from typing import Any

import pytest

from benchbox.core.results.builder import BenchmarkInfoInput, ResultBuilder
from benchbox.core.results.platform_info import PlatformInfoInput
from benchbox.platforms.dataframe import benchmark_mixin, tpch_full_spec
from benchbox.platforms.dataframe.benchmark_mixin import BenchmarkExecutionMixin, DataFramePhases

pytestmark = [pytest.mark.unit, pytest.mark.fast]

STREAMS = 2


class _Host:
    supports_dataframe_throughput = True
    platform_name = "fake"
    _plan_capture_phase_scope = BenchmarkExecutionMixin._plan_capture_phase_scope

    def __init__(self) -> None:
        self.power_runs: list[Any] = []

    def _execute_queries_phase(self, *, power_refresh: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.power_runs.append(power_refresh)
        return [{"query_id": str(query), "status": "SUCCESS", "test_type": "power", "stream_id": 0} for query in (1, 2)]


def _plan(first_set: int, owns_refresher: bool = True) -> Any:
    directory = tempfile.TemporaryDirectory()
    return tpch_full_spec.TpchRefreshPlan(
        SimpleNamespace(discard=lambda: None), first_set, object(), directory, owns_refresher=owns_refresher
    )


def _run(monkeypatch: pytest.MonkeyPatch, *, official: bool) -> tuple[_Host, list[dict[str, Any]], list[dict], Any]:
    host = _Host()
    throughput_calls: list[dict[str, Any]] = []
    plans: list[Any] = []

    def resolve_plan(*_: Any) -> Any:
        plan = _plan(1)
        plans.append(plan)
        return plan

    def second_plan(plan: Any, *_: Any) -> Any:
        second = _plan(plan.first_set + STREAMS + 1, owns_refresher=False)
        plans.append(second)
        return second

    def throughput(adapter: Any, ctx: Any, config: Any, plan: Any, verbose: bool, *, qgen: Any = None, run: int = 1):
        throughput_calls.append({"first_set": plan.first_set, "run": run})
        row = {"query_id": "1", "status": "SUCCESS", "test_type": "throughput", "stream_id": 1}
        return SimpleNamespace(run=run), [{**row, "run": run} if run == 2 else row]

    monkeypatch.setattr(tpch_full_spec, "resolve_refresh_plan", resolve_plan)
    monkeypatch.setattr(tpch_full_spec, "second_run_plan", second_plan)
    monkeypatch.setattr(tpch_full_spec, "run_throughput", throughput)
    monkeypatch.setattr(tpch_full_spec, "resolve_stream_count", lambda config: STREAMS)
    monkeypatch.setattr(benchmark_mixin, "_refresh_requested", lambda *_: True)
    monkeypatch.setattr(benchmark_mixin, "run_stop_requested", lambda: False)
    monkeypatch.setattr(benchmark_mixin, "_record_power_stop", lambda builder: None)
    monkeypatch.setattr(benchmark_mixin, "resolve_native_query_generator", lambda benchmark: None)

    builder = ResultBuilder(
        BenchmarkInfoInput(name="TPC-H", scale_factor=1.0, test_type="combined", benchmark_id="tpch"),
        PlatformInfoInput(name="Polars", execution_mode="dataframe"),
    )
    config = SimpleNamespace(name="tpch", scale_factor=1.0, concurrency=STREAMS, official=official, options={})
    rows = BenchmarkExecutionMixin._execute_query_phases(
        host, object(), builder, DataFramePhases(power=True, throughput=True), config, None, None
    )
    return host, rows, throughput_calls, builder


def test_official_runs_perform_power_throughput_power_throughput(monkeypatch: pytest.MonkeyPatch) -> None:
    host, rows, throughput_calls, builder = _run(monkeypatch, official=True)

    assert len(host.power_runs) == 2
    assert [call["run"] for call in throughput_calls] == [1, 2]
    assert [row.get("run") for row in rows if row["test_type"] == "power"] == [None, None, 2, 2]
    assert [row.get("run") for row in rows if row["test_type"] == "throughput"] == [None, 2]
    assert builder._power_refresh[0] == 1
    assert builder._power_refresh_2[0] == 1 + STREAMS + 1
    assert builder._throughput_phase_2.run == 2
    assert [call["first_set"] for call in throughput_calls] == [1, 1 + STREAMS + 1]


def test_non_official_runs_perform_a_single_run(monkeypatch: pytest.MonkeyPatch) -> None:
    host, rows, throughput_calls, builder = _run(monkeypatch, official=False)

    assert len(host.power_runs) == 1
    assert [call["run"] for call in throughput_calls] == [1]
    assert all("run" not in row for row in rows)
    assert builder._power_refresh_2 is None
    assert builder._throughput_phase_2 is None


def test_the_second_run_plan_continues_the_sets_and_leaves_the_shared_refresher_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    discarded: list[int] = []
    first = tpch_full_spec.TpchRefreshPlan(
        SimpleNamespace(discard=lambda: discarded.append(1)), 1, object(), tempfile.TemporaryDirectory()
    )
    monkeypatch.setattr(
        tpch_full_spec,
        "generate_refresh_update_sets",
        lambda scale, first_set, count, directory, backend: {first_set: "set"},
    )
    monkeypatch.setattr(tpch_full_spec, "resolve_bound_backend", lambda *_: None)

    second = tpch_full_spec.second_run_plan(
        first, None, SimpleNamespace(scale_factor=1.0, concurrency=STREAMS, options={})
    )

    assert second.first_set == 1 + STREAMS + 1
    assert second.refresher is first.refresher
    second.close()
    assert discarded == []
    first.close()
    assert discarded == [1]
