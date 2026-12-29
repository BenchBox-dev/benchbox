from __future__ import annotations

import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from benchbox.core.plan_capture_phase import propagate_query_execution_metadata
from benchbox.core.results.models import ThroughputTestPhase
from benchbox.core.schemas import MIN_THROUGHPUT_STREAMS
from benchbox.core.throughput.entrypoints import finalize_throughput_metrics
from benchbox.core.throughput.result import timed_out_query_rows
from benchbox.core.tpc_spec import refresh_functions_enabled
from benchbox.core.tpch.dataframe_refresh import DataFrameRefresher, execute_refresh_function
from benchbox.core.tpch.dataframe_throughput import DataFrameTPCHThroughputTest
from benchbox.core.tpch.platform_power import _power_test_error_result
from benchbox.core.tpch.refresh import TPCHRefreshUpdateSet, generate_refresh_update_sets
from benchbox.core.tpch.throughput_test import TPCHThroughputTestConfig, _derive_query_seed
from benchbox.core.validation.stream_checks import QueryGeneration
from benchbox.platforms.base.execution import TestDriversMixin, _throughput_config_options, _throughput_row_status
from benchbox.platforms.base.result_capture import ResultCaptureMixin
from benchbox.utils.datagen_backend import resolve_bound_backend


class _ThroughputPhaseFactory:
    _format_timestamp = staticmethod(ResultCaptureMixin._format_timestamp)
    _infer_query_result_run_type = staticmethod(TestDriversMixin._infer_query_result_run_type)
    create = ResultCaptureMixin._create_throughput_phase


@dataclass
class TpchRefreshPlan:
    refresher: DataFrameRefresher
    first_set: int
    power_update_set: TPCHRefreshUpdateSet
    directory: tempfile.TemporaryDirectory[str]
    power_functions: list[dict[str, Any]] = field(default_factory=list)
    owns_refresher: bool = True

    def close(self) -> None:
        if self.owns_refresher:
            self.refresher.discard()
        self.directory.cleanup()


class PowerRefresh:
    def __init__(self, plan: TpchRefreshPlan) -> None:
        self._plan = plan
        self._started = False
        self._rf2_attempted = False
        self.error: str | None = None

    def start(self) -> bool:
        self._started = True
        rf1 = self._run("RF1")
        if rf1["status"] == "SUCCESS":
            return True
        self._rf2_attempted = True
        self._plan.power_functions.append(
            {
                "function": "RF2",
                "update_set": self._plan.first_set,
                "duration_ms": 0,
                "rows": 0,
                "status": "SKIPPED",
                "check_status": "NOT_RUN",
                "error": "RF1 failed; RF2 was not run",
            }
        )
        self.error = f"TPC-H Power Test refresh RF1 failed: {rf1['error']}"
        return False

    def finish(self) -> None:
        if not self._started or self._rf2_attempted:
            return
        self._rf2_attempted = True
        rf2 = self._run("RF2")
        if rf2["status"] != "SUCCESS":
            self.error = f"TPC-H Power Test refresh RF2 failed: {rf2['error']}"

    def _run(self, function: str) -> dict[str, Any]:
        result = execute_refresh_function(self._plan.refresher, function, self._plan.power_update_set, check=True)
        self._plan.power_functions.append(result)
        return result


def _benchmark_option(benchmark_config: Any, benchmark: Any, name: str, default: Any) -> Any:
    options = (getattr(benchmark_config, "options", None) or {}).get("benchmark_options") or {}
    for key in (name, name.replace("_", "-")):
        if key in options:
            return options[key]
    return getattr(benchmark, name, default)


def resolve_refresh_plan(adapter: Any, benchmark: Any, benchmark_config: Any, ctx: Any) -> TpchRefreshPlan | None:
    if str(getattr(benchmark_config, "name", "")).lower() != "tpch":
        return None
    if not refresh_functions_enabled(getattr(benchmark_config, "options", None), benchmark):
        return None
    backend_factory = getattr(adapter, "tpch_refresh_backend", None)
    backend = backend_factory() if callable(backend_factory) else None
    if backend is None:
        raise NotImplementedError(
            f"TPC-H refresh functions are not supported by DataFrame platform '{adapter.platform_name}'"
        )
    first_set = _benchmark_option(benchmark_config, benchmark, "tpch_refresh_first_set", 1)
    if isinstance(first_set, bool) or not isinstance(first_set, int) or first_set < 1:
        raise ValueError(f"tpch_refresh_first_set must be a positive integer, got {first_set!r}")
    return _plan_for_set(DataFrameRefresher(ctx, backend), benchmark, benchmark_config, first_set, True)


