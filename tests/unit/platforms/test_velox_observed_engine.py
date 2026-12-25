from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from benchbox.core.execution_engine import (
    MIXED,
    NOT_CAPTURED,
    ExecutionEngineReceipt,
    ObservationNotRecognizedError,
    QueryObservationTarget,
)
from benchbox.core.results.models import ValidationPhase
from benchbox.core.results.schema import build_result_payload
from benchbox.core.tpch.benchmark import TPCHBenchmark
from benchbox.platforms.base.runtime_metadata import attach_execution_engine_receipt

pytestmark = [pytest.mark.unit, pytest.mark.fast]

PLANS = json.loads(
    (Path(__file__).resolve().parents[2] / "fixtures" / "observed_engine" / "gluten_explain_plans.json").read_text(
        encoding="utf-8"
    )
)["plans"]


@pytest.fixture
def velox_adapter():
    with patch.dict(
        "sys.modules",
        {
            "pyspark": MagicMock(__version__="3.5.0"),
            "pyspark.sql": MagicMock(SparkSession=MagicMock()),
            "pyspark.sql.types": MagicMock(),
        },
    ):
        import benchbox.platforms.velox as velox_module

        with patch.object(velox_module, "SparkSession", MagicMock()):
            yield velox_module.VeloxAdapter(gluten_jar_path="/opt/gluten.jar")


def _spark_returning(plan_by_query: dict[str, str]) -> MagicMock:
    spark = MagicMock()
    spark.version = "3.5.0"

    def sql(statement: str):
        frame = MagicMock()
        query = statement.removeprefix("EXPLAIN EXTENDED ")
        frame.collect.return_value = [(plan_by_query.get(query, "== Physical Plan ==\nScan"),)]
        return frame

    spark.sql.side_effect = sql
    return spark


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("offloaded", "velox"),
        ("vanilla", "standard"),
        ("fallback", MIXED),
        ("vanilla_transition_under_native", MIXED),
        ("adaptive_with_offload", "velox"),
        ("adaptive_not_yet_planned", None),
        ("no_physical_section", None),
        ("empty_physical_section", None),
    ],
)
def test_plan_classification(name, expected):
    from benchbox.platforms.velox import classify_physical_plan

    assert classify_physical_plan(PLANS[name]) == expected


def test_each_timed_query_is_explained_not_the_synthetic_probe(velox_adapter):
    spark = _spark_returning({"select 1": PLANS["offloaded"], "select 2": PLANS["fallback"]})
    assert velox_adapter.observe_execution_engine(QueryObservationTarget(spark, "select 1", "q1")) == "velox"
    assert velox_adapter.observe_execution_engine(QueryObservationTarget(spark, "select 2", "q2")) == MIXED
    explained = [call.args[0] for call in spark.sql.call_args_list]
    assert explained == ["EXPLAIN EXTENDED select 1", "EXPLAIN EXTENDED select 2"]


def test_unrecognized_plan_is_reported_not_guessed(velox_adapter):
    spark = _spark_returning({"select 1": PLANS["no_physical_section"]})
    with pytest.raises(ObservationNotRecognizedError):
        velox_adapter.observe_execution_engine(QueryObservationTarget(spark, "select 1", "q1"))


def _platform_receipt(adapter, connection):
    return adapter.get_platform_info(connection)["execution_engine"]


def test_run_record_follows_the_timed_queries(velox_adapter):
    spark = _spark_returning({"select 1": PLANS["vanilla"], "select 2": PLANS["vanilla"]})
    velox_adapter.record_query_engine_observation(spark, "select 1", "q1")
    velox_adapter.record_query_engine_observation(spark, "select 2", "q2")

    receipt = _platform_receipt(velox_adapter, spark)

    assert (receipt["observed"], receipt["observed_source"]) == ("standard", "explain")


def test_run_record_is_velox_when_every_timed_query_is_offloaded(velox_adapter):
    spark = _spark_returning({"select 1": PLANS["offloaded"]})
    velox_adapter.record_query_engine_observation(spark, "select 1", "q1")
    receipt = _platform_receipt(velox_adapter, spark)
    assert (receipt["observed"], receipt["observed_source"], receipt["observed_reason"]) == ("velox", "explain", None)


