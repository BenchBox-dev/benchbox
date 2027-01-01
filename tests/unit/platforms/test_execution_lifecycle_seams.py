from __future__ import annotations

import importlib
import re
from contextlib import AbstractContextManager, nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from benchbox.core.query_catalog_base import QuerySkippedError
from benchbox.core.results.platform_timing import deferred_platform_timing
from benchbox.core.results.query_execution import query_execution_from_legacy_dict
from benchbox.core.vector_search.ann import AnnProbe
from tests.unit.platforms._execution_lifecycle import (
    CONNECT_SECONDS,
    FETCH_SECONDS,
    MEASURED_SECONDS,
    QUERY,
    ROW_BYTES,
    ROWS,
    SUBMIT_SECONDS,
    VALIDATION_SECONDS,
    Lane,
    managed_job_keys,
    scripted_lane,
)

pytestmark = [pytest.mark.unit, pytest.mark.medium]

INSIDE_FUNCTION_ERROR = "DuckDB execution is not supported inside functions"
POLLING_MODULES = {
    "athena-spark": "benchbox.platforms.aws.athena_spark_adapter",
    "emr-serverless": "benchbox.platforms.aws.emr_serverless_adapter",
    "fabric-spark": "benchbox.platforms.azure.spark_execution_utils",
    "synapse-spark": "benchbox.platforms.azure.spark_execution_utils",
    "quanton": "benchbox.platforms.onehouse.onehouse_client",
}


