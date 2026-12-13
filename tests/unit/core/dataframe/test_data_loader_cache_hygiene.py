import os
from pathlib import Path
from unittest.mock import patch

import pytest

from benchbox.core.dataframe.capabilities import DataFormat
from benchbox.core.dataframe.data_loader import ConversionStatus, DataFrameDataLoader
from benchbox.core.dataframe.tuning.write_config import DataFrameWriteConfiguration, SortColumn

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


class _BenchmarkStub:
    name = "tpcds"

    @staticmethod
    def get_schema() -> dict[str, dict[str, list[dict[str, str]]]]:
        return {
            "store_sales": {
                "columns": [
                    {"name": "ss_sold_date_sk", "type": "INTEGER"},
                ]
            }
        }


class _SchemaLessBenchmarkStub:
    name = "unknown_benchmark"


class _MixedBenchmarkStub:
    name = "mixed"

    @staticmethod
    def get_schema() -> dict[str, dict[str, list[dict[str, str]]]]:
        return {name: {"columns": [{"name": "id", "type": "INTEGER"}]} for name in ("previous", "raw")}


def test_filter_source_files_for_benchmark_drops_non_schema_tables(tmp_path: Path) -> None:
    loader = DataFrameDataLoader(cache_dir=tmp_path)
    benchmark = _BenchmarkStub()

    import json

    (tmp_path / "store_sales.dat").write_bytes(b"1|")
    (tmp_path / "tpcds_sales_returns_obt.dat").write_bytes(b"2|")
    tables = {
        "store_sales": [{"path": "store_sales.dat", "size_bytes": 2}],
        "tpcds_sales_returns_obt": [{"path": "tpcds_sales_returns_obt.dat", "size_bytes": 10}],
    }
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps({"tables": tables}), encoding="utf-8")
    filtered = loader._get_source_files(benchmark, tmp_path).paths

    assert set(filtered.keys()) == {"store_sales"}


