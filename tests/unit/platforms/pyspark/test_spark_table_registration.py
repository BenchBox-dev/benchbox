from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.core.exceptions import ConfigurationError
from benchbox.platforms.base.cloud_spark.external_tables import SparkTableRegistrationMixin
from benchbox.platforms.base.cloud_spark.staging import CloudProvider, LocalStaging, StagingConfig
from tests.unit.platforms.pyspark.conftest import PYSPARK_SQL_SKIP_REASON, PYSPARK_SQL_TESTS_SKIPPED

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.usefixtures("spark_runtime_environment"),
    pytest.mark.xdist_group("pyspark"),
    pytest.mark.skipif(PYSPARK_SQL_TESTS_SKIPPED, reason=PYSPARK_SQL_SKIP_REASON),
]

DATABASE = "bb_upload_registration"


class SparkRegistrar(SparkTableRegistrationMixin):
    platform_name = "local-spark"
    database = DATABASE
    force_upload = False

    def __init__(self, spark, root: Path):
        self.spark = spark
        self.lookup_fails = False
        self._staging = LocalStaging(
            StagingConfig(uri=f"file://{root}", provider=CloudProvider.LOCAL, bucket="", prefix=str(root))
        )

    def execute_query(self, connection, query, query_id):
        if self.lookup_fails:
            return {"status": "FAILED", "error": "lookup unavailable"}
        return {"status": "SUCCESS", "results": [row.asDict() for row in self.spark.sql(query).collect()]}

    def _run_spark_ddl(self, statement: str) -> None:
        self.spark.sql(statement)

    def load(self, source: Path, scale: float, rows: dict[str, int]) -> dict[str, str]:
        source.mkdir()
        for table, count in rows.items():
            pq.write_table(pa.table({"k": list(range(count))}), source / f"{table}.parquet")
        benchmark = SimpleNamespace(name="tpch", scale_factor=scale)
        uris, _ = self.stage_and_register_tables(benchmark, None, source, list(rows), "parquet", "parquet")
        return uris

    def count(self, table: str) -> int:
        return self.spark.table(f"{DATABASE}.{table}").count()


def test_registration_follows_the_current_dataset_and_spares_managed_tables(tmp_path, pyspark_test_environment):
    from pyspark.sql import SparkSession

    spark = (
        SparkSession.builder.master("local[1]")
        .appName("benchbox-upload-registration")
        .config("spark.sql.warehouse.dir", str(tmp_path / "warehouse"))
        .config("spark.ui.enabled", "false")
        .getOrCreate()
    )
    try:
        spark.sql(f"CREATE DATABASE {DATABASE} LOCATION '{tmp_path / 'database'}'")
        registrar = SparkRegistrar(spark, tmp_path / "staging")
        small = registrar.load(tmp_path / "sf1", 1.0, {"lineitem": 10})
        assert registrar.count("lineitem") == 10

        large = registrar.load(tmp_path / "sf10", 10.0, {"lineitem": 100})
        assert registrar.count("lineitem") == 100
        assert registrar._count_registered_tables(None, ["lineitem"]) == {"lineitem": 100}
        assert list(Path(small["lineitem"].removeprefix("file://")).glob("*.parquet"))

        registrar.lookup_fails = True
        with pytest.raises(Exception, match="Cannot look up the existing table"):
            registrar.load(tmp_path / "sf100", 100.0, {"lineitem": 200})
        assert registrar.count("lineitem") == 100
        registrar.lookup_fails = False

        spark.sql(f"CREATE TABLE {DATABASE}.orders USING PARQUET AS SELECT 1 AS k")
        with pytest.raises(ConfigurationError, match="orders"):
            registrar.load(tmp_path / "sf2", 2.0, {"lineitem": 20, "part": 3, "orders": 30})
        assert registrar.count("orders") == 1
        assert registrar.count("lineitem") == 100
        assert not spark.catalog.tableExists(f"{DATABASE}.part")
        assert large["lineitem"] != small["lineitem"]
    finally:
        spark.sql(f"DROP DATABASE IF EXISTS {DATABASE} CASCADE")
        spark.stop()
