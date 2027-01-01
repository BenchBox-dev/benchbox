from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pandas as pd
import pytest

from benchbox.core.benchmark_loader import get_core_benchmark_class
from benchbox.core.benchmark_registry import get_benchmark_default_scale, list_benchmark_ids
from benchbox.core.dataframe.query import DataFrameQuery
from benchbox.core.expected_results.models import ValidationMode, ValidationResult
from benchbox.core.operations import OperationExecutor
from benchbox.core.platform_manifest import PLATFORM_MANIFEST
from benchbox.core.platform_registry import PlatformRegistry
from benchbox.core.results.fetch_mode import FETCH_MODE_ARROW, FETCH_MODE_PLATFORMS, FETCH_MODES
from benchbox.core.results.models import BenchmarkResults
from benchbox.core.results.platform_timing import (
    StatementTiming,
    deferred_platform_timing,
    throughput_stream_context,
)
from benchbox.core.results.query_execution import query_execution_from_legacy_dict
from benchbox.core.results.schema import build_result_payload
from benchbox.core.results.timer_scope import TIMING_METHOD_QUERY_ONLY
from benchbox.core.results.timing_fields import THROUGHPUT_LOOKUP_SKIPPED
from benchbox.core.validation.query_validation import QueryValidator
from benchbox.platforms import dataframe
from benchbox.platforms.base.arrow_result import ArrowRows
from benchbox.platforms.base.result_capture import materialized_result_validation
from benchbox.platforms.dataframe import DATAFRAME_PLATFORMS, DataFrameFamily
from tests.unit.platforms._execution_lifecycle import (
    ARROW_BYTES,
    COLUMNS,
    FETCH_SECONDS,
    MEASURED_SECONDS,
    NAMED_ROW_BYTES,
    QUERY,
    RECIPES,
    ROW_BYTES,
    ROWS,
    SUBMIT_SECONDS,
    VALIDATION_SECONDS,
    Lane,
    ManualClock,
    managed_job_keys,
    scripted_lane,
    sql_adapter_keys,
)

pytestmark = [pytest.mark.unit, pytest.mark.medium]

SQL_KEYS = sql_adapter_keys()
REQUEST_COUNT_GAPS = {"snowpark-connect": "counts session.sql and collect as two requests for one statement"}
ARROW_ONLY_ENGINES = {"datafusion"}
NAMED_ROW_KEYS = set(managed_job_keys()) - {"fabric-spark", "synapse-spark"}
DATAFRAME_BYTE_GAPS = {
    "pyspark": "reports no result_bytes for a Spark DataFrame",
    "lakesail": "reports no result_bytes for a Spark DataFrame",
}
NO_ROW_CHECK = "returns SUCCESS without checking rows"
NORMALIZATION_GAPS = {
    "athena": "adds data_scanned_bytes and query_execution_id, which the strict contract rejects",
    "snowpark-connect": "adds benchmark_type, scale_factor and validation_enabled, which the strict contract rejects",
}
ROW_REJECTION_GAPS = {
    **dict.fromkeys(["fabric-lakehouse", "fabric_dw", "motherduck", *managed_job_keys()], NO_ROW_CHECK),
}
ROW_COUNT_GAPS = {
    **ROW_REJECTION_GAPS,
    "fabric_dw": "execute_query does not accept the benchmark_type argument",
    "snowpark-connect": "accepts validate_row_count but never counts rows",
}
FETCH_FAILURE_GAPS = {"quanton": "falls back to staged results, which the seam tests cover"}
DATAFRAME_ONLY_KEYS = sorted(
    entry.key for entry in PLATFORM_MANIFEST if not entry.capabilities.get("supports_sql") and entry.adapter is None
)
IN_PROCESS_CLICKHOUSE_KEYS = {"clickhouse", "clickhouse-local"}
PLATFORM_TIMING_KEYS = [
    key
    for key in SQL_KEYS
    if PlatformRegistry.get_adapter_class(key).platform_timing_source is not None
    and key not in IN_PROCESS_CLICKHOUSE_KEYS
]
LOOKUP_MS = 1_000.0


