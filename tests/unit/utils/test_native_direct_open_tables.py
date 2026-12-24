from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pytest
from click.testing import CliRunner

from benchbox.cli.main import cli
from benchbox.core.benchmark_loader import get_benchmark_instance, get_core_benchmark_class
from benchbox.core.runner.conversion import FormatConversionOrchestrator
from benchbox.core.runner.runner import _ensure_data_generated
from benchbox.core.schemas import BenchmarkConfig
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME
from benchbox.utils.format_converters import ConversionOptions

wheel = pytest.importorskip("benchbox_datagen")
deltalake = pytest.importorskip("deltalake")
pytest.importorskip("pyiceberg")

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.skipif(
        not hasattr(wheel.FileStat, "sha256"), reason="requires benchbox-datagen with per-file SHA-256 digests"
    ),
]


def _require_duckdb_extension(name: str) -> None:
    connection = duckdb.connect()
    try:
        connection.execute(f"INSTALL {name}")
        connection.execute(f"LOAD {name}")
    except duckdb.Error as error:
        pytest.skip(f"DuckDB {name} extension not available: {error}")
    finally:
        connection.close()


def _config(name: str, table_format: str | None = None) -> BenchmarkConfig:
    return BenchmarkConfig(
        name=name,
        display_name=name,
        scale_factor=0.01,
        options={
            "datagen_backend": "native",
            "datagen_backend_version": wheel.__version__,
            **({"table_format": table_format, "table_format_compression": "snappy"} if table_format else {}),
        },
    )


def _benchmark(config: BenchmarkConfig, directory: Path) -> Any:
    return get_benchmark_instance(config, benchmark_class=get_core_benchmark_class(config.name), output_dir=directory)


def _generate(config: BenchmarkConfig, directory: Path) -> tuple[bool, bool]:
    return _ensure_data_generated(_benchmark(config, directory), config)


def _convert(name: str, directory: Path, target: str) -> None:
    FormatConversionOrchestrator().convert_benchmark_tables(
        directory / MANIFEST_FILENAME,
        directory,
        target,
        _benchmark(_config(name), directory).get_schema(),
        ConversionOptions(compression="snappy"),
    )


def _manifest(directory: Path) -> dict[str, Any]:
    return json.loads((directory / MANIFEST_FILENAME).read_text(encoding="utf-8"))


def _read(path: Path, table: str, table_format: str) -> pa.Table:
    if table_format == "delta":
        return deltalake.DeltaTable(str(path)).to_pyarrow_table()
    if table_format == "iceberg":
        from benchbox.utils.iceberg_layout import open_static_iceberg_table, resolve_iceberg_metadata_file

        return open_static_iceberg_table(resolve_iceberg_metadata_file(path)).scan().to_arrow()
    connection = duckdb.connect()
    try:
        if table_format == "vortex":
            connection.execute("LOAD vortex")
            return connection.execute(f"SELECT * FROM read_vortex('{path}')").to_arrow_table()
        connection.execute("LOAD ducklake")
        connection.execute(f"ATTACH 'ducklake:{path / 'metadata.ducklake'}' AS lake (DATA_PATH '{path / 'data'}')")
        return connection.execute(f"SELECT * FROM lake.main.{table}").to_arrow_table()
    finally:
        connection.close()


def _tables(directory: Path, table_format: str) -> dict[str, pa.Table]:
    return {
        table: _read(directory / data["formats"][table_format][0]["path"], table, table_format)
        for table, data in _manifest(directory)["tables"].items()
    }


def _ordered(table: pa.Table) -> pa.Table:
    return table.sort_by([(name, "ascending") for name in table.column_names]).combine_chunks()


@pytest.mark.parametrize("table_format", ["delta", "iceberg", "vortex", "ducklake"])
@pytest.mark.parametrize("name", ["tpch", "tpcds"])
def test_converting_a_parquet_only_dataset_equals_converting_the_delimited_one(
    tmp_path: Path, name: str, table_format: str
) -> None:
    if table_format in ("vortex", "ducklake"):
        _require_duckdb_extension(table_format)
    results = {}
    for source, requested in (("delimited", None), ("parquet", "parquet")):
        directory = tmp_path / source
        _generate(_config(name, requested), directory)
        converted = CliRunner().invoke(
            cli, ["convert", "--input", str(directory), "--format", table_format, "--benchmark", name]
        )
        assert converted.exit_code == 0, converted.output
        results[source] = _tables(directory, table_format)
    assert results["parquet"].keys() == results["delimited"].keys()
    for table, expected in results["delimited"].items():
        actual = results["parquet"][table]
        assert actual.schema.names == expected.schema.names
        assert actual.schema.types == expected.schema.types, table
        assert _ordered(actual).equals(_ordered(expected)), table
    if table_format != "ducklake":
        assert not _generate(_config(name, "parquet"), tmp_path / "parquet")[0]


