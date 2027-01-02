from __future__ import annotations

from pathlib import Path

import pytest

from benchbox.core.results.execution_variant import read_execution_variant
from benchbox.core.results.loader import load_result_file
from benchbox.core.results.schema import build_result_payload
from benchbox.core.runner.runner import run_benchmark_lifecycle
from benchbox.core.schemas import BenchmarkConfig, DatabaseConfig

pytest.importorskip("datafusion", reason="DataFusion not installed")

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


def _run(tmp_path: Path, **options):
    config = BenchmarkConfig(
        name="tpch",
        display_name="TPC-H",
        scale_factor=0.01,
        queries=["6"],
        options=options,
    )
    return run_benchmark_lifecycle(
        config,
        DatabaseConfig(type="datafusion", name="datafusion"),
        None,
        platform_config={
            "benchmark": "tpch",
            "scale_factor": 0.01,
            "working_dir": str(tmp_path / "working.datafusion"),
        },
        output_root=str(tmp_path / "data"),
    )


def test_datafusion_results_record_the_layout_of_the_scanned_files(tmp_path: Path) -> None:
    converted = _run(tmp_path, table_format="text")
    external = _run(tmp_path, table_mode="external", table_format="text")

    converted_config = build_result_payload(converted)["config"]
    external_config = build_result_payload(external)["config"]

    lineitem = next(tmp_path.rglob("*.datafusion/lineitem.parquet"))
    assert converted_config["queried_file_layout"]["lineitem"] == _footers(lineitem)
    assert external_config["queried_file_layout"]["lineitem"] == {
        "format": "tbl",
        "codec": "none",
        "row_group_size": None,
        "writer": None,
        "decimal_type": None,
    }
    assert "conversion_parquet_compression" not in converted.platform_info["configuration"]
    assert converted.data_generation_hash is not None
    assert external.data_generation_hash == converted.data_generation_hash
    assert (
        read_execution_variant({"config": converted_config}).comparison_key()
        == read_execution_variant(
            {"config": {key: value for key, value in converted_config.items() if key != "queried_file_layout"}}
        ).comparison_key()
    )


def test_external_parquet_records_the_footers_of_the_scanned_files(tmp_path: Path) -> None:
    result = _run(tmp_path, table_format="parquet", table_mode="external")

    recorded = build_result_payload(result)["config"]["queried_file_layout"]

    scanned = next(path for path in tmp_path.rglob("lineitem*.parquet") if ".datafusion" not in str(path))
    assert not list(tmp_path.rglob("*.datafusion/lineitem*.parquet"))
    assert recorded["lineitem"] == _footers(scanned)


def test_native_parquet_layout_survives_a_reload(tmp_path: Path) -> None:
    from benchbox.core.results.exporter import ResultExporter

    result = _run(tmp_path, table_format="parquet")
    exported = ResultExporter(output_dir=tmp_path / "exported").export_result(result, formats=["json"])["json"]

    reloaded, _ = load_result_file(exported)

    recorded = build_result_payload(reloaded)["config"]["queried_file_layout"]
    scanned = next(path for path in tmp_path.rglob("lineitem*.parquet") if ".datafusion" not in str(path))
    assert recorded["lineitem"] == _footers(scanned)
