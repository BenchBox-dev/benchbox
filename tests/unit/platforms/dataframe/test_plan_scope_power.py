from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from benchbox.core.dataframe.query import DataFrameQuery
from benchbox.core.schemas import BenchmarkConfig
from benchbox.core.tpch import dataframe_throughput
from benchbox.core.tpch.streams import TPCHStreams
from benchbox.platforms.dataframe import benchmark_mixin
from benchbox.platforms.dataframe.benchmark_mixin import DataFramePhases, DataFrameRunOptions
from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter
from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.usefixtures("sufficient_dataframe_memory")]

FAMILIES = [
    pytest.param(PolarsDataFrameAdapter, id="expression"),
    pytest.param(PandasDataFrameAdapter, id="pandas"),
]
SCOPES = [pytest.param("power", id="scope-power"), pytest.param("all", id="default")]


def _config(scope: str, *, name: str = "tpch", iterations: int = 1) -> BenchmarkConfig:
    return BenchmarkConfig(
        name=name,
        display_name=name,
        scale_factor=1.0,
        capture_plans=True,
        plan_capture_scope=scope,
        options={"power_warmup_iterations": 0, "power_iterations": iterations},
    )


def _prepared(adapter_cls: type, scope: str) -> Any:
    adapter = adapter_cls()
    adapter.plan_capture_scope = scope
    adapter._plan_capture_phase = None
    return adapter


class _Refresh:
    def __init__(self, adapter: Any, seen: list[tuple[str, bool]]) -> None:
        self._adapter = adapter
        self._seen = seen

    def start(self) -> bool:
        self._seen.append(("maintenance", self._adapter._plan_capture_in_scope()))
        return True

    def finish(self) -> None:
        self._seen.append(("maintenance", self._adapter._plan_capture_in_scope()))


@pytest.mark.parametrize("adapter_cls", FAMILIES)
@pytest.mark.parametrize("scope", SCOPES)
def test_power_and_maintenance_scope_follow_the_phase(adapter_cls: type, scope: str) -> None:
    seen: list[tuple[str, bool]] = []
    adapter = _prepared(adapter_cls, scope)
    queries = [
        DataFrameQuery(query_id=f"Q{i}", query_name="q", description="q", expression_impl=lambda c: c) for i in (1, 2)
    ]
    adapter._get_queries_for_benchmark = lambda *args, **kwargs: queries

    def single(**kwargs: Any) -> dict[str, Any]:
        seen.append(("power", kwargs["capture_plans"]))
        return {"query_id": kwargs["query"].query_id, "status": "SUCCESS"}

    adapter._execute_single_measurement_query = single
    with adapter._plan_capture_phase_scope("power"):
        adapter._run_measurement_iterations(
            ctx=None,
            measurement_iterations=1,
            warmup_iterations=0,
            total_queries=2,
            benchmark_config=_config(scope),
            benchmark_instance=None,
            skip_query_ids=set(),
            query_filter=None,
            monitor=None,
            run_options=None,
            query_results=[],
            executed_query_ids=[],
            power_refresh=_Refresh(adapter, seen),
        )

    assert [flag for name, flag in seen if name == "power"] == [True, True]
    assert [flag for name, flag in seen if name == "maintenance"] == [scope == "all"] * 2
    assert adapter._plan_capture_phase is None