@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
@pytest.mark.parametrize("name", ["tpch", "tpcds", "ssb", "h2odb"])
def test_a_direct_open_table_request_writes_only_the_tables_and_matches_the_converted_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, table_format: str
) -> None:
    converted = tmp_path / "converted"
    _generate(_config(name), converted)
    _convert(name, converted, table_format)
    expected = _tables(converted, table_format)
    direct = tmp_path / "direct"

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the direct route wrote intermediate files")

    monkeypatch.setattr(wheel, "write_tables", refuse)
    assert _generate(_config(name, table_format), direct)[0]

    manifest = _manifest(direct)
    assert manifest["formats"] == [table_format]
    table_directories = [direct / data["formats"][table_format][0]["path"] for data in manifest["tables"].values()]
    for path in direct.rglob("*"):
        if path.is_file() and path.name != MANIFEST_FILENAME:
            assert any(path.is_relative_to(directory) for directory in table_directories), path
    actual = _tables(direct, table_format)
    assert actual.keys() == expected.keys()
    for table, rows in expected.items():
        assert actual[table].column_names == rows.column_names
        assert _ordered(actual[table].cast(rows.schema)).equals(_ordered(rows)), table

    stamps = {path: path.stat().st_mtime_ns for path in direct.rglob("*") if path.is_file()}
    assert _generate(_config(name, table_format), direct) == (False, True)
    _convert(name, direct, table_format)
    assert {path: path.stat().st_mtime_ns for path in direct.rglob("*") if path.is_file()} == stamps


@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
def test_data_cached_by_the_converting_route_is_regenerated_once_and_keeps_user_files(
    tmp_path: Path, table_format: str
) -> None:
    _generate(_config("tpch"), tmp_path)
    _convert("tpch", tmp_path, table_format)
    mine = tmp_path / "mine.tbl"
    mine.write_text("keep")

    assert _generate(_config("tpch", table_format), tmp_path)[0]

    assert mine.read_text(encoding="utf-8") == "keep"
    assert [path.name for path in tmp_path.rglob("*.tbl")] == [mine.name]
    assert not (tmp_path / "lineitem").exists()
    assert not _generate(_config("tpch", table_format), tmp_path)[0]

    assert _generate(_config("tpch", "parquet"), tmp_path)[0]
    assert (tmp_path / "lineitem.parquet").is_file()
    assert mine.read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
def test_a_damaged_direct_table_is_repaired_without_rewriting_the_others(tmp_path: Path, table_format: str) -> None:
    config = _config("ssb", table_format)
    _generate(config, tmp_path)
    paths = {
        table: tmp_path / data["formats"][table_format][0]["path"]
        for table, data in _manifest(tmp_path)["tables"].items()
    }
    damaged = next(paths["customer"].rglob("*.parquet"))
    damaged.write_bytes(b"damaged")
    healthy = {path: path.stat().st_mtime_ns for path in paths["supplier"].rglob("*") if path.is_file()}

    assert _generate(config, tmp_path)[0]

    repaired = tmp_path / _manifest(tmp_path)["tables"]["customer"]["formats"][table_format][0]["path"]
    assert _read(repaired, "customer", table_format).num_rows == 300
    assert {path: path.stat().st_mtime_ns for path in healthy} == healthy
    assert not _generate(config, tmp_path)[0]


def test_coffeeshop_delta_is_converted_because_the_library_cannot_store_its_time_column(tmp_path: Path) -> None:
    config = _config("coffeeshop", "delta")
    _generate(config, tmp_path)
    assert _manifest(tmp_path)["formats"] == ["tbl"]
    _convert("coffeeshop", tmp_path, "delta")
    assert _tables(tmp_path, "delta")["order_lines"].num_rows > 0
