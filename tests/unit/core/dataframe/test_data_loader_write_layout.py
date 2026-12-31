from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pyarrow as pa
import pyarrow.dataset as ds
import pyarrow.parquet as pq
import pytest

from benchbox.core.dataframe.data_loader import (
    DataFrameDataLoader,
    FormatConverter,
    WriteLayoutError,
    _supported_write_layout,
)
from benchbox.core.dataframe.tuning.write_config import DataFrameWriteConfiguration, PartitionColumn, SortColumn
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, file_sha256

pytestmark = [pytest.mark.unit, pytest.mark.medium]

PLATFORMS = ["polars", "pandas"]
ORDERS = pa.table(
    {
        "k": pa.array([3, 1, 2, 6, 4, 5], pa.int64()),
        "status": pa.array(["O", "F", "O", "F", "O", "F"]),
        "price": pa.array([Decimal(f"{n}.50") for n in (1, 2, 1, 2, 1, 2)], pa.decimal128(10, 2)),
        "day": pa.array([date(2024, 1, n) for n in range(1, 7)]),
    }
)
ORDER_COLUMNS = [("k", "BIGINT"), ("status", "VARCHAR"), ("price", "DECIMAL(10,2)"), ("day", "DATE")]
SCHEMA = {
    "orders": {"columns": [{"name": name, "type": sql_type} for name, sql_type in ORDER_COLUMNS]},
    "names": {"columns": [{"name": "id", "type": "BIGINT"}, {"name": "label", "type": "VARCHAR"}]},
}


class Benchmark:
    name = "layout"

    def __init__(self, tables):
        self.tables = tables

    def get_schema(self):
        return SCHEMA


def test_dask_prepares_money_as_floats_apart_from_the_exact_cache(tmp_path: Path) -> None:
    amounts = ["99999999.99", "0.10", "", "-1234567.89"]
    source = tmp_path / "data" / "orders.csv"
    source.parent.mkdir()
    source.write_text("".join(f"{row},O,{amount},2024-01-01\n" for row, amount in enumerate(amounts)), encoding="utf-8")
    exact = [Decimal(amount) if amount else None for amount in amounts]
    nearest = [None if amount is None else float(amount) for amount in exact]
    expected = {"polars": exact, "dask": nearest}

    prepared = {}
    for platform in ("polars", "dask", "polars"):
        loader = DataFrameDataLoader(platform=f"{platform}-df", cache_dir=tmp_path / "cache")
        paths = loader.prepare_benchmark_data(Benchmark({"orders": source}), 1.0, data_dir=source.parent)
        path = paths["orders"][0] if isinstance(paths["orders"], list) else paths["orders"]
        assert pq.read_table(path, partitioning=None)["price"].to_pylist() == expected[platform]
        assert prepared.setdefault(platform, path) == path

    assert prepared["dask"] != prepared["polars"]


def sort_by(column: str) -> DataFrameWriteConfiguration:
    return DataFrameWriteConfiguration(sort_by=[SortColumn(column)])


def write_parquet(path: Path, table: pa.Table) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, path)
    return path


def hive_orders(root: Path) -> list[Path]:
    ds.write_dataset(
        ORDERS,
        root / "orders",
        format="parquet",
        partitioning=ds.partitioning(pa.schema([ORDERS.schema.field("status")]), flavor="hive"),
    )
    return sorted((root / "orders").rglob("*.parquet"))


def record_digests(root: Path, tables: dict[str, list[Path]]) -> None:
    manifest = {
        "tables": {
            name: {
                "formats": {
                    "parquet": [
                        {"path": path.relative_to(root).as_posix(), "sha256": file_sha256(path)} for path in paths
                    ]
                }
            }
            for name, paths in tables.items()
        }
    }
    (root / MANIFEST_FILENAME).write_text(json.dumps(manifest), encoding="utf-8")


def prepare(tmp_path, platform, tables, config):
    loader = DataFrameDataLoader(platform=platform, cache_dir=tmp_path / "cache")
    benchmark = Benchmark(tables)
    paths = loader.prepare_benchmark_data(benchmark, 0.01, data_dir=tmp_path / "data", write_config=config)
    return loader, benchmark, {name: value if isinstance(value, list) else [value] for name, value in paths.items()}


def loaded_rows(platform: str, benchmark, name: str, paths: list[Path]) -> int:
    if platform == "polars":
        from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter as Adapter
    else:
        from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter as Adapter
    adapter = Adapter()
    return adapter.load_table(adapter.create_context(), name, paths, benchmark=benchmark)


def assert_sorted_orders(paths: list[Path]) -> None:
    for path in paths:
        table = pq.read_table(path, partitioning=None)
        assert table.schema.names == ORDERS.schema.names
        assert table.schema.types == ORDERS.schema.types
        assert table["k"].to_pylist() == sorted(table["k"].to_pylist())
    rows = [row for path in paths for row in pq.read_table(path, partitioning=None).to_pylist()]
    assert sorted(rows, key=lambda row: row["k"]) == ORDERS.sort_by("k").to_pylist()


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("source", ["single", "multi", "hive"])
def test_parquet_sources_are_rewritten_with_the_requested_sort(tmp_path, platform, source):
    data = tmp_path / "data"
    if source == "single":
        files = [write_parquet(data / "orders.parquet", ORDERS)]
    elif source == "multi":
        files = [write_parquet(data / "orders" / f"part-{n}.parquet", ORDERS.slice(n * 3, 3)) for n in (0, 1)]
    else:
        files = hive_orders(data)

    loader, benchmark, paths = prepare(tmp_path, platform, {"orders": files}, sort_by("k"))

    assert loader.applied_write_layout == sort_by("k")
    assert len(paths["orders"]) == len(files) and not set(paths["orders"]) & set(files)
    assert_sorted_orders(paths["orders"])
    assert loaded_rows(platform, benchmark, "orders", paths["orders"]) == ORDERS.num_rows