@pytest.mark.parametrize("scope", SCOPES)
def test_real_throughput_streams_never_capture_and_power_is_in_scope(
    monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    monkeypatch.setattr(
        dataframe_throughput,
        "get_tpch_dataframe_queries",
        lambda stream_id: [
            SimpleNamespace(query_id=f"Q{number}")
            for number in TPCHStreams.PERMUTATION_MATRIX[stream_id % len(TPCHStreams.PERMUTATION_MATRIX)]
        ],
    )
    monkeypatch.setattr(
        dataframe_throughput,
        "get_tpch_query_extracted_parameters",
        lambda query_id, seed, scale_factor, backend=None, **kwargs: {"seed": seed, "query": query_id},
    )
    adapter = PolarsDataFrameAdapter()
    adapter.plan_capture_scope = scope
    adapter._plan_capture_phase = None
    in_scope: list[bool] = []
    profiled: list[Any] = []

    def execute_query(ctx: Any, query: Any) -> dict[str, Any]:
        in_scope.append(adapter._plan_capture_in_scope())
        return {"query_id": query.query_id, "status": "SUCCESS", "execution_time_seconds": 0.001, "rows_returned": 1}

    adapter.execute_query = execute_query
    adapter.execute_query_profiled = lambda *args, **kwargs: profiled.append(args)
    power_scope: list[bool] = []

    def power(**kwargs: Any) -> list[dict[str, Any]]:
        power_scope.append(adapter._plan_capture_in_scope())
        return []

    adapter._execute_queries_phase = power

    rows = adapter._execute_query_phases(
        ctx=SimpleNamespace(snapshot=lambda: None),
        builder=Mock(),
        phases=DataFramePhases(power=True, throughput=True),
        benchmark_config=_config(scope).model_copy(update={"concurrency": 2}),
        benchmark_instance=None,
        monitor=None,
    )

    throughput_rows = [row for row in rows if row["test_type"] == "throughput"]
    assert len(throughput_rows) == 44
    assert in_scope == [scope == "all"] * 44
    assert not profiled
    assert not any("query_plan" in row for row in throughput_rows)
    if scope == "all":
        assert all(row["plan_capture_reason"] == "unsupported" for row in throughput_rows)
    else:
        assert all("plan_capture_reason" not in row for row in throughput_rows)
    assert power_scope == [True]
    assert adapter._plan_capture_phase is None


@pytest.mark.parametrize("adapter_cls", FAMILIES)
@pytest.mark.parametrize("scope", SCOPES)
def test_run_scope_reaches_the_adapter_and_the_stats(
    adapter_cls: type, scope: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded: dict[str, Any] = {}
    real = benchmark_mixin.compute_plan_capture_stats

    def spy(rows, capture, **kwargs):
        recorded.update(kwargs)
        return real(rows, capture, **kwargs)

    monkeypatch.setattr(benchmark_mixin, "compute_plan_capture_stats", spy)
    adapter = adapter_cls()
    adapter._execute_query_phases = lambda **kwargs: [
        {"query_id": "1", "status": "SUCCESS", "test_type": "power", "run_type": "measurement", "rows_returned": 1},
        {
            "query_id": "2",
            "status": "SUCCESS",
            "test_type": "throughput",
            "run_type": "measurement",
            "stream_id": 1,
            "rows_returned": 1,
        },
    ]

    result = adapter.run_benchmark(
        SimpleNamespace(),
        benchmark_config=_config(scope, name="dummy"),
        phases=DataFramePhases(load=False, execute=True),
        options=DataFrameRunOptions(prefer_parquet=False),
    )

    assert adapter.plan_capture_scope == scope
    assert recorded["scope"] == scope
    assert result.plan_capture_failures == (1 if scope == "power" else 2)


def test_strict_capture_cannot_succeed_on_an_unprofiled_measurement():
    from benchbox.core.errors import PlanCaptureError

    adapter = PolarsDataFrameAdapter()
    adapter._execute_query_phases = lambda **kwargs: [
        {"query_id": "1", "status": "SUCCESS", "test_type": "throughput", "run_type": "measurement"}
    ]
    config = _config("all", name="dummy").model_copy(update={"strict_plan_capture": True})
    with pytest.raises(PlanCaptureError, match="not_captured"):
        adapter.run_benchmark(
            SimpleNamespace(),
            benchmark_config=config,
            phases=DataFramePhases(load=False, execute=True),
            options=DataFrameRunOptions(prefer_parquet=False),
        )


def test_benchmark_config_defaults_to_every_phase() -> None:
    assert BenchmarkConfig(name="tpch", display_name="TPC-H").plan_capture_scope == "all"