def _expected_result_bytes(key: str, fetch_mode: str | None) -> int:
    if key in NAMED_ROW_KEYS:
        return NAMED_ROW_BYTES
    if fetch_mode == FETCH_MODE_ARROW or key in ARROW_ONLY_ENGINES:
        return ARROW_BYTES
    return ROW_BYTES


def _failure_cases() -> list[tuple[str, str]]:
    cases = [(key, stage) for key in SQL_KEYS for stage in ("submit", "fetch")]
    return [case for case in cases if case not in {(key, "fetch") for key in FETCH_FAILURE_GAPS}]


@contextmanager
def _expected_rows(lane: Lane, expected: int) -> Iterator[None]:
    def validate(_self: Any, *, query_id: str, actual_row_count: int, **_: Any) -> ValidationResult:
        lane.service.clock.advance(VALIDATION_SECONDS)
        matches = actual_row_count == expected
        return ValidationResult(
            is_valid=matches,
            query_id=query_id,
            expected_row_count=expected,
            actual_row_count=actual_row_count,
            validation_mode=ValidationMode.EXACT,
            error_message=None if matches else f"expected {expected} rows",
        )

    with patch.object(QueryValidator, "validate_query_result", validate):
        yield


@contextmanager
def _platform_history(lane: Lane) -> Iterator[list[int]]:
    lookups: list[int] = []

    def fetch(_connection: Any, requests: Any) -> list[StatementTiming]:
        lookups.append(len(requests))
        lane.service.clock.advance(VALIDATION_SECONDS)
        return [StatementTiming(f"statement-{index}", platform_ms=LOOKUP_MS) for index, _ in enumerate(requests)]

    with patch.object(lane.adapter, "fetch_request_timings", fetch):
        yield lookups


def _export(adapter: Any, rows: list[dict[str, Any]]) -> dict[str, Any]:
    succeeded = sum(row["status"] == "SUCCESS" for row in rows)
    result = BenchmarkResults(
        benchmark_name="tpch",
        platform=adapter.platform_name,
        scale_factor=1.0,
        execution_id="conformance",
        timestamp=datetime(2027, 1, 1, tzinfo=timezone.utc),
        duration_seconds=MEASURED_SECONDS,
        total_queries=len(rows),
        successful_queries=succeeded,
        failed_queries=len(rows) - succeeded,
        query_results=[{**row, "run_type": "measurement", "iteration": 1, "stream_id": 0} for row in rows],
    )
    adapter.stamp_timing_contract(result)
    return build_result_payload(result)


def test_every_registered_sql_adapter_is_exercised() -> None:
    assert set(RECIPES) == set(SQL_KEYS)
    for gaps in (REQUEST_COUNT_GAPS, NORMALIZATION_GAPS, ROW_COUNT_GAPS, ROW_REJECTION_GAPS, FETCH_FAILURE_GAPS):
        assert set(gaps) <= set(SQL_KEYS)


@pytest.mark.parametrize("key", SQL_KEYS)
def test_success_times_only_submission_and_fetch(key: str) -> None:
    with scripted_lane(key) as lane, deferred_platform_timing():
        result = lane.execute()

    assert result["status"] == "SUCCESS", result.get("error")
    assert result["query_id"] == "1"
    assert result["rows_returned"] == len(ROWS)
    assert result["execution_time_seconds"] == pytest.approx(MEASURED_SECONDS)
    assert result["request_count"] == 1 or key in REQUEST_COUNT_GAPS
    assert result["result_bytes"] == _expected_result_bytes(key, result.get("fetch_mode"))
    assert ("platform_timing" in result) == (lane.adapter.platform_timing_source is not None)
    assert lane.adapter.timing_method == TIMING_METHOD_QUERY_ONLY
    assert lane.service.submitted == 1


@pytest.mark.parametrize("key", [key for key in SQL_KEYS if key not in NORMALIZATION_GAPS])
def test_success_survives_strict_normalization(key: str) -> None:
    with scripted_lane(key) as lane, deferred_platform_timing():
        result = lane.execute()

    execution = query_execution_from_legacy_dict(result)

    assert execution.status == "SUCCESS"
    assert execution.rows_returned == len(ROWS)
    assert execution.execution_time_seconds == pytest.approx(MEASURED_SECONDS)
    assert execution.request_count == result["request_count"]
    assert execution.result_bytes == _expected_result_bytes(key, result.get("fetch_mode"))


