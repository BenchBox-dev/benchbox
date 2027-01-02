from __future__ import annotations

import importlib.metadata
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from benchbox.cli.main import cli
from benchbox.cli.run_platform_resolution import _resolve_data_organization_payload
from benchbox.core.benchmark_loader import get_benchmark_instance, get_core_benchmark_class
from benchbox.core.benchmark_registry import get_presort_table_configs
from benchbox.core.runner.runner import ValidationOptions, _configure_lifecycle_adapter, _ensure_data_generated
from benchbox.core.schemas import BenchmarkConfig, DatabaseConfig
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME
from benchbox.utils.native_datagen import DATA_ORGANIZATION_ENV
from benchbox.utils.path_utils import dataset_format_path
from benchbox.utils.verbosity import VerbositySettings
from tests.unit.platforms.test_managed_spark_upload_registration import _build, _local_staging
from tests.utilities.optional_engines import pyspark_skip_reason
from tests.utilities.spark_row_counts import livy_sql_output

ICEBERG_RUNTIME = "org.apache.iceberg:iceberg-spark-runtime-4.1_2.13:1.11.0"


def _skip_reason() -> str | None:
    reason = pyspark_skip_reason()
    if reason:
        return reason
    import pyspark

    if not pyspark.__version__.startswith("4.1."):
        return f"needs Spark 4.1, which has both Delta and Iceberg runtimes; found {pyspark.__version__}"
    return None


pytestmark = [
    pytest.mark.integration,
    pytest.mark.medium,
    pytest.mark.live_integration,
    pytest.mark.skipif(
        os.environ.get("BENCHBOX_REQUIRE_SPARK_41") != "1" and _skip_reason() is not None,
        reason=str(_skip_reason()),
    ),
]


def _config(options: dict[str, Any]) -> BenchmarkConfig:
    return BenchmarkConfig(
        name="tpch",
        display_name="tpch",
        scale_factor=0.01,
        options={"datagen_backend": "native", **options},
    )


def _benchmark(config: BenchmarkConfig, directory: Path) -> Any:
    return get_benchmark_instance(config, benchmark_class=get_core_benchmark_class("tpch"), output_dir=directory)


@contextmanager
def _spark_adapter(benchmark: Any, config: BenchmarkConfig, work: Path) -> Iterator[tuple[Any, Any]]:
    packages = f"io.delta:delta-spark_4.1_2.13:{importlib.metadata.version('delta-spark')},{ICEBERG_RUNTIME}"
    adapter, _ = _configure_lifecycle_adapter(
        None,
        DatabaseConfig(type="spark", name="spark"),
        {
            "benchmark": "tpch",
            "scale_factor": 0.01,
            "master": "local[2]",
            "driver_memory": "2g",
            "warehouse_dir": str(work / "warehouse"),
            "spark_config": {"spark.jars.packages": packages, "spark.local.dir": str(work / "local")},
        },
        benchmark,
        config,
        ValidationOptions(),
        VerbositySettings.default(),
        "native",
    )
    spark = adapter.create_connection(database="default")
    try:
        yield adapter, spark
    finally:
        spark.stop()