def test_run_record_is_mixed_when_queries_differ(velox_adapter):
    spark = _spark_returning({"select 1": PLANS["offloaded"], "select 2": PLANS["vanilla"]})
    velox_adapter.record_query_engine_observation(spark, "select 1", "q1")
    velox_adapter.record_query_engine_observation(spark, "select 2", "q2")
    assert _platform_receipt(velox_adapter, spark)["observed"] == MIXED


def test_run_record_is_not_captured_when_a_timed_query_cannot_be_explained(velox_adapter):
    spark = MagicMock()
    spark.sql.side_effect = RuntimeError("explain refused")
    velox_adapter.record_query_engine_observation(spark, "select 1", "q1")
    receipt = _platform_receipt(velox_adapter, spark)
    assert (receipt["observed"], receipt["observed_source"]) == (NOT_CAPTURED, "none")
    assert receipt["observed_reason"] == "the library reported no engine for 1 of 1 queries"


def test_run_record_is_not_captured_without_any_timed_query(velox_adapter):
    spark = _spark_returning({})
    spark.sql.side_effect = lambda s: MagicMock(collect=MagicMock(return_value=[("VeloxColumnarToRow",)]))
    receipt = _platform_receipt(velox_adapter, spark)
    assert (receipt["observed"], receipt["observed_reason"]) == (NOT_CAPTURED, "no query completed")


def test_observation_plans_with_adaptive_execution_off_and_restores_it(velox_adapter):
    spark = _spark_returning({"select 1": PLANS["offloaded"]})
    spark.conf.get.return_value = "true"
    velox_adapter.observe_execution_engine(QueryObservationTarget(spark, "select 1", "q1"))
    assert [call.args for call in spark.conf.set.call_args_list] == [
        ("spark.sql.adaptive.enabled", "false"),
        ("spark.sql.adaptive.enabled", "true"),
    ]


def test_sessions_run_with_ansi_off(velox_adapter):
    assert velox_adapter._get_spark_conf()["spark.sql.ansi.enabled"] == "false"


def test_data_loads_with_ansi_on_and_queries_keep_it_off(velox_adapter):
    settings = {"spark.sql.ansi.enabled": "false"}
    spark = MagicMock()
    spark.conf.get.side_effect = settings.__getitem__
    spark.conf.set.side_effect = settings.__setitem__
    seen = []
    with patch(
        "benchbox.platforms.base.spark_execution_mixin.SparkDataLoadMixin._load_data_spark",
        side_effect=lambda *args: seen.append(settings["spark.sql.ansi.enabled"]) or ({}, 0.0, None),
    ):
        velox_adapter.load_data(MagicMock(), spark, Path("data"))
    assert (seen, settings["spark.sql.ansi.enabled"]) == (["true"], "false")


def test_full_fallback_is_exported_as_standard_and_fails_validation(velox_adapter):
    spark = _spark_returning({"select 1": PLANS["vanilla"], "select 2": PLANS["vanilla"]})
    velox_adapter.record_query_engine_observation(spark, "select 1", "q1")
    velox_adapter.record_query_engine_observation(spark, "select 2", "q2")
    result = TPCHBenchmark(scale_factor=0.01).create_enhanced_benchmark_result(
        platform="Velox", query_results=[], platform_info=velox_adapter.get_platform_info(spark)
    )
    exported = build_result_payload(attach_execution_engine_receipt(result, velox_adapter))
    assert exported["platform"]["execution_engine"]["observed"] == "standard"
    assert velox_adapter._determine_overall_validation_status(_passing_validation()) == "FAILED"


def test_full_fallback_fails_validation_even_when_one_plan_is_unreadable(velox_adapter):
    spark = _spark_returning({"select 1": PLANS["vanilla"], "select 2": PLANS["no_physical_section"]})
    velox_adapter.record_query_engine_observation(spark, "select 1", "q1")
    velox_adapter.record_query_engine_observation(spark, "select 2", "q2")
    velox_adapter.get_platform_info(spark)
    assert velox_adapter._determine_overall_validation_status(_passing_validation()) == "FAILED"


def test_partial_fallback_keeps_the_validation_verdict(velox_adapter):
    spark = _spark_returning({"select 1": PLANS["offloaded"], "select 2": PLANS["vanilla"]})
    velox_adapter.record_query_engine_observation(spark, "select 1", "q1")
    velox_adapter.record_query_engine_observation(spark, "select 2", "q2")
    velox_adapter.get_platform_info(spark)
    assert velox_adapter._determine_overall_validation_status(_passing_validation()) == "PASSED"


