from __future__ import annotations

from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.core.schemas import BenchmarkConfig
from benchbox.core.tpch.benchmark import TPCHBenchmark

pytestmark = [pytest.mark.unit, pytest.mark.medium]

_TBL_ROW = "1|Supplier#000000001|address|17|27-918-335-1736|5755.94|comment|\n"


def _run_load(adapter_module: str, adapter_class: str, source: Path, tmp_path: Path):
    module = pytest.importorskip(f"benchbox.platforms.dataframe.{adapter_module}")
    from benchbox.platforms.dataframe.benchmark_mixin import DataFramePhases, DataFrameRunOptions

    benchmark = TPCHBenchmark(scale_factor=0.01, output_dir=tmp_path / "data")
    benchmark.tables = {"supplier": source}
    config = BenchmarkConfig(name="tpch", display_name="TPC-H", scale_factor=0.01)
    return getattr(module, adapter_class)().run_benchmark(
        benchmark,
        benchmark_config=config,
        phases=DataFramePhases(load=True, execute=False),
        options=DataFrameRunOptions(cache_dir=tmp_path / "cache", ignore_memory_warnings=True),
    )


def test_a_datafusion_run_on_snappy_parquet_records_what_it_read(tmp_path: Path) -> None:
    source = tmp_path / "supplier.parquet"
    pq.write_table(
        pa.table(
            {
                "s_suppkey": pa.array([1], pa.int64()),
                "s_name": ["Supplier#000000001"],
                "s_address": ["address"],
                "s_nationkey": pa.array([17], pa.int32()),
                "s_phone": ["27-918-335-1736"],
                "s_acctbal": pa.array([None], pa.decimal128(15, 2)),
                "s_comment": ["comment"],
            }
        ),
        source,
        compression="snappy",
    )

    run_config = _run_load("datafusion_df", "DataFusionDataFrameAdapter", source, tmp_path).execution_metadata[
        "run_config"
    ]

    assert (run_config["table_format"], run_config["table_format_compression"]) == ("parquet", "snappy")
    assert run_config["money_type"] == "decimal"
    assert run_config["queried_file_layout"]["supplier"] == {
        "format": "parquet",
        "codec": "snappy",
        "row_group_size": 1,
        "writer": pq.read_metadata(source).created_by,
        "decimal_type": pq.read_metadata(source).schema.column(5).physical_type,
    }


def test_a_polars_run_on_delimited_data_records_the_cache_it_read(tmp_path: Path) -> None:
    source = tmp_path / "supplier.tbl"
    source.write_text(_TBL_ROW, encoding="utf-8")

    run_config = _run_load("polars_df", "PolarsDataFrameAdapter", source, tmp_path).execution_metadata["run_config"]
    cached = next((tmp_path / "cache").rglob("supplier*.parquet"))
    codec = pq.ParquetFile(cached).metadata.row_group(0).column(0).compression.lower()

    assert (run_config["table_format"], run_config["table_format_compression"]) == ("parquet", codec)
    assert run_config["money_type"] == "decimal"


def test_a_later_run_that_skips_loading_forgets_the_earlier_data(tmp_path: Path) -> None:
    pytest.importorskip("polars")
    from benchbox.platforms.dataframe.benchmark_mixin import DataFramePhases, DataFrameRunOptions
    from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

    source = tmp_path / "supplier.tbl"
    source.write_text(_TBL_ROW, encoding="utf-8")
    benchmark = TPCHBenchmark(scale_factor=0.01, output_dir=tmp_path / "data")
    benchmark.tables = {"supplier": source}
    config = BenchmarkConfig(name="tpch", display_name="TPC-H", scale_factor=0.01)
    options = DataFrameRunOptions(cache_dir=tmp_path / "cache", ignore_memory_warnings=True)
    adapter = PolarsDataFrameAdapter()

    first, second = (
        adapter.run_benchmark(
            benchmark, benchmark_config=config, phases=DataFramePhases(load=load, execute=False), options=options
        )
        for load in (True, False)
    )

    assert first.execution_metadata["run_config"]["table_format"] == "parquet"
    assert "table_format" not in second.execution_metadata["run_config"]
    assert "queried_file_layout" not in second.execution_metadata["run_config"]
    assert (dict(adapter._loaded_storage), dict(adapter._loaded_paths)) == ({}, {})


def test_a_sql_run_records_exact_money(tmp_path: Path) -> None:
    pytest.importorskip("duckdb")
    from benchbox.platforms.duckdb import DuckDBAdapter

    benchmark = TPCHBenchmark(scale_factor=0.01, output_dir=tmp_path / "data")
    benchmark.generate_data()

    result = DuckDBAdapter(database_path=str(tmp_path / "db.duckdb")).run_benchmark(
        benchmark, benchmark_name="tpch", scale_factor=0.01, query_subset=["6"]
    )

    assert result.execution_metadata["run_config"]["money_type"] == "decimal"


@pytest.mark.parametrize(
    ("adapter_module", "adapter_class"),
    [("polars_df", "PolarsDataFrameAdapter"), ("datafusion_df", "DataFusionDataFrameAdapter")],
    ids=["polars", "datafusion"],
)
def test_a_dataframe_run_records_the_layout_of_the_converted_files(
    tmp_path: Path, adapter_module: str, adapter_class: str
) -> None:
    source = tmp_path / "supplier.tbl"
    source.write_text(_TBL_ROW, encoding="utf-8")

    run_config = _run_load(adapter_module, adapter_class, source, tmp_path).execution_metadata["run_config"]
    cached = next((tmp_path / "cache").rglob("supplier*.parquet"))
    metadata = pq.read_metadata(cached)
    decimal_column = metadata.schema.column(metadata.schema.names.index("s_acctbal"))

    assert run_config["queried_file_layout"]["supplier"] == {
        "format": "parquet",
        "codec": metadata.row_group(0).column(0).compression.lower(),
        "row_group_size": 1,
        "writer": metadata.created_by,
        "decimal_type": decimal_column.physical_type,
    }
