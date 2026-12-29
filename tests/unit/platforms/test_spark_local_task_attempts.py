from __future__ import annotations

import json
import subprocess
import sys
from unittest.mock import MagicMock

import jsonschema
import pytest

from benchbox.core.dataframe.tuning import DataFrameTuningConfiguration, ParallelismConfiguration
from benchbox.core.publishing.admission import publish_admission
from benchbox.core.results.bundle_json_schema import build_result_bundle_schema
from benchbox.core.results.comparison_identity import comparison_identity
from benchbox.core.results.loader import load_result_file
from benchbox.core.results.schema import build_result_payload
from benchbox.platforms.spark import SparkAdapter
from benchbox.utils.spark_local import failed_task_attempts, local_master
from tests.fixtures.result_dict_fixtures import make_benchmark_results
from tests.utilities.optional_engines import pyspark_skip_reason, pyspark_usable

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.skipif(sys.platform == "win32", reason="Local Spark on Windows requires Hadoop winutils.exe"),
    pytest.mark.skipif(not pyspark_usable(), reason=pyspark_skip_reason() or "PySpark is usable"),
]

FAILS_ONCE = """
from pyspark import TaskContext
from pyspark.sql import SparkSession
from benchbox.platforms.pyspark.sql_adapter import PySparkSQLAdapter
from benchbox.utils.spark_local import local_master

spark = SparkSession.builder.master(local_master(2)).getOrCreate()
adapter = PySparkSQLAdapter()


def fail_first_attempt(values):
    if TaskContext.get().partitionId() == 0 and TaskContext.get().attemptNumber() == 0:
        raise RuntimeError("fails once")
    return values


adapter.begin_task_attempt_count(spark)
print("COUNT", adapter.failed_task_attempts(spark))
print("TOTAL", spark.sparkContext.parallelize(range(10), 2).mapPartitions(fail_first_attempt).sum())
print("COUNT", adapter.failed_task_attempts(spark))
adapter.begin_task_attempt_count(spark)
print("COUNT", adapter.failed_task_attempts(spark))
print("COUNT", adapter.failed_task_attempts(object()))
spark.stop()
"""


def test_a_task_that_fails_once_is_run_again_counted_and_logged(spark_runtime_environment):
    completed = subprocess.run([sys.executable, "-c", FAILS_ONCE], capture_output=True, text=True, timeout=240)

    printed = [line for line in completed.stdout.splitlines() if line.startswith(("COUNT", "TOTAL"))]
    assert printed == ["COUNT 0", "TOTAL 45", "COUNT 1", "COUNT 0", "COUNT not_captured"], completed.stderr[-4000:]
    assert completed.stderr.count("Failed Spark task attempts during this run: 1") == 1


@pytest.mark.parametrize(("size", "baseline"), [(0, 0), (1, 2)])
def test_missing_or_regressing_executor_totals_are_not_clean_runs(size, baseline):
    session = MagicMock()
    executors = session.sparkContext._jsc.sc().statusStore().executorList.return_value
    executors.size.return_value = size
    executors.apply.return_value.failedTasks.return_value = 1
    assert failed_task_attempts(session, baseline) == "not_captured"


def test_remote_runs_do_not_claim_local_task_counts(caplog):
    from benchbox.platforms.dataframe.lakesail_df import LakeSailDataFrameAdapter
    from benchbox.platforms.velox import VeloxAdapter

    for adapter in (SparkAdapter(master="spark://cluster:7077"), VeloxAdapter(_deployment_selector="remote")):
        connection = object()
        adapter.begin_task_attempt_count(connection)
        assert adapter.failed_task_attempts(connection) is None

    with LakeSailDataFrameAdapter() as sail:
        sail._spark = MagicMock()
        sail.begin_task_attempt_count()
        assert sail.failed_task_attempts() is None
    assert "not captured" not in caplog.text


def exported(attempts: int | str | None) -> dict:
    result = make_benchmark_results(
        platform="PySpark SQL", benchmark_id="tpch", scale_factor=1.0, validation_status="PASSED"
    )
    result.failed_task_attempts = attempts
    return json.loads(json.dumps(build_result_payload(result), default=str))


def test_the_count_is_exported_and_reloaded_and_changes_nothing_else(tmp_path):
    retried, clean = exported(1), exported(0)

    assert retried["execution"].pop("failed_task_attempts") == 1
    assert clean["execution"]["failed_task_attempts"] == 0
    assert retried["summary"]["validation"] == clean["summary"]["validation"] == "passed"

    retried["execution"]["failed_task_attempts"] = 1
    assert exported_result(tmp_path, clean).failed_task_attempts == 0
    assert not list(jsonschema.Draft202012Validator(build_result_bundle_schema()).iter_errors(retried))
    path = tmp_path / "result.json"
    path.write_text(json.dumps(retried))
    loaded, _ = load_result_file(path)
    assert loaded.failed_task_attempts == 1
    assert loaded.validation_status.upper() == "PASSED"

    assert comparison_identity(retried, "pyspark") == comparison_identity(clean, "pyspark")
    assert publish_admission(loaded, "local") == publish_admission(exported_result(tmp_path, clean), "local")


def exported_result(tmp_path, payload: dict):
    path = tmp_path / "clean.json"
    path.write_text(json.dumps(payload))
    return load_result_file(path)[0]


def test_local_masters_allow_four_attempts_and_a_configured_master_is_unchanged():
    assert local_master() == "local[*,4]"
    assert local_master(3) == "local[3,4]"
    assert SparkAdapter().master == "local[*,4]"
    assert SparkAdapter(master="local[2]").master == "local[2]"


@pytest.mark.parametrize(("configured", "expected"), [({}, "local[3,4]"), ({"master": "local[2]"}, "local[2]")])
def test_a_tuned_thread_count_never_replaces_a_configured_master(configured, expected):
    from benchbox.platforms.dataframe.pyspark_df import PySparkDataFrameAdapter

    tuning = DataFrameTuningConfiguration(parallelism=ParallelismConfiguration(thread_count=3))
    adapter = PySparkDataFrameAdapter(tuning_config=tuning, **configured)
    try:
        assert adapter.get_tuning_summary()["master"] == expected
    finally:
        adapter.close()


def test_an_unreadable_count_is_stored_as_not_captured_and_stays_so_on_reload(tmp_path):
    payload = exported("not_captured")

    assert payload["execution"]["failed_task_attempts"] == "not_captured"
    assert not list(jsonschema.Draft202012Validator(build_result_bundle_schema()).iter_errors(payload))
    path = tmp_path / "result.json"
    path.write_text(json.dumps(payload))
    loaded = load_result_file(path)[0]
    assert loaded.failed_task_attempts == "not_captured"
    assert build_result_payload(loaded)["execution"]["failed_task_attempts"] == "not_captured"


def test_a_result_that_recorded_no_count_reloads_and_exports_without_one(tmp_path):
    payload = exported(None)

    assert "failed_task_attempts" not in payload["execution"]
    assert not list(jsonschema.Draft202012Validator(build_result_bundle_schema()).iter_errors(payload))
    loaded = exported_result(tmp_path, payload)
    assert loaded.failed_task_attempts is None
    assert "failed_task_attempts" not in build_result_payload(loaded)["execution"]