@pytest.mark.usefixtures("spark_runtime_environment", "pyspark_test_environment")
@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
def test_restart_counts_only_the_current_snapshot(tmp_path: Path, table_format: str) -> None:
    from benchbox.platforms.base.connection_lifecycle import DATABASE_MARKER

    config = _config({"table_format": table_format})
    benchmark = _benchmark(config, tmp_path / "data")
    warehouse = tmp_path / "warehouse"
    orders = warehouse / "orders"
    with _spark_adapter(benchmark, config, tmp_path) as (adapter, spark):
        (warehouse / DATABASE_MARKER).mkdir(parents=True)
        if table_format == "iceberg":
            spark.conf.set("spark.sql.catalog.original", "org.apache.iceberg.spark.SparkCatalog")
            spark.conf.set("spark.sql.catalog.original.type", "hadoop")
            spark.conf.set("spark.sql.catalog.original.warehouse", tmp_path.as_uri())
            spark.range(15_001).writeTo("original.warehouse.orders").using("iceberg").create()
        else:
            spark.range(15_001).write.format("delta").save(orders.as_uri())
        with pytest.raises(RuntimeError, match="15,001 rows, at most 15,000 expected"):
            adapter._clear_own_orphaned_tables(spark, ["orders"], benchmark)
        assert spark.read.format(table_format).load(orders.as_uri()).count() == 15_001

        if table_format == "iceberg":
            spark.range(2).writeTo("original.warehouse.orders").overwritePartitions()
        else:
            spark.range(2).write.format("delta").mode("overwrite").save(orders.as_uri())
        adapter._clear_own_orphaned_tables(spark, ["orders"], benchmark)
        assert not orders.exists()


@pytest.mark.usefixtures("spark_runtime_environment", "pyspark_test_environment")
def test_restart_preserves_iceberg_when_only_the_catalog_knows_the_committed_snapshot(tmp_path: Path) -> None:
    import pyarrow as pa
    from pyiceberg.catalog.sql import SqlCatalog

    from benchbox.platforms.base.connection_lifecycle import DATABASE_MARKER

    config = _config({"table_format": "iceberg"})
    benchmark = _benchmark(config, tmp_path / "data")
    warehouse = tmp_path / "warehouse"
    orders = warehouse / "orders"
    (warehouse / DATABASE_MARKER).mkdir(parents=True)
    catalog = SqlCatalog("original", uri=f"sqlite:///{tmp_path / 'catalog.db'}")
    try:
        catalog.create_namespace("bench")
        rows = pa.table({"id": range(15_001)})
        table = catalog.create_table("bench.orders", schema=rows.schema, location=orders.as_uri())
        empty_metadata = Path(table.metadata_location.removeprefix("file://")).read_bytes()
        table.append(rows)
        uncommitted = orders / "metadata" / "00002-abandoned.metadata.json"
        uncommitted.write_bytes(empty_metadata)
        assert catalog.load_table("bench.orders").scan().count() == 15_001
    finally:
        catalog.engine.dispose()

    with _spark_adapter(benchmark, config, tmp_path) as (adapter, spark):
        with pytest.raises(RuntimeError, match="cannot identify the committed Iceberg snapshot"):
            adapter._clear_own_orphaned_tables(spark, ["orders"], benchmark)
        assert uncommitted.read_bytes() == empty_metadata
        assert table.scan().count() == 15_001


def _load(directory: Path, config: BenchmarkConfig, work: Path) -> dict[str, tuple[int, int]]:
    from pyspark.sql import functions

    benchmark = _benchmark(config, directory)
    with _spark_adapter(benchmark, config, work) as (adapter, spark):
        adapter.create_schema(benchmark, spark)
        adapter.load_data(benchmark, spark, directory)
        contents = {}
        for table in benchmark.get_schema():
            frame = spark.table(table)
            hashes = frame.select(functions.xxhash64(*frame.columns).cast("decimal(38,0)").alias("h"))
            row = hashes.agg(functions.count("h"), functions.sum("h")).first()
            contents[table] = (row[0], int(row[1] or 0))
        return contents


@pytest.fixture(scope="module")
def delimited(tmp_path_factory: pytest.TempPathFactory) -> dict[str, tuple[int, int]]:
    work = tmp_path_factory.mktemp("delimited")
    directory = work / "data"
    config = _config({})
    _ensure_data_generated(_benchmark(config, directory), config)
    contents = _load(directory, config, work)
    assert all(rows > 0 for rows, _ in contents.values()), contents
    return contents