@pytest.mark.parametrize("platform", PLATFORMS)
def test_mixed_formats_are_all_rewritten_and_cached(tmp_path, platform, monkeypatch):
    data = tmp_path / "data"
    orders = write_parquet(data / "orders.parquet", ORDERS)
    names = data / "names.csv"
    names.write_text("2,b\n1,a\n", encoding="utf-8")
    tables = {"orders": [orders], "names": [names]}
    record_digests(data, tables)
    config = DataFrameWriteConfiguration(sort_by=[SortColumn("k"), SortColumn("id")])

    _, benchmark, first = prepare(tmp_path, platform, tables, config)
    assert_sorted_orders(first["orders"])
    assert pq.read_table(first["names"][0])["id"].to_pylist() == [1, 2]
    for name, rows in (("orders", ORDERS.num_rows), ("names", 2)):
        assert loaded_rows(platform, benchmark, name, first[name]) == rows

    def refuse(*args, **kwargs):
        raise AssertionError("cached run rewrote a table")

    monkeypatch.setattr(FormatConverter, "_write_with_layout", refuse)
    loader, _, second = prepare(tmp_path, platform, tables, config)
    assert second == first
    assert loader.applied_write_layout == config


@pytest.mark.parametrize("platform", PLATFORMS)
def test_parquet_without_a_layout_for_its_table_is_used_as_is(tmp_path, platform):
    data = tmp_path / "data"
    orders = write_parquet(data / "orders.parquet", ORDERS)
    names = write_parquet(data / "names.parquet", pa.table({"id": [2, 1], "label": ["b", "a"]}))

    loader, _, paths = prepare(tmp_path, platform, {"orders": [orders], "names": [names]}, sort_by("k"))

    assert paths["names"] == [names]
    assert_sorted_orders(paths["orders"])
    assert loader.applied_write_layout == sort_by("k")


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize("suffix", ["parquet", "csv"])
def test_a_sort_column_no_table_has_fails_the_load(tmp_path, platform, suffix):
    data = tmp_path / "data"
    source = data / f"names.{suffix}"
    if suffix == "parquet":
        write_parquet(source, pa.table({"id": [2, 1], "label": ["b", "a"]}))
    else:
        data.mkdir()
        source.write_text("2,b\n1,a\n", encoding="utf-8")
    record_digests(data, {"names": [source]})

    for _ in range(2):
        with pytest.raises(WriteLayoutError, match="no table has column missing"):
            prepare(tmp_path, platform, {"names": [source]}, sort_by("missing"))


@pytest.mark.parametrize("setting", ["dictionary_columns", "skip_dictionary_columns"])
def test_a_dictionary_setting_for_a_column_no_table_has_fails_the_load(tmp_path, setting):
    source = write_parquet(tmp_path / "data" / "names.parquet", pa.table({"id": [2, 1]}))
    with pytest.raises(WriteLayoutError, match="no table has column missing"):
        prepare(tmp_path, "polars", {"names": [source]}, DataFrameWriteConfiguration(**{setting: ["id", "missing"]}))


@pytest.mark.parametrize("suffix", ["parquet", "csv"])
def test_an_unreadable_source_fails_instead_of_loading_unsorted(tmp_path, suffix):
    source = tmp_path / "data" / f"orders.{suffix}"
    source.parent.mkdir()
    source.write_bytes(b"not,a\ntable")
    loader = DataFrameDataLoader(platform="polars", cache_dir=tmp_path / "cache")

    with pytest.raises(WriteLayoutError):
        loader.prepare_benchmark_data(
            Benchmark({"orders": [source]}), 0.01, data_dir=source.parent, write_config=sort_by("k")
        )
    assert loader.applied_write_layout is None


def test_parquet_tables_beside_text_tables_are_used_without_a_text_conversion(tmp_path, caplog):
    (tmp_path / "region.tbl").write_text("0|AFRICA|\n", encoding="utf-8")
    parquet = tmp_path / "nation.parquet"
    pq.write_table(pa.table({"n_nationkey": [0, 1]}), parquet)

    class MixedBenchmark:
        def get_schema(self):
            return {
                "region": {"columns": [{"name": "r_regionkey", "type": "INTEGER"}, {"name": "r_name", "type": "TEXT"}]},
                "nation": {"columns": [{"name": "n_nationkey", "type": "INTEGER"}]},
            }

        tables = {"region": tmp_path / "region.tbl", "nation": parquet}

    loader = DataFrameDataLoader(platform="polars", cache_dir=tmp_path / "cache")
    with caplog.at_level("ERROR"):
        files = loader.prepare_benchmark_data(MixedBenchmark(), 0.01, tmp_path)

    assert not caplog.records
    assert Path(files["nation"]) == parquet
    assert pq.read_table(files["region"]).num_rows == 1


def test_settings_the_conversion_cannot_apply_are_not_recorded(caplog: pytest.LogCaptureFixture) -> None:
    requested = DataFrameWriteConfiguration(
        partition_by=[PartitionColumn(name="k")], repartition_count=4, target_file_size_mb=64, row_group_size=1000
    )
    supported = _supported_write_layout(requested)
    assert supported == DataFrameWriteConfiguration(row_group_size=1000)
    assert "partition_by, target_file_size_mb, repartition_count" in caplog.text
    assert _supported_write_layout(None) is None
