from __future__ import annotations

import subprocess
import sys

import pytest

from benchbox.core.dataframe.tuning import DataFrameTuningConfiguration, ParallelismConfiguration
from benchbox.platforms.spark import SparkAdapter
from benchbox.utils.spark_local import local_master
from tests.utilities.optional_engines import pyspark_skip_reason, pyspark_usable

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.skipif(sys.platform == "win32", reason="Local Spark on Windows requires Hadoop winutils.exe"),
    pytest.mark.skipif(not pyspark_usable(), reason=pyspark_skip_reason() or "PySpark is usable"),
]

FAILS_ONCE = """
import logging
from pyspark import TaskContext
from pyspark.sql import SparkSession
from benchbox.utils.spark_local import local_master, warn_retried_tasks

logging.basicConfig(format="LOG %(message)s")
spark = SparkSession.builder.master(local_master(2)).getOrCreate()


def fail_first_attempt(values):
    if TaskContext.get().partitionId() == 0 and TaskContext.get().attemptNumber() == 0:
        raise RuntimeError("fails once")
    return values


warn_retried_tasks(spark)
print("TOTAL", spark.sparkContext.parallelize(range(10), 2).mapPartitions(fail_first_attempt).sum())
warn_retried_tasks(spark)
spark.stop()
"""


def test_a_task_that_fails_once_is_run_again_and_reported(spark_runtime_environment):
    completed = subprocess.run([sys.executable, "-c", FAILS_ONCE], capture_output=True, text=True, timeout=240)

    assert "TOTAL 45" in completed.stdout, completed.stderr[-4000:]
    warnings = [line for line in completed.stderr.splitlines() if line.startswith("LOG ")]
    assert len(warnings) == 1 and warnings[0].startswith("LOG 1 Spark task attempt(s) failed"), warnings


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
