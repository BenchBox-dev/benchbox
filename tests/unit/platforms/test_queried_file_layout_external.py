from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox import TPCH
from benchbox.core.results.execution_variant import read_execution_variant
from benchbox.core.results.schema import build_result_payload
from benchbox.core.runner.runner import run_benchmark_lifecycle
from benchbox.core.schemas import BenchmarkConfig, DatabaseConfig
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.platforms.presto import PrestoAdapter
from benchbox.platforms.redshift import RedshiftAdapter
from benchbox.platforms.trino import TrinoAdapter

pytest.importorskip("duckdb", reason="DuckDB not installed")

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def _footers(path: Path) -> dict:
    import pyarrow.parquet as pq

    metadata = pq.read_metadata(path)
    groups = [metadata.row_group(index) for index in range(metadata.num_row_groups)]
    decimals = {
        metadata.schema.column(index).physical_type
        for index in range(metadata.num_columns)
        if metadata.schema.column(index).logical_type.type == "DECIMAL"
    }
    codec = groups[0].column(0).compression.lower()
    return {
        "format": "parquet",
        "codec": "none" if codec == "uncompressed" else codec,
        "row_group_size": max(group.num_rows for group in groups),
        "writer": metadata.created_by,
        "decimal_type": decimals.pop(),
    }


def _run(tmp_path: Path, name: str, **options):
    config = BenchmarkConfig(name="tpch", display_name="TPC-H", scale_factor=0.01, queries=["6"], options=options)
    return run_benchmark_lifecycle(
        config,
        DatabaseConfig(type="duckdb", name="duckdb"),
        None,
        platform_config={
            "benchmark": "tpch",
            "scale_factor": 0.01,
            "database_path": str(tmp_path / f"{name}.duckdb"),
        },
        output_root=str(tmp_path / "data"),
    )


@pytest.mark.parametrize(
    ("adapter_class", "attributes", "recorded"),
    [
        pytest.param(RedshiftAdapter, {"external_table_action": "attach"}, False, id="redshift-attach"),
        pytest.param(RedshiftAdapter, {"external_table_action": "create"}, True, id="redshift-create"),
        pytest.param(TrinoAdapter, {"staging_root": "s3://bucket/stage"}, False, id="trino"),
        pytest.param(PrestoAdapter, {"staging_root": "s3://bucket/stage"}, False, id="presto"),
    ],
)
def test_only_engines_that_read_the_local_files_record_them(
    adapter_class: type, attributes: dict, recorded: bool, tmp_path: Path
) -> None:
    source = tmp_path / "lineitem.parquet"
    pq.write_table(pa.table({"l_orderkey": [1]}), source)
    adapter = adapter_class.__new__(adapter_class)
    vars(adapter).update(table_mode="external", external_format="parquet", **attributes)
    with (
        patch.object(adapter, "_create_enhanced_schema_creation_phase", return_value=SimpleNamespace()),
        patch.object(adapter, "_create_enhanced_data_loading_phase", return_value=SimpleNamespace()),
        patch.object(adapter, "_resolve_load_source", return_value=SimpleNamespace(tables={"lineitem": [source]})),
        patch.object(adapter, "create_external_tables", return_value=({"lineitem": 1}, 0.1, None)),
        patch("benchbox.platforms.base.adapter.require_loaded_tables"),
    ):
        adapter._register_external_tables(SimpleNamespace(), object(), 0.1, tmp_path)

    assert set(adapter.collect_queried_file_layout()) == ({"lineitem"} if recorded else set())


def test_duckdb_external_parquet_records_the_scanned_footers(tmp_path: Path) -> None:
    result = _run(tmp_path, "external", table_format="parquet", table_mode="external")

    config = build_result_payload(result)["config"]
    scanned = next((tmp_path / "data").rglob("lineitem*.parquet"))
    assert config["queried_file_layout"]["lineitem"] == _footers(scanned)


def test_duckdb_external_text_is_recorded_without_moving_result_identity(tmp_path: Path) -> None:
    imported = _run(tmp_path, "native")
    external = _run(tmp_path, "external", table_mode="external")

    imported_config = build_result_payload(imported)["config"]
    external_config = build_result_payload(external)["config"]

    assert "queried_file_layout" not in imported_config
    assert external_config["queried_file_layout"]["lineitem"] == {
        "format": "tbl",
        "codec": "none",
        "row_group_size": None,
        "writer": None,
        "decimal_type": None,
    }
    assert imported.data_generation_hash is not None
    assert external.data_generation_hash == imported.data_generation_hash
    without_layout = {key: value for key, value in external_config.items() if key != "queried_file_layout"}
    with_variant = read_execution_variant({"config": external_config})
    without_variant = read_execution_variant({"config": without_layout})
    assert with_variant.comparison_key() == without_variant.comparison_key()


def test_a_reused_adapter_does_not_keep_an_earlier_external_layout(tmp_path: Path) -> None:
    benchmark = TPCH(scale_factor=0.01, output_dir=tmp_path / "data")
    benchmark.generate_data()
    adapter = DuckDBAdapter(database_path=str(tmp_path / "reused.duckdb"))
    run = {"benchmark_name": "tpch", "query_subset": ["6"]}

    adapter.table_mode = "external"
    first = adapter.run_benchmark(benchmark, **run)
    adapter.table_mode = "native"
    adapter.force_recreate = True
    second = adapter.run_benchmark(benchmark, **run)

    assert "lineitem" in build_result_payload(first)["config"]["queried_file_layout"]
    assert "queried_file_layout" not in build_result_payload(second)["config"]