def test_filter_source_files_for_benchmark_warns_when_expected_tables_unavailable(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    loader = DataFrameDataLoader(cache_dir=tmp_path)
    benchmark = _SchemaLessBenchmarkStub()
    (tmp_path / "table_a.tbl").touch()

    with caplog.at_level("WARNING"):
        filtered = loader._get_source_files(benchmark, tmp_path).paths

    assert set(filtered.keys()) == {"table_a"}
    assert "source filtering is disabled" in caplog.text


def test_convert_data_prunes_untracked_cache_leaf_files(tmp_path: Path) -> None:
    loader = DataFrameDataLoader(cache_dir=tmp_path)
    benchmark = _BenchmarkStub()

    source_file = tmp_path / "store_sales.dat"
    source_file.write_text("1|\n", encoding="utf-8")
    benchmark.tables = {"store_sales": source_file}

    cache_path = loader.cache.get_cache_path("tpcds", 1.0, DataFormat.PARQUET)
    cache_path.mkdir(parents=True, exist_ok=True)
    stale_leaf = cache_path / "stale.parquet"
    stale_leaf.write_text("old", encoding="utf-8")
    keep_dir = cache_path / "old_subdir"
    keep_dir.mkdir()
    (keep_dir / "nested.txt").write_text("keep", encoding="utf-8")

    def _fake_convert(**kwargs):
        target_path = kwargs["target_path"]
        target_path.write_text("new", encoding="utf-8")
        return ConversionStatus.SUCCESS, 1

    with patch("benchbox.core.dataframe.data_loader.FormatConverter.convert_csv_to_parquet", side_effect=_fake_convert):
        converted = loader.prepare_benchmark_data(benchmark, 1.0, tmp_path)

    assert "store_sales" in converted
    assert not stale_leaf.exists()
    assert keep_dir.exists()
    assert (cache_path / "_manifest.json").exists()


@pytest.mark.parametrize("sort", [False, True], ids=["pass-through", "sort"])
@pytest.mark.parametrize("collision", [False, True], ids=["pruning-only", "name-collision"])
def test_prepare_preserves_previous_cache_input(tmp_path: Path, sort: bool, collision: bool) -> None:
    pq = pytest.importorskip("pyarrow.parquet")
    loader = DataFrameDataLoader(cache_dir=tmp_path / "cache")
    benchmark = _MixedBenchmarkStub()
    original = tmp_path / "original" / "items.csv"
    original.parent.mkdir()
    original.write_text("8\n3\n", encoding="utf-8")
    benchmark.tables = {"previous": original}
    previous = loader.prepare_benchmark_data(benchmark, 1.0)["previous"]
    assert isinstance(previous, Path)

    raw = tmp_path / ("items.csv" if collision else "other.csv")
    raw.write_text("7\n2\n", encoding="utf-8")
    benchmark.tables = {"raw": raw, "previous": previous}
    config = DataFrameWriteConfiguration(row_group_size=1, sort_by=[SortColumn("id")] if sort else [])

    prepared = loader.prepare_benchmark_data(benchmark, 1.0, write_config=config)
    prepared_raw = prepared["raw"]
    assert isinstance(prepared_raw, Path)
    prepared_previous = prepared["previous"]
    if sort:
        assert isinstance(prepared_previous, Path)
        assert prepared_previous != previous
        assert pq.read_table(prepared_previous)["id"].to_pylist() == [3, 8]
        assert pq.ParquetFile(prepared_previous).num_row_groups == 2
    else:
        assert prepared_previous == [previous]
    assert prepared_raw != previous
    assert pq.read_table(previous)["id"].to_pylist() == [8, 3]
    assert pq.read_table(prepared_raw)["id"].to_pylist() == ([2, 7] if sort else [7, 2])
    assert pq.ParquetFile(prepared_raw).num_row_groups == 2
    assert loader.applied_write_layout == (config if sort else None)

    os.utime(prepared_raw, (1_600_000_000, 1_600_000_000))
    before = prepared_raw.stat().st_mtime_ns
    assert loader.prepare_benchmark_data(benchmark, 1.0, write_config=config) == prepared
    assert prepared_raw.stat().st_mtime_ns == before
    assert loader.applied_write_layout == (config if sort else None)


def test_unchanged_source_reparsed_for_new_types_and_column_order(tmp_path: Path) -> None:
    from types import SimpleNamespace

    pq = pytest.importorskip("pyarrow.parquet")
    source = tmp_path / "items.tbl"
    source.write_bytes(b"007|2|\n")
    loader = DataFrameDataLoader(cache_dir=tmp_path / "cache")
    schema = {"items": {"columns": {"code": "VARCHAR", "n": "INTEGER"}}}
    benchmark = SimpleNamespace(name="codes", tables={"items": source}, get_schema=lambda: schema)

    def read_items():
        path = loader.prepare_benchmark_data(benchmark, 1.0)["items"]
        return pq.read_table(path).to_pylist()

    assert read_items() == [{"code": "007", "n": 2}]
    schema["items"]["columns"]["code"] = "INTEGER"
    assert read_items() == [{"code": 7, "n": 2}]
    schema["items"]["columns"] = {"n": "INTEGER", "code": "INTEGER"}
    assert read_items() == [{"n": 7, "code": 2}]


def test_cache_hit_cannot_return_a_converted_path_as_a_second_table(tmp_path: Path) -> None:
    pq = pytest.importorskip("pyarrow.parquet")
    loader = DataFrameDataLoader(cache_dir=tmp_path / "cache")
    benchmark = _MixedBenchmarkStub()
    raw = tmp_path / "items.csv"
    raw.write_text("9\n1\n", encoding="utf-8")
    benchmark.tables = {"raw": raw}
    previous = loader.prepare_benchmark_data(benchmark, 1.0)["raw"]
    assert isinstance(previous, Path)

    benchmark.tables = {"raw": raw, "previous": previous}
    prepared = loader.prepare_benchmark_data(benchmark, 1.0)

    assert prepared["previous"] == [previous]
    assert prepared["raw"] != previous
    assert pq.read_table(prepared["raw"])["id"].to_pylist() == [9, 1]
    assert pq.read_table(previous)["id"].to_pylist() == [9, 1]


def test_partial_conversion_does_not_report_write_layout_or_hit_cache(tmp_path: Path) -> None:
    pq = pytest.importorskip("pyarrow.parquet")
    loader = DataFrameDataLoader(cache_dir=tmp_path / "cache")
    benchmark = _MixedBenchmarkStub()
    cache_path = loader.cache.get_cache_path(benchmark.name, 1.0, DataFormat.PARQUET)
    cache_path.mkdir(parents=True)
    good = tmp_path / "raw.csv.1"
    good.write_text("8\n3\n", encoding="utf-8")
    bad = cache_path / "raw.csv.2"
    bad.write_text("1,2\n", encoding="utf-8")
    benchmark.tables = {"raw": [good, bad]}
    config = DataFrameWriteConfiguration(row_group_size=1)

    prepared = loader.prepare_benchmark_data(benchmark, 1.0, write_config=config)

    assert isinstance(prepared["raw"], list)
    converted, fallback = prepared["raw"]
    assert pq.read_table(converted)["id"].to_pylist() == [8, 3]
    assert fallback == bad
    assert loader.applied_write_layout is None

    os.utime(converted, ns=(1, 1))
    assert loader.prepare_benchmark_data(benchmark, 1.0, write_config=config) == prepared
    assert converted.stat().st_mtime_ns != 1
    assert loader.applied_write_layout is None
