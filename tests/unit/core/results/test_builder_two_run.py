from __future__ import annotations

import pytest

from benchbox.core.results import corpus_score
from benchbox.core.results.builder import BenchmarkInfoInput, ResultBuilder
from benchbox.core.results.loader import reconstruct_benchmark_results
from benchbox.core.results.metrics import TPCMetricsCalculator
from benchbox.core.results.models import ThroughputStream, ThroughputTestPhase
from benchbox.core.results.platform_info import PlatformInfoInput
from benchbox.core.results.query_normalizer import QueryResultInput
from benchbox.core.results.schema import SchemaV2Validator, build_result_payload
from benchbox.core.results.schema_policy import CURRENT_SCHEMA_VERSION

pytestmark = [pytest.mark.unit, pytest.mark.fast]

STREAMS = 2


def _builder(platform_config: dict | None = None) -> ResultBuilder:
    return ResultBuilder(
        benchmark=BenchmarkInfoInput(
            name="TPC-H", scale_factor=1.0, test_type="combined", benchmark_id="tpch", compliance_class="official"
        ),
        platform=PlatformInfoInput(name="Polars", execution_mode="dataframe", config=platform_config or {}),
    )


def _row(query: int, *, test_type: str, seconds: float, stream_id: int = 0, run: int | None = None):
    return QueryResultInput(
        query_id=f"Q{query}",
        execution_time_seconds=seconds,
        rows_returned=1,
        status="SUCCESS",
        iteration=1,
        run_type="measurement",
        test_type=test_type,
        stream_id=stream_id,
        run=run,
    )


def _functions(set_id: int) -> list[dict]:
    return [
        {"function": "RF1", "update_set": set_id, "duration_ms": 40, "status": "SUCCESS"},
        {"function": "RF2", "update_set": set_id, "duration_ms": 60, "status": "SUCCESS"},
    ]


def _throughput(first_set: int, first_stream_id: int, throughput_at_size: float) -> ThroughputTestPhase:
    return ThroughputTestPhase(
        start_time="2026-11-17T10:00:00",
        end_time="2026-11-17T10:00:10",
        duration_ms=10_000,
        num_streams=STREAMS,
        streams=[
            ThroughputStream(
                stream_id=first_stream_id + offset,
                start_time="a",
                end_time="b",
                duration_ms=10_000,
                query_executions=[],
            )
            for offset in range(STREAMS)
        ],
        total_queries_executed=22 * STREAMS,
        throughput_at_size=throughput_at_size,
        success=True,
        refresh_stream={
            "first_set": first_set,
            "pair_count": STREAMS,
            "pairs": [
                {"update_set": first_set + offset, "functions": _functions(first_set + offset), "status": "SUCCESS"}
                for offset in range(STREAMS)
            ],
            "start_time": "2026-11-17T10:00:00",
            "end_time": "2026-11-17T10:00:10",
            "status": "COMPLETED",
            "error": None,
        },
    )


def _two_run_builder(
    second_power_seconds: float, second_throughput: float, platform_config: dict | None = None
) -> ResultBuilder:
    builder = _builder(platform_config)
    for run, seconds in ((1, 0.5), (2, second_power_seconds)):
        marker = 2 if run == 2 else None
        first_stream = 1 if run == 1 else STREAMS + 1
        for query in range(1, 23):
            builder.add_query_result(_row(query, test_type="power", seconds=seconds, run=marker))
            for offset in range(STREAMS):
                builder.add_query_result(
                    _row(query, test_type="throughput", seconds=seconds, stream_id=first_stream + offset, run=marker)
                )
    builder.set_power_refresh(1, _functions(1))
    builder.set_throughput_phase(_throughput(2, 1, 123.0))
    builder.set_power_refresh(4, _functions(4), run=2)
    builder.set_throughput_phase(_throughput(5, STREAMS + 1, second_throughput), run=2)
    return builder


def test_the_lower_qphh_run_supplies_the_reported_metrics() -> None:
    result = _two_run_builder(second_power_seconds=1.0, second_throughput=100.0).build()

    second_power = TPCMetricsCalculator.calculate_power_at_size([0.04, *([1.0] * 22), 0.06], 1.0)
    assert result.power_at_size == pytest.approx(second_power)
    assert result.throughput_at_size == 100.0
    assert result.qph_at_size == TPCMetricsCalculator.calculate_qphh_at_size(second_power, 100.0)
    assert result.execution_phases.power_test_2 is not None
    assert result.execution_phases.throughput_test_2 is not None
    assert result.refresh_included is True