@pytest.mark.parametrize(("key", "stage"), _failure_cases())
def test_failure_reports_the_cause_and_the_time_spent(key: str, stage: str) -> None:
    with scripted_lane(key, stage) as lane:
        result = lane.execute()

    execution = query_execution_from_legacy_dict(result)
    assert execution.status == "FAILED"
    assert execution.rows_returned == 0
    assert "service refused" in execution.error_message
    assert execution.error_type == "RuntimeError"
    assert execution.execution_time_seconds == pytest.approx(SUBMIT_SECONDS if stage == "submit" else MEASURED_SECONDS)
    assert lane.service.submitted == 1


@pytest.mark.parametrize("key", [key for key in SQL_KEYS if key not in ROW_COUNT_GAPS])
@pytest.mark.parametrize(("expected", "status"), [(len(ROWS), "SUCCESS"), (len(ROWS) + 1, "FAILED")])
def test_row_count_check_decides_status_outside_the_timer(key: str, expected: int, status: str) -> None:
    with scripted_lane(key) as lane, deferred_platform_timing(), _expected_rows(lane, expected):
        result = lane.execute(benchmark_type="tpch", scale_factor=1.0)

    assert result["status"] == status
    assert result["rows_returned"] == len(ROWS)
    assert result["execution_time_seconds"] == pytest.approx(MEASURED_SECONDS)
    assert result["row_count_validation"]["status"] == ("PASSED" if status == "SUCCESS" else "FAILED")
    assert result["row_count_validation"]["expected"] == expected
    if status == "FAILED":
        assert result["error"] == f"expected {expected} rows"


@pytest.mark.parametrize("key", [key for key in SQL_KEYS if key not in ROW_REJECTION_GAPS])
def test_rejected_rows_fail_the_query_outside_the_timer(key: str) -> None:
    def reject(_query_id: str, rows: Any) -> None:
        lane.service.clock.advance(VALIDATION_SECONDS)
        raise ValueError(f"rejected {[tuple(row) for row in rows]}")

    with scripted_lane(key) as lane, deferred_platform_timing(), materialized_result_validation(reject):
        result = lane.execute()

    assert result["status"] == "FAILED"
    assert result["error"] == f"rejected {list(ROWS)}"
    assert result["execution_time_seconds"] == pytest.approx(MEASURED_SECONDS)


@pytest.mark.parametrize("key", FETCH_MODE_PLATFORMS)
@pytest.mark.parametrize("mode", FETCH_MODES)
def test_fetch_mode_is_honored_recorded_and_exported(key: str, mode: str) -> None:
    delivered: list[bool] = []

    def inspect(_query_id: str, rows: Any) -> None:
        delivered.append(isinstance(rows, ArrowRows))

    with scripted_lane(key, fetch_mode=mode) as lane, materialized_result_validation(inspect):
        result = lane.execute()

    assert result["fetch_mode"] == mode
    assert result["result_bytes"] == _expected_result_bytes(key, mode)
    assert delivered == [mode == FETCH_MODE_ARROW or key in ARROW_ONLY_ENGINES]
    assert result["rows_returned"] == len(ROWS)
    assert result["execution_time_seconds"] == pytest.approx(MEASURED_SECONDS)
    payload = _export(lane.adapter, [result])
    assert payload["run"]["fetch_mode"] == mode
    assert payload["queries"][0]["fetch_mode"] == mode


@pytest.mark.parametrize("key", [key for key in PLATFORM_TIMING_KEYS if key not in NORMALIZATION_GAPS])
def test_deferred_platform_timing_resolves_into_the_export(key: str) -> None:
    with scripted_lane(key) as lane, _platform_history(lane) as lookups:
        with deferred_platform_timing() as deferred:
            result = lane.execute()
        assert lookups == []
        assert result["platform_timing"]["status"] == "unavailable"
        deferred.resolve()
        payload = _export(lane.adapter, [result])

    deferrable = lane.adapter.platform_history_deferrable
    assert lookups == ([1] if deferrable else [])
    assert payload["queries"][0]["platform_timing"]["status"] == ("valid" if deferrable else "unavailable")
    assert payload["queries"][0]["request_count"] == 1
    assert payload["queries"][0]["result_bytes"] == _expected_result_bytes(key, result.get("fetch_mode"))
    assert payload["queries"][0]["ms"] == pytest.approx(MEASURED_SECONDS * 1_000)
    assert payload["run"]["timing_method"] == TIMING_METHOD_QUERY_ONLY
    assert payload["run"]["platform_timing"]["source"] == lane.adapter.platform_timing_source
    assert payload["run"]["platform_timing"]["coverage"] == (1.0 if deferrable else 0.0)
    if deferrable:
        assert payload["queries"][0]["platform_timing"]["platform_ms"] == LOOKUP_MS