def _passing_validation() -> ValidationPhase:
    return ValidationPhase(
        duration_ms=0, row_count_validation="PASSED", schema_validation="PASSED", data_integrity_checks="PASSED"
    )


def test_the_receipt_round_trips(velox_adapter):
    receipt = _platform_receipt(velox_adapter, None)
    assert asdict(ExecutionEngineReceipt(**receipt)) == receipt


def test_timed_query_execution_records_its_own_plan(velox_adapter):
    spark = _spark_returning({"select 1": PLANS["offloaded"]})
    spark.catalog = MagicMock()
    result_df = MagicMock()
    result_df.collect.return_value = [(1,)]
    result_df.schema = MagicMock()
    execute = spark.sql.side_effect
    spark.sql.side_effect = lambda statement: execute(statement) if statement.startswith("EXPLAIN") else result_df
    velox_adapter.disable_cache = False

    result = velox_adapter.execute_query(spark, "select 1", "q1")

    assert result["status"] == "SUCCESS"
    assert _platform_receipt(velox_adapter, spark)["observed"] == "velox"


def test_a_timed_phase_issues_no_explain_between_timed_queries(velox_adapter):
    spark = _spark_returning({"select 1": PLANS["offloaded"], "select 2": PLANS["offloaded"]})
    result_df = MagicMock()
    result_df.collect.return_value = [(1,)]
    result_df.schema = MagicMock()
    execute = spark.sql.side_effect
    spark.sql.side_effect = lambda statement: execute(statement) if statement.startswith("EXPLAIN") else result_df
    spark.catalog = MagicMock()
    velox_adapter.disable_cache = False

    velox_adapter.execute_query(spark, "select 1", "q1")
    velox_adapter.execute_query(spark, "select 2", "q2")

    assert not [call for call in spark.sql.call_args_list if call.args[0].startswith("EXPLAIN")]
    receipt = _platform_receipt(velox_adapter, spark)
    assert receipt["observed"] == "velox"
    explained = [call.args[0] for call in spark.sql.call_args_list if call.args[0].startswith("EXPLAIN EXTENDED")]
    assert explained == ["EXPLAIN EXTENDED select 1", "EXPLAIN EXTENDED select 2"]


def test_observation_state_does_not_leak_between_runs(velox_adapter):
    spark = _spark_returning({"select 1": PLANS["offloaded"], "select 2": PLANS["vanilla"]})
    velox_adapter.record_query_engine_observation(spark, "select 1", "q1")
    _platform_receipt(velox_adapter, spark)

    velox_adapter._reset_run_scoped_state()
    velox_adapter.open_engine_observation_window()
    velox_adapter.record_query_engine_observation(spark, "select 2", "q2")
    velox_adapter.close_engine_observation_window()

    assert _platform_receipt(velox_adapter, spark)["observed"] == "standard"


def test_a_contained_run_never_touches_the_recorded_session(velox_adapter):
    spark = _spark_returning({"select 1": PLANS["offloaded"]})
    velox_adapter.reset_query_engine_observation()
    velox_adapter.open_engine_observation_window()
    velox_adapter.record_query_engine_observation(spark, "select 1", "q1")
    velox_adapter.close_engine_observation_window()

    receipt = _platform_receipt(velox_adapter, None)

    assert not spark.sql.call_args_list
    assert receipt["observed"] == NOT_CAPTURED
    assert "contained" in receipt["observed_reason"]


def test_two_platform_info_calls_after_a_run_observe_once(velox_adapter):
    spark = _spark_returning({"select 1": PLANS["offloaded"]})
    velox_adapter.reset_query_engine_observation()
    velox_adapter.open_engine_observation_window()
    velox_adapter.record_query_engine_observation(spark, "select 1", "q1")
    velox_adapter.close_engine_observation_window()

    first = _platform_receipt(velox_adapter, spark)
    second = _platform_receipt(velox_adapter, spark)

    explained = [call.args[0] for call in spark.sql.call_args_list if call.args[0].startswith("EXPLAIN EXTENDED")]
    assert explained == ["EXPLAIN EXTENDED select 1"]
    assert first == second
