from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from benchbox.base import BaseBenchmark
from benchbox.core.results.builder import BenchmarkInfoInput, ResultBuilder, RunConfigInput
from benchbox.core.results.platform_info import PlatformInfoInput
from benchbox.core.results.query_normalizer import normalize_query_result
from benchbox.core.results.schema import build_result_payload
from benchbox.platforms.base.adapter import PlatformAdapter
from benchbox.platforms.dataframe.benchmark_mixin import (
    BenchmarkExecutionMixin,
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


def _build_result(mode: str):
    builder = ResultBuilder(
        benchmark=BenchmarkInfoInput(
            name="TPC-H",
            scale_factor=1.0,
            test_type="power",
            benchmark_id="tpch",
            display_name="TPC-H",
        ),
        platform=PlatformInfoInput(
            name="DataFusion",
            platform_version="1.0.0",
            client_library_version="1.0.0",
            execution_mode=mode,
        ),
    )
    builder.set_run_config(
        RunConfigInput(
            compression_type="zstd",
            compression_level=3,
            seed=1,
            phases=["power"],
            query_subset=["1", "2"],
        )
    )

    warmup = normalize_query_result(
        {
            "query_id": "Q1",
            "execution_time_seconds": 1.0,
            "rows_returned": 10,
            "status": "SUCCESS",
            "iteration": 0,
            "stream_id": 0,
            "run_type": "warmup",
        }
    )
    measurement = normalize_query_result(
        {
            "query_id": "Q1",
            "execution_time_seconds": 0.9,
            "rows_returned": 10,
            "status": "SUCCESS",
            "iteration": 1,
            "stream_id": 1,
            "run_type": "measurement",
        }
    )
    builder.add_query_result(warmup)
    builder.add_query_result(measurement)
    return builder.build()


class ExportParitySqlBenchmark(BaseBenchmark):
    def __init__(self, output_dir: Path):
        self._name = "TPC-H"
        super().__init__(scale_factor=0.01, output_dir=output_dir)
        self.tables = {}

        self.compliance_class = "unofficial_subscale"

    def generate_data(self) -> list[Path]:
        return []

    def get_queries(self) -> dict[str, str]:
        return {"Q1": "SELECT 1"}

    def get_query(self, query_id: int | str, *, params: dict[str, Any] | None = None) -> str:
        _ = params
        normalized = str(query_id).upper()
        if normalized == "1":
            normalized = "Q1"
        return self.get_queries()[normalized]

    def get_platform_skip_queries(self, platform_name: str) -> list[str]:
        _ = platform_name
        return []


class ExportParitySqlAdapter(PlatformAdapter):
    @staticmethod
    def add_cli_arguments(parser) -> None:
        _ = parser

    @classmethod
    def from_config(cls, config: dict[str, Any]):
        return cls(**config)

    @property
    def platform_name(self) -> str:
        return "DuckDB"

    def get_target_dialect(self) -> str | None:
        return None

    def get_platform_info(self, connection=None) -> dict[str, Any]:
        _ = connection
        return {
            "platform_type": "duckdb",
            "platform_name": self.platform_name,
            "platform_version": "test-sql",
            "connection_mode": "test",
            "host": None,
            "port": None,
            "configuration": {},
            "client_library_version": "test-sql-client",
            "embedded_library_version": None,
        }

    def create_connection(self, **connection_config):
        _ = connection_config

        class _Cursor:
            def execute(self, query: str) -> None:
                _ = query

            def fetchall(self) -> list[tuple[str]]:
                return [("lineitem",)]

            def close(self) -> None:
                return None

        return SimpleNamespace(close=lambda: None, cursor=lambda: _Cursor())

    def create_schema(self, benchmark, connection) -> float:
        _ = (benchmark, connection)
        return 0.001

    def load_data(self, benchmark, connection, data_dir) -> tuple[dict[str, int], float, dict[str, Any] | None]:
        _ = (benchmark, connection, data_dir)
        return {"lineitem": 1}, 0.001, None

    def configure_for_benchmark(self, connection, benchmark_type: str) -> None:
        _ = (connection, benchmark_type)

    def execute_query(
        self,
        connection,
        query: str,
        query_id: str,
        benchmark_type: str | None = None,
        scale_factor: float | None = None,
        validate_row_count: bool = True,
        stream_id: int | None = None,
    ) -> dict[str, Any]:
        _ = (connection, query, benchmark_type, scale_factor, validate_row_count, stream_id)
        return {
            "query_id": query_id,
            "status": "SUCCESS",
            "execution_time_seconds": 0.010,
            "rows_returned": 4,
        }

    def apply_table_tunings(self, table_tuning, connection) -> None:
        _ = (table_tuning, connection)

    def generate_tuning_clause(self, table_tuning) -> str:
        _ = table_tuning
        return ""

    def apply_unified_tuning(self, unified_config, connection) -> None:
        _ = (unified_config, connection)

    def apply_platform_optimizations(self, platform_config, connection) -> None:
        _ = (platform_config, connection)

    def apply_constraint_configuration(self, primary_key_config, foreign_key_config, connection) -> None:
        _ = (primary_key_config, foreign_key_config, connection)


class ExportParityDataFrameAdapter(BenchmarkExecutionMixin):
    platform_name = "Polars"
    family = "expression"

    def create_context(self) -> SimpleNamespace:
        return SimpleNamespace()

    def load_table(
        self,
        ctx: Any,
        table_name: str,
        file_paths: list[Any],
        column_names: list[str] | None = None,
        delimiter: str | None = None,
        benchmark: Any | None = None,
        **kwargs: Any,
    ) -> int:
        _ = (ctx, table_name, file_paths, column_names, delimiter, benchmark)
        return 1

    def execute_query(
        self,
        ctx: Any,
        query: Any,
        query_id: str | None = None,
    ) -> dict[str, Any]:
        _ = (ctx, query_id)
        return {
            "query_id": query.query_id,
            "status": "SUCCESS",
            "execution_time_seconds": 0.012,
            "rows_returned": 4,
        }

    def get_platform_info(self) -> dict[str, Any]:
        return {
            "platform": self.platform_name,
            "family": self.family,
            "version": "test-df",
            "client_library_version": "test-df-client",
        }


class ExportParityBenchmark:
    name = "tpch"
    display_name = "TPC-H"
    scale_factor = 0.01

    def skip_dataframe_data_loading(self) -> bool:
        return True


def test_output_keys_match():
    sql_payload = build_result_payload(_build_result("sql"))
    df_payload = build_result_payload(_build_result("dataframe"))
    assert sql_payload.keys() == df_payload.keys()


def test_query_keys_match():
    sql_payload = build_result_payload(_build_result("sql"))
    df_payload = build_result_payload(_build_result("dataframe"))
    assert sql_payload["queries"][0].keys() == df_payload["queries"][0].keys()


def test_warmup_results_present():
    payload = build_result_payload(_build_result("sql"))
    warmup = [q for q in payload["queries"] if q.get("run_type") == "warmup"]
    assert len(warmup) > 0


def test_config_block_present():
    payload = build_result_payload(_build_result("sql"))
    assert "config" in payload
    assert payload["config"].get("compression") is not None


def test_platform_versions_present():
    payload = build_result_payload(_build_result("sql"))
    assert payload["platform"].get("version") is not None
    assert payload["platform"].get("client_version") is not None


def test_mode_is_execution_type():
    payload = build_result_payload(_build_result("dataframe"))
    assert payload.get("execution", {}).get("mode") in ("sql", "dataframe")


def test_sql_translation_metadata_is_allowed_conditional_execution_metadata():
    sql_result = _build_result("sql")
    sql_result.execution_metadata = {
        **(sql_result.execution_metadata or {}),
        "translation": {
            "status": "success",
            "strict_mode": True,
            "attempt_count": 1,
            "fallback_count": 0,
            "failed_count": 0,
        },
    }

    sql_payload = build_result_payload(sql_result)
    df_payload = build_result_payload(_build_result("dataframe"))

    assert set(sql_payload["execution"]) - set(df_payload["execution"]) == {"translation"}
    assert set(df_payload["execution"]) - set(sql_payload["execution"]) == set()
    assert sql_payload["execution"]["translation"]["status"] == "success"


def test_phases_block_complete():
    payload = build_result_payload(_build_result("sql"))
    for phase in (
        "data_generation",
        "schema_creation",
        "data_loading",
        "validation",
        "power_test",
        "throughput_test",
    ):
        assert phase in payload["phases"]
