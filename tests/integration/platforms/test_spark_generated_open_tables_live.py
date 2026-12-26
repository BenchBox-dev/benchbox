from __future__ import annotations

import importlib.metadata
import json
import os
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
from benchbox.utils.verbosity import VerbositySettings
from tests.utilities.optional_engines import pyspark_skip_reason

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


def _load(directory: Path, config: BenchmarkConfig, work: Path) -> dict[str, tuple[int, int]]:
    from pyspark.sql import functions

    packages = f"io.delta:delta-spark_4.1_2.13:{importlib.metadata.version('delta-spark')},{ICEBERG_RUNTIME}"
    benchmark = _benchmark(config, directory)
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
        adapter.create_schema(benchmark, spark)
        adapter.load_data(benchmark, spark, directory)
        contents = {}
        for table in benchmark.get_schema():
            frame = spark.table(table)
            hashes = frame.select(functions.xxhash64(*frame.columns).cast("decimal(38,0)").alias("h"))
            row = hashes.agg(functions.count("h"), functions.sum("h")).first()
            contents[table] = (row[0], int(row[1] or 0))
        return contents
    finally:
        spark.stop()


@pytest.fixture(scope="module")
def delimited(tmp_path_factory: pytest.TempPathFactory) -> dict[str, tuple[int, int]]:
    work = tmp_path_factory.mktemp("delimited")
    directory = work / "data"
    config = _config({})
    _ensure_data_generated(_benchmark(config, directory), config)
    contents = _load(directory, config, work)
    assert all(rows > 0 for rows, _ in contents.values()), contents
    return contents


def _converted(directory: Path, table_format: str) -> BenchmarkConfig:
    config = _config({})
    _ensure_data_generated(_benchmark(config, directory), config)
    result = CliRunner().invoke(
        cli, ["convert", "--input", str(directory), "--format", table_format, "--benchmark", "tpch"]
    )
    assert result.exit_code == 0, result.output
    return _config({"table_format": table_format})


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
        config = _converted(directory, table_format)
    elif route == "sorted":
        config = _sorted(directory, monkeypatch, table_format)
    else:
        config = _direct(directory, table_format)

    tables = json.loads((directory / MANIFEST_FILENAME).read_text(encoding="utf-8"))["tables"]
    written = [table for table, entry in tables.items() if table_format in entry["formats"]]
    expected = get_presort_table_configs("tpch") if route == "sorted" else delimited
    assert set(expected) <= set(written), tables

    assert _load(directory, config, tmp_path) == delimited
