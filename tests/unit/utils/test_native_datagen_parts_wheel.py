from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from benchbox.core.tpcds.generator.manager import TPCDSDataGenerator
from benchbox.core.tpch.generator import TPCHDataGenerator
from benchbox.core.tpch_skew.generator import TPCHSkewDataGenerator
from benchbox.utils.datagen_backend import BoundDatagenBackend
from benchbox.utils.native_datagen import bind_datagen_backend, write_native_tables

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def _manifest(directory: Path) -> dict:
    return json.loads((directory / "_datagen_manifest.json").read_text(encoding="utf-8"))


def test_partial_skew_cache_returns_the_same_formats_it_validates(tmp_path: Path) -> None:
    from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn

    pytest.importorskip("benchbox_datagen")
    layout = DataOrganizationConfig(table_configs={"region": [SortColumn("r_regionkey")]})
    generator = TPCHSkewDataGenerator(scale_factor=0.01, output_dir=tmp_path, parallel=2, data_organization=layout)
    generator.datagen_binding = BoundDatagenBackend("native")
    expected = generator.generate()
    manifest = _manifest(tmp_path)
    manifest["tables"]["orders"]["formats"]["parquet"] = [{"path": "missing-orders.parquet", "row_count": 15_000}]
    manifest["format_preference"] = ["parquet", "tbl"]
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    assert generator.generate() == expected

    region = manifest["tables"]["region"]["formats"]["parquet"]
    region.append(region[0])
    assert not generator.manifest_matches_datagen_identity(manifest)


def test_partial_organization_keeps_unorganized_tables_split(tmp_path: Path) -> None:
    from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn

    pytest.importorskip("benchbox_datagen")
    generator = TPCHDataGenerator(scale_factor=0.01, output_dir=tmp_path, parallel=3)
    generator.datagen_binding = BoundDatagenBackend("native")
    generator._data_organization_config = DataOrganizationConfig(table_configs={"region": [SortColumn("r_regionkey")]})

    paths = generator.generate()
    assert isinstance(paths["region"], Path) and paths["region"].suffix == ".parquet"
    assert isinstance(paths["lineitem"], list)
    assert len(paths["lineitem"]) == 3
    manifest = _manifest(tmp_path)
    assert generator.manifest_matches_datagen_identity(manifest)
    generator.parallel = 1
    assert not generator.manifest_matches_datagen_identity(manifest)
    generator.parallel = 3
    manifest["format_preference"] = ["parquet", "tbl"]
    paths["lineitem"][1].unlink()
    assert not generator.manifest_matches_datagen_identity(manifest)


@pytest.mark.parametrize(
    ("generator_class", "organized_table", "column", "plain_table"),
    [(TPCHDataGenerator, "region", "r_regionkey", "orders"), (TPCDSDataGenerator, "item", "i_item_sk", "store_sales")],
)
def test_native_reuse_ignores_manifest_preference(
    tmp_path: Path, generator_class, organized_table: str, column: str, plain_table: str
) -> None:
    from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn

    pytest.importorskip("benchbox_datagen")
    generator = generator_class(
        scale_factor=0.01,
        output_dir=tmp_path,
        parallel=2,
        data_organization=DataOrganizationConfig(table_configs={organized_table: [SortColumn(column)]}),
    )
    generator.datagen_binding = BoundDatagenBackend("native")
    expected = generator.generate()
    manifest = _manifest(tmp_path)
    manifest["tables"][plain_table]["formats"]["csv"] = [{"path": "missing.csv"}]
    manifest["format_preference"] = ["csv", "tbl", "parquet"]
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    assert generator.generate() == expected
    assert _manifest(tmp_path) == manifest

    del manifest["tables"][organized_table]["formats"]["tbl"]
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    assert generator.generate() == expected
    assert _manifest(tmp_path)["tables"][organized_table]["formats"]["tbl"]


def _digest(paths: list[Path]) -> str:
    digest = hashlib.sha256()
    for path in paths:
        digest.update(path.read_bytes())
    return digest.hexdigest()


def test_library_parts_concatenate_to_the_whole_table_so_cached_data_stays_valid(tmp_path: Path) -> None:
    pytest.importorskip("benchbox_datagen")
    whole = write_native_tables("tpch", 0.01, tmp_path / "whole")
    split = write_native_tables("tpch", 0.01, tmp_path / "split", parts=3)

    assert whole.files.keys() == split.files.keys()
    for table, file in split.files.items():
        assert file.rows == whole.files[table].rows
        assert _digest(file.paths) == _digest(whole.files[table].paths), table
    assert len(split.files["lineitem"].parts) == 3
    assert len(split.files["nation"].parts) == 1


@pytest.fixture(scope="module")
def multi_part_tpch(tmp_path_factory: pytest.TempPathFactory):
    pytest.importorskip("benchbox_datagen")
    from benchbox import TPCH

    directory = tmp_path_factory.mktemp("native-parts")
    benchmark = TPCH(scale_factor=0.01, output_dir=directory, parallel=3)
    bind_datagen_backend(benchmark, "native", None)
    benchmark.generate_data()
    manifest = _manifest(directory)
    expected = {
        table: sum(entry["row_count"] for entry in entries["formats"]["tbl"])
        for table, entries in manifest["tables"].items()
    }
    assert [entry["path"] for entry in manifest["tables"]["lineitem"]["formats"]["tbl"]] == [
        "lineitem.tbl.1",
        "lineitem.tbl.2",
        "lineitem.tbl.3",
    ]
    return benchmark, directory, expected


def test_duckdb_loads_every_native_part(multi_part_tpch) -> None:
    pytest.importorskip("duckdb")
    from benchbox.platforms.duckdb import DuckDBAdapter

    benchmark, directory, expected = multi_part_tpch
    adapter = DuckDBAdapter()
    connection = adapter.create_connection()
    try:
        adapter.create_schema(benchmark, connection)
        table_stats, _, _ = adapter.load_data(benchmark, connection, directory)
        loaded = {table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in expected}
    finally:
        adapter.close_connection(connection)

    assert loaded == expected
    assert {table.lower(): rows for table, rows in table_stats.items()} == expected


def test_dataframe_loader_reads_every_native_part(multi_part_tpch, tmp_path: Path) -> None:
    pq = pytest.importorskip("pyarrow.parquet")
    pytest.importorskip("polars")
    from benchbox import TPCH
    from benchbox.core.dataframe.data_loader import DataFrameDataLoader

    _, directory, expected = multi_part_tpch
    benchmark = TPCH(scale_factor=0.01, output_dir=directory, parallel=3)
    loader = DataFrameDataLoader(platform="polars-df", cache_dir=tmp_path / "cache")

    prepared = loader.prepare_benchmark_data(benchmark, 0.01, directory)

    rows = {
        table: sum(pq.read_metadata(path).num_rows for path in (paths if isinstance(paths, list) else [paths]))
        for table, paths in prepared.items()
    }
    assert rows == expected
