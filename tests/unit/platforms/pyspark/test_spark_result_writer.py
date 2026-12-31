from __future__ import annotations

from pathlib import Path

import pytest

from benchbox.platforms.base.cloud_spark.result_writer import (
    RESULT_RECEIPT,
    read_result_receipt,
    read_result_rows,
    write_spark_results,
)
from tests.unit.platforms.pyspark.conftest import PYSPARK_SQL_SKIP_REASON, PYSPARK_SQL_TESTS_SKIPPED

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.usefixtures("spark_runtime_environment"),
    pytest.mark.xdist_group("pyspark"),
    pytest.mark.skipif(PYSPARK_SQL_TESTS_SKIPPED, reason=PYSPARK_SQL_SKIP_REASON),
]


def test_result_writer_records_ddl_and_query_results_on_local_spark(tmp_path: Path, pyspark_test_environment):
    from pyspark.sql import SparkSession

    spark = (
        SparkSession.builder.master("local[1]")
        .appName("benchbox-result-writer")
        .config("spark.sql.warehouse.dir", str(tmp_path / "warehouse"))
        .config("spark.ui.enabled", "false")
        .getOrCreate()
    )

    def run(statement: str, results: Path) -> list[dict]:
        write_spark_results(spark, spark.sql(statement), results.as_uri())
        columns, parts = read_result_receipt((results / RESULT_RECEIPT).read_bytes(), str(results))
        return [row for part in parts for row in read_result_rows((results / part).read_bytes(), columns, str(results))]

    try:
        assert run("CREATE TABLE result_writer_nation (k INT) USING PARQUET", tmp_path / "create") == []
        spark.sql("INSERT INTO result_writer_nation VALUES (7)")
        assert run("SELECT k FROM result_writer_nation", tmp_path / "select") == [{"k": 7}]
        assert run("DROP TABLE result_writer_nation", tmp_path / "drop") == []
    finally:
        spark.sql("DROP TABLE IF EXISTS result_writer_nation")
        spark.stop()