@pytest.mark.parametrize(
    ("key", "helper_module"),
    [
        ("singlestore", "benchbox.platforms.singlestore"),
        ("starrocks", "benchbox.platforms.starrocks.workload"),
        ("doris", "benchbox.platforms.base.sql_execution"),
    ],
)
def test_mysql_wire_adapters_run_queries_through_the_helper_in_their_module(key: str, helper_module: str) -> None:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def execute_sql_query(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append((args, kwargs))
        return {"query_id": "1", "status": "SUCCESS", "rows_returned": 9}

    with (
        scripted_lane(key) as lane,
        patch.object(importlib.import_module(helper_module), "execute_sql_query", execute_sql_query),
    ):
        result = lane.execute(benchmark_type="tpch", scale_factor=1.0, validate_row_count=False, stream_id=3)

    assert result["rows_returned"] == 9
    assert lane.service.submitted == 0
    [(args, kwargs)] = calls
    assert args == (lane.connection, QUERY, "1")
    assert kwargs["timing_fields_for"] == lane.adapter.timing_fields_for
    assert kwargs["build_query_result_with_validation"] == lane.adapter._build_query_result_with_validation
    assert {name: kwargs[name] for name in ("benchmark_type", "scale_factor", "validate_row_count", "stream_id")} == {
        "benchmark_type": "tpch",
        "scale_factor": 1.0,
        "validate_row_count": False,
        "stream_id": 3,
    }


def _mooncake_attempts(lane: Lane, errors: list[str | None]) -> list[str]:
    events: list[str] = []
    pending = iter(errors)
    submit = lane.service.submit

    def record_submit(statement: Any) -> bool:
        events.append("submit")
        submit(statement)
        if (error := next(pending)) is not None:
            raise RuntimeError(error)
        return True

    def close(action: str) -> Any:
        def run() -> None:
            events.append(action)
            lane.service.clock.advance(CONNECT_SECONDS)

        return run

    lane.service.submit = record_submit
    lane.connection.autocommit = False
    lane.connection.commit = close("commit")
    lane.connection.rollback = close("rollback")
    return events


def test_mooncake_retry_closes_the_transaction_and_counts_both_attempts() -> None:
    with scripted_lane("pg-mooncake") as lane:
        events = _mooncake_attempts(lane, [INSIDE_FUNCTION_ERROR, None])
        result = lane.execute()

    first, retry = [index for index, event in enumerate(events) if event == "submit"]
    assert events[:first] == ["commit"]
    assert set(events[first + 1 : retry]) == {"rollback"}
    assert events[retry + 1 :] == ["commit"]
    assert result["status"] == "SUCCESS"
    assert result["rows_returned"] == len(ROWS)
    assert result["request_count"] == 4
    assert result["execution_time_seconds"] == pytest.approx(MEASURED_SECONDS)
    assert query_execution_from_legacy_dict(result).request_count == 4


def test_mooncake_counts_the_implicit_begin_without_a_retry() -> None:
    with scripted_lane("pg-mooncake") as lane:
        events = _mooncake_attempts(lane, [None])
        result = lane.execute()

    assert events == ["commit", "submit", "commit"]
    assert result["request_count"] == 2
    assert result["execution_time_seconds"] == pytest.approx(MEASURED_SECONDS)


@pytest.mark.parametrize("errors", [["relation is missing"], [INSIDE_FUNCTION_ERROR, INSIDE_FUNCTION_ERROR]])
def test_mooncake_retries_only_the_known_error_and_only_once(errors: list[str]) -> None:
    with scripted_lane("pg-mooncake") as lane:
        events = _mooncake_attempts(lane, errors)
        result = lane.execute()

    assert events.count("submit") == len(errors)
    assert events[0] == events[-1] == "commit"
    assert result["status"] == "FAILED"
    assert errors[-1] in result["error"]


NEIGHBORS = [(identifier, 1.0 - identifier / 100) for identifier in range(1, 11)]


def _vector_lane_result(probe: Any, *, query_id: str = "Q5", neighbors: list[Any] = NEIGHBORS) -> dict[str, Any]:
    with scripted_lane("postgresql") as lane:
        fetch = lane.service.fetch

        def fetch_neighbors() -> list[Any]:
            fetch()
            return list(neighbors)

        lane.service.fetch = fetch_neighbors
        lane.adapter._vector_probe = probe
        result = lane.adapter.execute_query(lane.connection, QUERY, query_id)
    return {**result, "submitted": lane.service.submitted}


def test_postgres_vector_q5_scores_the_returned_neighbors() -> None:
    recalls: list[float] = []
    probe = AnnProbe(QUERY, reference=[*range(1, 10), 99])

    class RecordingProbe:
        sql = QUERY

        def score(self, rows: Any) -> None:
            recalls.append(probe.score(rows))

    result = _vector_lane_result(RecordingProbe)

    assert recalls == [0.9]
    assert result["status"] == "SUCCESS"
    assert result["rows_returned"] == len(NEIGHBORS)
    assert result["execution_time_seconds"] == pytest.approx(MEASURED_SECONDS)


def test_postgres_vector_q5_fails_when_neighbors_cannot_be_scored() -> None:
    result = _vector_lane_result(AnnProbe(QUERY, reference=list(range(1, 11))), neighbors=NEIGHBORS[:9])

    assert result["status"] == "FAILED"
    assert "ten distinct integer IDs" in result["error"]
    assert result["execution_time_seconds"] == pytest.approx(MEASURED_SECONDS)


def test_postgres_vector_q5_refuses_unverified_sql() -> None:
    with pytest.raises(ValueError, match="differs from the verified HNSW plan"):
        _vector_lane_result(AnnProbe("SELECT 1", reference=[]))


@pytest.mark.parametrize(
    ("error", "status"), [(QuerySkippedError("too few vectors"), "SKIPPED"), (RuntimeError("no index"), "FAILED")]
)
def test_postgres_vector_q5_reports_failed_preparation_without_running(error: Exception, status: str) -> None:
    def prepare() -> Any:
        raise error

    result = _vector_lane_result(prepare)

    assert result["status"] == status
    assert result["error"] == str(error)
    assert result["submitted"] == 0


def test_postgres_vector_probe_ignores_other_queries() -> None:
    result = _vector_lane_result(AnnProbe("SELECT 1", reference=[]), query_id="Q1")

    assert result["status"] == "SUCCESS"


def test_postgres_vector_q5_requires_a_scored_result() -> None:
    unscored = {"query_id": "Q5", "status": "SUCCESS"}
    with (
        scripted_lane("postgresql") as lane,
        patch.object(lane.adapter, "execute_query_with_plan_capture", lambda *_, **__: unscored),
        pytest.raises(RuntimeError, match="no materialized neighbors"),
    ):
        lane.adapter._vector_probe = AnnProbe(QUERY, reference=[])
        lane.adapter.execute_query(lane.connection, QUERY, "Q5")


def test_bigquery_dry_run_returns_the_native_estimate() -> None:
    with scripted_lane("bigquery", dry_run=True) as lane, deferred_platform_timing():
        result = lane.execute()

    assert lane.service.submitted == 1
    assert lane.service.fetched == 0
    assert result["status"] == "SUCCESS"
    assert result["rows_returned"] == 0
    assert result["job_statistics"]["bytes_processed"] == 4096
    assert result["job_statistics"]["bytes_billed"] == 0
    assert result["execution_time_seconds"] == pytest.approx(SUBMIT_SECONDS)


def test_bigquery_resets_the_client_config_between_dry_and_real_runs() -> None:
    with scripted_lane("bigquery") as lane, deferred_platform_timing():
        lane.adapter.enable_dry_run(lane.connection)
        estimate = lane.execute()
        lane.adapter.disable_dry_run(lane.connection)
        reset = lane.connection._default_job_config.dry_run
        lane.connection._default_job_config.dry_run = True
        measured = lane.execute()

    assert estimate["job_statistics"]["bytes_billed"] == 0
    assert reset is False
    assert measured["rows_returned"] == len(ROWS)
    assert measured["job_statistics"]["bytes_billed"] == 8192
    assert lane.connection._default_job_config.dry_run is False


def _spark_frames(lane: Lane, *, builder_error: Exception | None = None) -> Any:
    clock = lane.service.clock
    lane.adapter._spark = SimpleNamespace(
        catalog=SimpleNamespace(
            setCurrentCatalog=lambda _: clock.advance(CONNECT_SECONDS), setCurrentDatabase=lambda _: None
        ),
    )

    def build(spark: Any, tables: dict[str, Any]) -> Any:
        assert spark is lane.adapter._spark
        assert tables == {}
        clock.advance(CONNECT_SECONDS)
        if builder_error is not None:
            raise builder_error
        return SimpleNamespace(collect=lane.service.fetch)

    return build


def test_databricks_dataframe_adapter_runs_callables_on_spark() -> None:
    with scripted_lane("databricks-df") as lane:
        result = lane.adapter.execute_query(lane.connection, _spark_frames(lane), "1")

    assert lane.service.submitted == 0
    assert result["status"] == "SUCCESS"
    assert result["execution_mode"] == "dataframe"
    assert result["rows_returned"] == len(ROWS)
    assert result["first_row"] == ROWS[0]
    assert result["request_count"] == 1
    assert result["result_bytes"] == ROW_BYTES
    assert "platform_timing" not in result
    assert result["execution_time_seconds"] == pytest.approx(FETCH_SECONDS)


def test_databricks_dataframe_adapter_runs_strings_as_sql() -> None:
    with scripted_lane("databricks-df") as lane:
        _spark_frames(lane, builder_error=AssertionError("SQL must not build a frame"))
        result = lane.execute()

    assert lane.service.submitted == 1
    assert result["status"] == "SUCCESS"
    assert result.get("execution_mode") != "dataframe"
    assert result["execution_time_seconds"] == pytest.approx(MEASURED_SECONDS)


@pytest.mark.parametrize("stage", ["build", "fetch"])
def test_databricks_dataframe_failure_is_reported(stage: str) -> None:
    with scripted_lane("databricks-df", stage) as lane:
        builder_error = RuntimeError("service refused") if stage == "build" else None
        build = _spark_frames(lane, builder_error=builder_error)
        result = lane.adapter.execute_query(lane.connection, build, "1")

    assert result["status"] == "FAILED"
    assert result["error"] == "service refused"
    assert result["rows_returned"] == 0
    assert result["execution_mode"] == "dataframe"


MANAGED_KEYS = managed_job_keys()
UNBOUNDED_POLLING = {"glue": "polls until the run ends; only the run timeout stops it"}
UNVERIFIED_RESULTS = {"quanton": "reads staged results without checking the completion receipt"}


@pytest.mark.parametrize(
    ("key", "stage"),
    [*((key, "poll") for key in MANAGED_KEYS), ("dataproc", "failed_state"), ("dataproc-serverless", "failed_state")],
)
def test_failed_cloud_job_is_not_retrieved_or_cancelled(key: str, stage: str) -> None:
    with scripted_lane(key, stage) as lane:
        result = lane.execute()
        lane.adapter.cancel_remote_work()

    execution = query_execution_from_legacy_dict(result)
    assert execution.status == "FAILED"
    assert execution.rows_returned == 0
    assert re.search("FAILED|ERROR|error state", execution.error_message)
    assert execution.execution_time_seconds == pytest.approx(SUBMIT_SECONDS)
    assert lane.service.submitted == 1
    assert lane.service.fetched == 0
    assert lane.service.cancelled == []


def _manual_polling(key: str, lane: Lane) -> AbstractContextManager[Any]:
    if key not in POLLING_MODULES:
        return nullcontext()
    return patch(f"{POLLING_MODULES[key]}.time", SimpleNamespace(sleep=lane.service.clock.advance))


@pytest.mark.parametrize("key", [key for key in MANAGED_KEYS if key not in UNBOUNDED_POLLING])
def test_cloud_job_that_outlives_polling_stays_cancellable(key: str) -> None:
    with scripted_lane(key, "hang") as lane, _manual_polling(key, lane):
        result = lane.execute()
        outstanding = list(lane.service.cancelled)
        lane.adapter.cancel_remote_work()

    assert result["status"] == "FAILED"
    assert "timed out" in result["error"].lower() or "timeout" in result["error"].lower()
    assert result["execution_time_seconds"] >= lane.adapter.timeout_minutes * 60
    assert lane.service.fetched == 0
    assert outstanding == []
    assert len(lane.service.cancelled) == 1


@pytest.mark.parametrize("key", [key for key in MANAGED_KEYS if key not in UNVERIFIED_RESULTS])
def test_incomplete_cloud_result_fails_the_query(key: str) -> None:
    with scripted_lane(key, "truncate") as lane:
        result = lane.execute()

    assert result["status"] == "FAILED"
    assert result["rows_returned"] == 0
    assert re.search("incomplete|cut off", result["error"], re.IGNORECASE)


def test_quanton_fails_when_neither_result_source_answers() -> None:
    with scripted_lane("quanton", "fetch") as lane:
        lane.adapter._s3_client.list_objects_v2.side_effect = RuntimeError("bucket refused")
        result = lane.execute()

    assert result["status"] == "FAILED"
    assert result["rows_returned"] == 0
    assert result["error"] == "bucket refused"