@pytest.mark.parametrize("key", PLATFORM_TIMING_KEYS)
def test_platform_history_lookup_is_immediate_untimed_and_skipped_for_streams(key: str) -> None:
    with scripted_lane(key) as lane, _platform_history(lane) as lookups:
        immediate = lane.execute()
        assert lookups == [1]
        with throughput_stream_context():
            streamed = lane.execute()

    assert lookups == [1]
    assert immediate["execution_time_seconds"] == pytest.approx(MEASURED_SECONDS)
    assert immediate["platform_timing"]["status"] == "valid"
    assert streamed["platform_timing"]["status"] == "unavailable"
    assert streamed["platform_timing"]["reason"] == THROUGHPUT_LOOKUP_SKIPPED


def test_polars_refuses_sql() -> None:
    adapter = PlatformRegistry.get_adapter_class("polars")()

    with pytest.raises(NotImplementedError):
        adapter.execute_query(None, QUERY, "1")


@pytest.mark.parametrize("key", DATAFRAME_ONLY_KEYS)
def test_dataframe_only_platforms_register_no_sql_adapter(key: str) -> None:
    with pytest.raises(ValueError, match="not registered"):
        PlatformRegistry.get_adapter_class(key)


class _ScriptedCuDFFrame(pd.DataFrame):
    @property
    def _constructor(self) -> type[_ScriptedCuDFFrame]:
        return _ScriptedCuDFFrame

    def to_pandas(self) -> pd.DataFrame:
        return pd.DataFrame(self)


def _pandas_frame() -> Any:
    return pd.DataFrame(ROWS, columns=COLUMNS)


def _dask_frame() -> Any:
    import dask.dataframe as dd

    return dd.from_pandas(_pandas_frame(), npartitions=1)


def _polars_frame() -> Any:
    import polars as pl

    return pl.LazyFrame(ROWS, schema=COLUMNS, orient="row")


def _datafusion_frame() -> Any:
    from datafusion import SessionContext

    return SessionContext().from_pydict(dict(zip(COLUMNS, map(list, zip(*ROWS, strict=True)), strict=True)))


def _pyspark_frame() -> Any:
    return SimpleNamespace(collect=lambda: list(ROWS), count=lambda: len(ROWS), take=lambda count: list(ROWS[:count]))


def _expected_dataframe_bytes(key: str) -> int:
    if key == "polars":
        return ROW_BYTES
    if key == "datafusion":
        return ARROW_BYTES
    return int(_pandas_frame().memory_usage(deep=True).sum())


DATAFRAME_LANES: dict[str, tuple[type, Any]] = {
    "pandas": (dataframe.PandasDataFrameAdapter, _pandas_frame),
    "dask": (dataframe.DaskDataFrameAdapter, _dask_frame),
    "cudf": (dataframe.CuDFDataFrameAdapter, lambda: _ScriptedCuDFFrame(ROWS, columns=COLUMNS)),
    "polars": (dataframe.PolarsDataFrameAdapter, _polars_frame),
    "datafusion": (dataframe.DataFusionDataFrameAdapter, _datafusion_frame),
    "pyspark": (dataframe.PySparkDataFrameAdapter, _pyspark_frame),
    "lakesail": (dataframe.LakeSailDataFrameAdapter, _pyspark_frame),
}


