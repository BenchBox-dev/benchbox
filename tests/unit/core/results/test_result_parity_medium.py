from __future__ import annotations

import io
import json
from typing import Any

import pytest
from rich.console import Console

from benchbox.core.results.exporter import ResultExporter
from benchbox.core.results.schema_policy import CURRENT_SCHEMA_VERSION
from benchbox.core.schemas import BenchmarkConfig
from benchbox.platforms.dataframe.benchmark_mixin import (
    DataFramePhases,
    DataFrameRunOptions,
)
from tests.unit.core.results.test_result_parity import (
    ExportParityBenchmark,
    ExportParityDataFrameAdapter,
    ExportParitySqlAdapter,
    ExportParitySqlBenchmark,
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


def _export_payload(tmp_path, result, filename: str) -> dict[str, Any]:
    result.output_filename = filename
    exporter = ResultExporter(
        output_dir=tmp_path,
        anonymize=False,
        console=Console(file=io.StringIO()),
    )
    exported = exporter.export_result(result, formats=["json"])

    assert "json" in exported
    return json.loads(exported["json"].read_text(encoding="utf-8"))


def _build_sql_export_parity_result(tmp_path):
    data_dir = tmp_path / "sql-data"
    data_dir.mkdir()
    (data_dir / "lineitem.tbl").write_text("1|", encoding="utf-8")

    result = ExportParitySqlAdapter().run_benchmark(
        ExportParitySqlBenchmark(data_dir),
        benchmark_name="tpch",
        query_subset=["Q1"],
        compression_type="zstd",
        compression_level=3,
        seed=7,
        phases=["load", "power"],
    )
    result.execution_id = "sql-export-parity"
    return result


def _build_dataframe_export_parity_result():
    adapter = ExportParityDataFrameAdapter()
    benchmark = ExportParityBenchmark()
    config = BenchmarkConfig(
        name="tpch",
        display_name="TPC-H",
        scale_factor=0.01,
        queries=["Q1"],
        options={
            "compression_type": "zstd",
            "compression_level": 3,
            "seed": 7,
            "phases": ["load", "power"],
            "power_warmup_iterations": 0,
            "power_iterations": 1,
        },
    )

    result = adapter.run_benchmark(
        benchmark,
        benchmark_config=config,
        phases=DataFramePhases(load=True, execute=True),
        options=DataFrameRunOptions(ignore_memory_warnings=True, prefer_parquet=False),
    )
    result.execution_id = "df-export-parity"
    return result


def test_exported_sql_and_dataframe_bundles_share_cross_mode_contract(tmp_path):
    sql_payload = _export_payload(tmp_path, _build_sql_export_parity_result(tmp_path), "sql-export-parity")
    df_payload = _export_payload(tmp_path, _build_dataframe_export_parity_result(), "df-export-parity")

    required_top_level = {
        "result_schema_version",
        "run",
        "benchmark",
        "platform",
        "config",
        "summary",
        "phases",
        "queries",
        "execution",
        "export",
    }
    assert required_top_level.issubset(sql_payload)
    assert required_top_level.issubset(df_payload)
    assert set(sql_payload) - set(df_payload) <= {"tables", "validation"}
    assert set(df_payload) - set(sql_payload) <= {"tables", "validation"}
    assert sql_payload["result_schema_version"] == df_payload["result_schema_version"]
    assert sql_payload["version"] == CURRENT_SCHEMA_VERSION
    assert df_payload["version"] == CURRENT_SCHEMA_VERSION
    assert sql_payload["benchmark"] == df_payload["benchmark"]

    assert sql_payload["config"]["compression"] == df_payload["config"]["compression"]
    assert sql_payload["config"]["seed"] == df_payload["config"]["seed"] == 7
    assert sql_payload["config"]["phases"] == df_payload["config"]["phases"] == ["load", "power"]
    assert sql_payload["config"]["query_subset"] == df_payload["config"]["query_subset"] == ["Q1"]

    expected_phases = {
        "data_generation",
        "schema_creation",
        "data_loading",
        "validation",
        "power_test",
        "throughput_test",
    }
    assert expected_phases.issubset(sql_payload["phases"])
    assert expected_phases.issubset(df_payload["phases"])
    assert sql_payload["phases"]["data_loading"]["status"] in {"COMPLETED", "SUCCESS"}
    assert df_payload["phases"]["data_loading"]["status"] == "SKIPPED"
    assert sql_payload["phases"]["power_test"]["status"] == "COMPLETED"
    assert df_payload["phases"]["power_test"]["status"] == "COMPLETED"

    assert [query["id"] for query in sql_payload["queries"]] == [query["id"] for query in df_payload["queries"]]
    assert sql_payload["queries"][0]["rows"] == df_payload["queries"][0]["rows"] == 4
    assert sql_payload["summary"]["validation"] == "not_validated"
    assert df_payload["summary"]["validation"] == "passed"
    assert df_payload["queries"][0]["row_count_validation"]["status"] == "PASSED"
    assert sql_payload.get("errors", []) == df_payload.get("errors", []) == []

    assert set(sql_payload["execution"]) == set(df_payload["execution"]) == {"mode", "config_capture", "benchbox_build"}
    assert sql_payload["execution"]["mode"] == "sql"
    assert df_payload["execution"]["mode"] == "dataframe"

    for payload in (sql_payload, df_payload):
        assert isinstance(payload["run"]["total_duration_ms"], (int, float))
        assert isinstance(payload["run"]["query_time_ms"], (int, float))
        assert isinstance(payload["queries"][0]["ms"], (int, float))