def test_a_faster_second_run_leaves_the_first_run_reported() -> None:
    result = _two_run_builder(second_power_seconds=0.25, second_throughput=500.0).build()

    first_power = TPCMetricsCalculator.calculate_power_at_size([0.04, *([0.5] * 22), 0.06], 1.0)
    assert result.power_at_size == pytest.approx(first_power)
    assert result.throughput_at_size == 123.0


def test_the_recorded_reported_run_is_the_run_whose_metrics_the_summary_shows() -> None:
    result = _two_run_builder(
        second_power_seconds=1.0, second_throughput=100.0, platform_config={"gateway": {"routed": True}}
    ).build()
    payload = build_result_payload(result)

    first_power = TPCMetricsCalculator.calculate_power_at_size([0.04, *([0.5] * 22), 0.06], 1.0)
    assert not result.qph_at_size
    assert result.power_at_size == pytest.approx(first_power)
    assert payload["summary"]["tpc_metrics"]["reported_run"] == 1


def test_run_two_rows_do_not_enter_the_first_run_power_phase() -> None:
    result = _two_run_builder(second_power_seconds=1.0, second_throughput=100.0).build()

    assert len(result.execution_phases.power_test.query_executions) == 22
    assert len(result.execution_phases.power_test_2.query_executions) == 22


def test_a_non_continuing_second_run_withholds_qphh() -> None:
    builder = _two_run_builder(second_power_seconds=1.0, second_throughput=100.0)
    builder.set_power_refresh(2, _functions(2), run=2)
    builder.set_throughput_phase(_throughput(3, STREAMS + 1, 100.0), run=2)

    result = builder.build()

    assert not result.qph_at_size
    assert any("Run 2 refresh sets must continue" in reason for reason in result.qphh_unavailable or [])


def test_the_payload_records_both_runs_and_the_reported_run_and_round_trips() -> None:
    result = _two_run_builder(second_power_seconds=1.0, second_throughput=100.0).build()
    payload = build_result_payload(result)

    SchemaV2Validator().validate(payload)
    assert payload["version"] == CURRENT_SCHEMA_VERSION
    assert "power_test_2" in payload["phases"]
    assert "throughput_test_2" in payload["phases"]
    assert payload["summary"]["tpc_metrics"]["reported_run"] == 2
    second_rows = [query for query in payload["queries"] if query.get("run") == 2]
    assert len(second_rows) == 22 * (1 + STREAMS)
    assert all("run" not in query for query in payload["queries"] if query.get("run") != 2)
    assert {query["stream"] for query in second_rows if query["test_type"] == "throughput"} == {3, 4}
    assert corpus_score.reported_run(payload) == 2

    loaded = reconstruct_benchmark_results(payload)
    assert loaded.execution_phases.power_test_2 is not None
    assert loaded.execution_phases.throughput_test_2 is not None
    assert sum(1 for row in loaded.query_results if row.get("run") == 2) == len(second_rows)
    assert build_result_payload(loaded)["phases"]["power_test_2"] == payload["phases"]["power_test_2"]


def test_a_one_run_result_carries_no_second_run_keys() -> None:
    builder = _builder()
    for query in range(1, 23):
        builder.add_query_result(_row(query, test_type="power", seconds=0.5))
        for stream in range(1, STREAMS + 1):
            builder.add_query_result(_row(query, test_type="throughput", seconds=0.5, stream_id=stream))
    builder.set_power_refresh(1, _functions(1))
    builder.set_throughput_phase(_throughput(2, 1, 123.0))

    payload = build_result_payload(builder.build())

    assert "power_test_2" not in payload["phases"]
    assert "reported_run" not in payload["summary"]["tpc_metrics"]
    assert all("run" not in query for query in payload["queries"])


def test_the_two_run_keys_are_refused_in_an_older_schema_version() -> None:
    payload = build_result_payload(_two_run_builder(second_power_seconds=1.0, second_throughput=100.0).build())
    payload["version"] = payload["result_schema_version"] = "2.8"

    with pytest.raises(Exception, match="requires schema version 2.9"):
        SchemaV2Validator().validate(payload)