def _run_dataframe_query(key: str, tmp_path: Any, error: Exception | None = None) -> tuple[Any, dict[str, Any]]:
    from benchbox.platforms.dataframe import cudf_df

    clock = ManualClock()
    adapter_class, build_frame = DATAFRAME_LANES[key]
    options = {"execution_engine": "threaded"} if key == "dask" else {}
    with (
        patch.object(cudf_df, "CUDF_AVAILABLE", True),
        patch.object(adapter_class, "_configure_gpu", lambda _self: None, create=True),
    ):
        adapter = adapter_class(working_dir=tmp_path, **options)
    materialize = "collect" if adapter.family == "expression" else "_compute_result"

    def implementation(_context: Any) -> Any:
        clock.advance(SUBMIT_SECONDS)
        if error is not None:
            raise error
        return build_frame()

    def delayed(name: str, seconds: float) -> Any:
        original = getattr(adapter, name)

        def call(frame: Any) -> Any:
            clock.advance(seconds)
            return original(frame)

        return patch.object(adapter, name, call)

    query = DataFrameQuery("1", "probe", "probe", pandas_impl=implementation, expression_impl=implementation)
    with (
        patch("benchbox.utils.clock.perf_counter", clock),
        delayed(materialize, FETCH_SECONDS),
        delayed("get_row_count", VALIDATION_SECONDS),
    ):
        return adapter, adapter.execute_query(None, query)


def test_every_dataframe_platform_is_exercised() -> None:
    assert set(DATAFRAME_PLATFORMS) <= set(DATAFRAME_LANES)
    for key, info in DATAFRAME_PLATFORMS.items():
        expected = (
            dataframe.ExpressionFamilyAdapter
            if info.family is DataFrameFamily.EXPRESSION
            else dataframe.PandasFamilyAdapter
        )
        assert issubclass(DATAFRAME_LANES[key][0], expected)


@pytest.mark.parametrize("key", sorted(DATAFRAME_LANES))
def test_dataframe_success_follows_the_declared_timing_method(key: str, tmp_path: Any) -> None:
    adapter, result = _run_dataframe_query(key, tmp_path)

    execution = query_execution_from_legacy_dict(result)
    row_count_is_timed = adapter.timing_method < TIMING_METHOD_QUERY_ONLY
    assert execution.status == "SUCCESS", execution.error_message
    assert execution.rows_returned == len(ROWS)
    assert tuple(result["first_row"]) == ROWS[0]
    assert execution.request_count == 1
    assert key in DATAFRAME_BYTE_GAPS or execution.result_bytes == _expected_dataframe_bytes(key)
    assert execution.execution_time_seconds == pytest.approx(
        MEASURED_SECONDS + (VALIDATION_SECONDS if row_count_is_timed else 0)
    )


@pytest.mark.parametrize("key", sorted(DATAFRAME_LANES))
def test_dataframe_failure_normalizes(key: str, tmp_path: Any) -> None:
    _, result = _run_dataframe_query(key, tmp_path, error=RuntimeError("frame refused"))

    execution = query_execution_from_legacy_dict(result)
    assert execution.status == "FAILED"
    assert not execution.rows_returned
    assert "frame refused" in execution.error_message
    assert execution.execution_time_seconds == pytest.approx(SUBMIT_SECONDS)


PHASE_HARNESSES = {
    "power": {"tpch", "tpcds", "tpcdi"},
    "throughput": {"tpch", "tpcds"},
    "maintenance": {"tpch", "tpcds"},
    "combined": {"tpch", "tpcds"},
}


@dataclass
class Dispatched:
    lane: Lane
    config: dict[str, Any]
    benchmark: Any
    rows: list[dict[str, Any]] = field(default_factory=list)
    harness_calls: list[str] = field(default_factory=list)
    operations: list[str] = field(default_factory=list)
    checked_rows: list[Any] = field(default_factory=list)


def _instrument_benchmark(run: Dispatched) -> None:
    clock = run.lane.service.clock

    def execute_operation(operation_id: str, _connection: Any, **_: Any) -> Any:
        run.operations.append(operation_id)
        return SimpleNamespace(
            status="SUCCESS",
            success=True,
            write_duration_ms=MEASURED_SECONDS * 1_000,
            rows_affected=len(ROWS),
            error=None,
            validation_duration_ms=VALIDATION_SECONDS * 1_000,
            validation_passed=True,
            cleanup_duration_ms=0.0,
            cleanup_warning=None,
            skip_reason=None,
            executed_sql=None,
        )

    def validate(_query_id: str, rows: Any, **_: Any) -> None:
        clock.advance(VALIDATION_SECONDS)
        run.checked_rows.append(list(rows))

    if isinstance(run.benchmark, OperationExecutor):
        run.benchmark.execute_operation = execute_operation
    elif callable(getattr(run.benchmark, "validate_query_result", None)):
        run.benchmark.validate_query_result = validate