def _converted(directory: Path, table_format: str) -> tuple[BenchmarkConfig, Path]:
    config = _config({})
    _ensure_data_generated(_benchmark(config, directory), config)
    result = CliRunner().invoke(
        cli, ["convert", "--input", str(directory), "--format", table_format, "--benchmark", "tpch"]
    )
    assert result.exit_code == 0, result.output
    return _config({"table_format": table_format}), dataset_format_path(directory, table_format)


def _sorted(directory: Path, monkeypatch: pytest.MonkeyPatch, table_format: str) -> BenchmarkConfig:
    payload = _resolve_data_organization_payload("tpch", f"{table_format}-sorted", None)
    monkeypatch.setenv(DATA_ORGANIZATION_ENV, json.dumps(payload))
    config = _config({"data_organization": payload})
    _ensure_data_generated(_benchmark(config, directory), config)
    return config


def _direct(directory: Path, table_format: str) -> BenchmarkConfig:
    config = _config({"table_format": table_format, "table_format_compression": "snappy"})
    _ensure_data_generated(_benchmark(config, directory), config)
    return config


@pytest.mark.parametrize(
    ("platform", "table_format"),
    [("fabric-spark", "parquet"), ("fabric-spark", "delta"), ("quanton", "delta")],
)
def test_managed_spark_load_reports_the_rows_spark_counts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    delimited: dict[str, tuple[int, int]],
    platform: str,
    table_format: str,
) -> None:
    config = _config({"table_format": table_format, "table_format_compression": "snappy"})
    benchmark = _benchmark(config, tmp_path / "data")
    _ensure_data_generated(benchmark, config)
    adapter = _build(platform, monkeypatch, **({"table_format": "delta"} if platform == "quanton" else {}))
    adapter.requested_table_format = table_format
    adapter._staging = _local_staging(tmp_path / "staging")

    with _spark_adapter(benchmark, _config({"table_format": "delta"}), tmp_path) as (_, spark):

        def run(statement: str) -> tuple[list[str], list[list[Any]]]:
            frame = spark.sql(statement)
            return frame.columns, [list(row) for row in frame.collect()]

        def execute_query(connection: Any, query: str, query_id: str) -> dict[str, Any]:
            columns, rows = run(query)
            return {"status": "SUCCESS", "results": [dict(zip(columns, row, strict=True)) for row in rows]}

        if platform == "quanton":
            monkeypatch.setattr(adapter, "_run_spark_ddl", run)
            monkeypatch.setattr(adapter, "execute_query", execute_query)
        else:
            monkeypatch.setattr(adapter, "_execute_statement", lambda code, kind="sql": livy_sql_output(*run(code)))
        run("CREATE DATABASE IF NOT EXISTS benchbox")
        run("USE benchbox")
        stats, _, _ = adapter.load_data(benchmark, None, tmp_path / "data")
        providers = {
            row["data_type"].lower()
            for table in stats
            for row in spark.sql(f"DESCRIBE TABLE EXTENDED {table}").collect()
            if row["col_name"] == "Provider"
        }

    assert stats == {table: rows for table, (rows, _) in delimited.items()}
    assert providers == {table_format}


@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
@pytest.mark.parametrize("route", ["converted", "sorted", "direct"])
def test_spark_loads_the_same_rows_as_delimited_data(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    delimited: dict[str, tuple[int, int]],
    route: str,
    table_format: str,
) -> None:
    directory = tmp_path / "data"
    if route == "converted":
        config, directory = _converted(directory, table_format)
    elif route == "sorted":
        config = _sorted(directory, monkeypatch, table_format)
    else:
        config = _direct(directory, table_format)

    tables = json.loads((directory / MANIFEST_FILENAME).read_text(encoding="utf-8"))["tables"]
    written = [table for table, entry in tables.items() if table_format in entry["formats"]]
    expected = get_presort_table_configs("tpch") if route == "sorted" else delimited
    assert set(expected) <= set(written), tables

    assert _load(directory, config, tmp_path) == delimited