def _plan_for_set(
    refresher: DataFrameRefresher, benchmark: Any, benchmark_config: Any, first_set: int, owns_refresher: bool
) -> TpchRefreshPlan:
    directory = tempfile.TemporaryDirectory(prefix="benchbox-tpch-refresh-")
    try:
        update_set = generate_refresh_update_sets(
            benchmark_config.scale_factor,
            first_set,
            1,
            Path(directory.name),
            backend=resolve_bound_backend(benchmark, getattr(benchmark_config, "options", None)),
        )[first_set]
    except BaseException:
        directory.cleanup()
        raise
    return TpchRefreshPlan(refresher, first_set, update_set, directory, owns_refresher=owns_refresher)


def second_run_plan(plan: TpchRefreshPlan, benchmark: Any, benchmark_config: Any) -> TpchRefreshPlan:
    first_set = plan.first_set + resolve_stream_count(benchmark_config) + 1
    return _plan_for_set(plan.refresher, benchmark, benchmark_config, first_set, False)


def resolve_stream_count(benchmark_config: Any) -> int:
    streams = getattr(benchmark_config, "concurrency", None)
    if streams is None:
        return MIN_THROUGHPUT_STREAMS
    if isinstance(streams, bool) or not isinstance(streams, int) or streams < MIN_THROUGHPUT_STREAMS:
        raise ValueError(f"--streams must be an integer of at least {MIN_THROUGHPUT_STREAMS}; got {streams!r}")
    return streams


def failed_power_row(error: str, run: int = 1) -> dict[str, Any]:
    return {**_power_test_error_result(error, iteration=1, run_type="measurement", run=run), "stream_id": 0}


def run_throughput(
    adapter: Any,
    ctx: Any,
    benchmark_config: Any,
    plan: TpchRefreshPlan | None,
    verbose: bool,
    *,
    qgen: Any | None = None,
    run: int = 1,
) -> tuple[ThroughputTestPhase, list[dict[str, Any]]]:
    options = getattr(benchmark_config, "options", None) or {}
    streams = resolve_stream_count(benchmark_config)
    run_config = {
        "verbose": verbose,
        "cancel_on_timeout": options.get("cancel_on_timeout", False),
        "stream_timeout_seconds": options.get("stream_timeout_seconds"),
        "query_subset": getattr(benchmark_config, "queries", None),
        "seed": options.get("seed"),
    }
    first_stream_id = streams + 1 if run == 2 else 1
    config = TPCHThroughputTestConfig(
        scale_factor=benchmark_config.scale_factor,
        num_streams=streams,
        refresh_functions=plan is not None,
        refresh_first_set=plan.first_set if plan is not None else 1,
        official=bool(getattr(benchmark_config, "official", False)),
        first_stream_id=first_stream_id,
        run=run,
        **_throughput_config_options(run_config),
    )
    test = DataFrameTPCHThroughputTest(
        ctx,
        plan.refresher if plan is not None else None,
        adapter.execute_query,
        scale_factor=config.scale_factor,
        num_streams=streams,
        verbose=verbose,
        refresh_first_set=config.refresh_first_set,
        datagen_backend=options.get("datagen_backend"),
        qgen=qgen,
    )
    result = test.run(config=config)
    finalize_throughput_metrics(result, streams, config.query_subset)
    phase = _ThroughputPhaseFactory().create(result)
    rows = []
    for stream in result.stream_results:
        for query_result in stream.query_results:
            position = query_result.get("position")
            row = {
                "query_id": query_result.get("query_id"),
                "execution_time_seconds": query_result.get("execution_time_seconds", 0.0),
                "status": _throughput_row_status(query_result),
                "rows_returned": query_result.get("result_count", 0),
                "test_type": "throughput",
                "stream_id": stream.stream_id,
                "iteration": 1,
                "run_type": "measurement",
            }
            if getattr(benchmark_config, "capture_plans", False) and adapter._plan_capture_in_scope():
                row["plan_capture_reason"] = "unsupported"
                row["plan_capture_error"] = "DataFrame throughput does not support query plan capture"
            row["data_refreshed"] = plan is not None
            if isinstance(position, int) and position >= 1:
                logical_id = stream.stream_id - first_stream_id + 1
                row["generation"] = QueryGeneration(
                    seed=_derive_query_seed(
                        config.base_seed + logical_id, logical_id, position - 1, official=config.official
                    )
                )
            if not query_result.get("success"):
                row["error"] = query_result.get("error", "Unknown error")
            propagate_query_execution_metadata(query_result, row)
            if run == 2:
                row["run"] = run
            rows.append(row)
    rows.extend(
        {
            **row,
            "iteration": 1,
            "run_type": "measurement",
            "data_refreshed": plan is not None,
            **({"run": run} if run == 2 else {}),
        }
        for row in timed_out_query_rows(result)
    )
    return phase, rows