def _instrument_harnesses(run: Dispatched) -> None:
    def harness(label: str) -> Any:
        def execute(*_: Any) -> list[dict[str, Any]]:
            run.harness_calls.append(label)
            return [{"query_id": "1", "status": "SUCCESS", "execution_time_seconds": 1.0, "rows_returned": 2}]

        return execute

    for phase in ("power", "throughput", "maintenance"):
        for benchmark_id in PHASE_HARNESSES[phase]:
            setattr(run.lane.adapter, f"_execute_{benchmark_id}_{phase}_test", harness(f"{benchmark_id}:{phase}"))


def _dispatch(benchmark_id: str, phase: str) -> Dispatched:
    benchmark = get_core_benchmark_class(benchmark_id)(scale_factor=get_benchmark_default_scale(benchmark_id))
    config = {
        "benchmark_name": benchmark_id,
        "test_execution_type": phase,
        "iterations": 1,
        "warm_up_iterations": 1,
        "options": {"requested_phases": ["power" if phase == "combined" else phase]},
    }
    with scripted_lane("postgresql") as lane:
        run = Dispatched(lane, config, benchmark)
        _instrument_benchmark(run)
        _instrument_harnesses(run)
        with (
            _expected_rows(lane, len(ROWS)),
            patch.object(lane.adapter, "_get_dialect_queries", lambda *_, **__: {"1": QUERY}),
        ):
            run.rows = lane.adapter._execute_queries_by_type(benchmark, lane.connection, config)
    return run


def _harness_cases(*, dedicated: bool) -> list[tuple[str, str]]:
    return [
        (benchmark_id, phase)
        for benchmark_id in list_benchmark_ids()
        for phase, harnessed in PHASE_HARNESSES.items()
        if (benchmark_id in harnessed) is dedicated and (benchmark_id, phase) not in REFUSED_PHASES
    ]


REFUSED_PHASES = {("tpcds_obt", phase) for phase in ("throughput", "maintenance", "combined")}


@pytest.mark.parametrize(("benchmark_id", "phase"), _harness_cases(dedicated=True))
def test_dedicated_benchmark_harness_owns_its_phase(benchmark_id: str, phase: str) -> None:
    run = _dispatch(benchmark_id, phase)

    assert run.harness_calls == [f"{benchmark_id}:{'power' if phase == 'combined' else phase}"]
    assert run.lane.service.submitted == 0
    assert [row["run_type"] for row in run.rows] == ["measurement"]


@pytest.mark.parametrize(("benchmark_id", "phase"), _harness_cases(dedicated=False))
def test_generic_benchmark_harness_executes_every_run(benchmark_id: str, phase: str) -> None:
    run = _dispatch(benchmark_id, phase)

    run_types = ["warmup", "measurement"] if phase == "power" else ["measurement"]
    runs_operations = isinstance(run.benchmark, OperationExecutor)
    assert run.harness_calls == []
    assert run.operations == (["1"] * len(run_types) if runs_operations else [])
    assert run.lane.service.submitted == (0 if runs_operations else len(run_types))
    assert [row["run_type"] for row in run.rows] == run_types
    assert {row["test_type"] for row in run.rows} == {"power"}
    assert run.config.get("_effective_execution_type") == (None if phase == "power" else "power")
    if hasattr(run.benchmark, "validate_query_result"):
        assert run.checked_rows == [list(ROWS)] * len(run_types)
    for row in run.rows:
        execution = query_execution_from_legacy_dict(row)
        assert execution.status == "SUCCESS", execution.error_message
        assert execution.rows_returned == len(ROWS)
        assert execution.execution_time_seconds == pytest.approx(MEASURED_SECONDS)
        assert runs_operations or execution.request_count == 1


@pytest.mark.parametrize(("benchmark_id", "phase"), sorted(REFUSED_PHASES))
def test_power_only_benchmark_refuses_other_phases(benchmark_id: str, phase: str) -> None:
    with pytest.raises(ValueError, match="request power"):
        _dispatch(benchmark_id, phase)
