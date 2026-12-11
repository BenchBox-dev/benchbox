# Copyright 2026 Joe Harris / BenchBox Project

# This implementation is derived from TPC Benchmark™ H (TPC-H) - Copyright © Transaction Processing Performance Council

# Licensed under the MIT License. See LICENSE file in the project root for details.

from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional, Union

from benchbox.base import BaseBenchmark, GeneratorOutputDirMixin
from benchbox.core.benchmark_mixins import DataGenerationMixin
from benchbox.core.query_catalog_base import TranslatableQueryMixin
from benchbox.core.query_utils import get_queries_with_translation
from benchbox.core.simple_benchmark_mixin import SimpleBenchmarkMixin
from benchbox.core.ssb.generator import SSBDataGenerator
from benchbox.core.ssb.queries import SSBQueryManager
from benchbox.core.ssb.schema import TABLES, get_all_create_table_sql
from benchbox.core.utils.tuning import extract_constraint_flags
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.datagen_backend import BoundDatagenBackend, resolve_bound_backend
from benchbox.utils.native_datagen import bind_default_datagen_backend

if TYPE_CHECKING:
    from benchbox.core.tuning.interface import UnifiedTuningConfiguration


class SSBBenchmark(
    GeneratorOutputDirMixin, TranslatableQueryMixin, SimpleBenchmarkMixin, DataGenerationMixin, BaseBenchmark
):
    _benchmark_label = "Star Schema Benchmark"
    _table_load_order = ["date", "customer", "supplier", "part", "lineorder"]

    def __init__(
        self,
        scale_factor: float = 1.0,
        output_dir: Optional[Union[str, Path]] = None,
        **config: Any,
    ):

        config = dict(config)
        quiet = config.pop("quiet", False)

        super().__init__(scale_factor, output_dir=output_dir, quiet=quiet, **config)

        self._name = "Star Schema Benchmark"
        self._version = "1.0"
        self._description = "Star Schema Benchmark (SSB) - A simplified OLAP benchmark based on TPC-H"

        self.query_manager: SSBQueryManager = SSBQueryManager()

        self.data_generator = SSBDataGenerator(
            scale_factor=scale_factor,
            output_dir=self.output_dir,
            verbose=self.verbose_level if hasattr(self, "verbose_level") else 0,
            quiet=quiet,
            compress_data=config.get("compress_data", False),
            compression_type=config.get("compression_type", "zstd"),
            compression_level=config.get("compression_level"),
            data_organization=config.get("data_organization"),
        )

        self.tables = {}
        bind_default_datagen_backend(self, "ssb")

    def generate_data(self, tables: Optional[list[str]] = None, output_format: str = "csv") -> dict[str, Any]:
        generated = super().generate_data(tables, output_format)
        requested = resolve_bound_backend(self.data_generator)
        if requested.is_default:
            self.datagen_binding = requested if len(generated) == len(TABLES) else BoundDatagenBackend("legacy")
        return generated

    def _get_table_schema(self) -> dict[str, dict]:

        return TABLES

    def get_query(self, query_id: Union[int, str], *, params: Optional[dict[str, Any]] = None) -> str:

        return self.query_manager.get_query(str(query_id), params)

    def get_queries(self, dialect: Optional[str] = None) -> dict[str, str]:

        return get_queries_with_translation(self.query_manager, dialect, self.translate_query_text)

    def get_all_queries(self) -> dict[str, str]:

        return self.query_manager.get_all_queries()

    def execute_query(
        self,
        query_id: Union[int, str],
        connection: Any,
        params: Optional[dict[str, Any]] = None,
    ) -> Any:

        sql = self.get_query(query_id, params=params)

        if hasattr(connection, "execute"):
            cursor = connection.execute(sql)
            return cursor.fetchall()
        elif hasattr(connection, "cursor"):
            cursor = connection.cursor()
            cursor.execute(sql)
            return cursor.fetchall()
        else:
            raise ValueError("Unsupported connection type")

    def get_schema(self, dialect: str = "standard") -> dict[str, dict]:

        return TABLES

    def get_table_loading_order(self, available_tables: list[str]) -> list[str]:

        from benchbox.core.ssb.schema import get_table_loading_order as _schema_table_loading_order

        full_order = _schema_table_loading_order()
        available_set = set(available_tables)

        ordered_tables = [t for t in full_order if t in available_set]
        remaining_tables = [t for t in available_tables if t not in ordered_tables]
        ordered_tables.extend(remaining_tables)

        return ordered_tables

    def get_create_tables_sql(
        self,
        dialect: str = "standard",
        tuning_config: Optional["UnifiedTuningConfiguration"] = None,
    ) -> str:

        enable_primary_keys, enable_foreign_keys = extract_constraint_flags(tuning_config)
        return get_all_create_table_sql(
            dialect=dialect,
            enable_primary_keys=enable_primary_keys,
            enable_foreign_keys=enable_foreign_keys,
        )

    def run_benchmark(
        self, connection: Any, queries: Optional[list[str]] = None, iterations: int = 1
    ) -> dict[str, Any]:

        if queries is None:
            queries = list(self.query_manager.get_all_queries().keys())

        results = {
            "benchmark": "Star Schema Benchmark",
            "scale_factor": self.scale_factor,
            "iterations": iterations,
            "query_results": [],
        }

        for query_id in queries:
            query_iterations = []
            min_time = float("inf")
            max_time = 0
            total_successful_time = 0
            successful_count = 0
            total_rows = 0
            last_error = None

            for i in range(iterations):
                start_time = mono_time()
                try:
                    result = self.execute_query(query_id, connection)
                    execution_time = elapsed_seconds(start_time)
                    rows_returned = len(result) if result else 0

                    query_iterations.append(
                        {
                            "iteration": i + 1,
                            "time": execution_time,
                            "rows": rows_returned,
                            "success": True,
                        }
                    )

                    min_time = min(min_time, execution_time)
                    max_time = max(max_time, execution_time)
                    total_successful_time += execution_time
                    successful_count += 1
                    total_rows += rows_returned

                except Exception as e:
                    query_iterations.append(
                        {
                            "iteration": i + 1,
                            "time": 0,
                            "error": str(e),
                            "success": False,
                        }
                    )
                    last_error = str(e)

            avg_time = total_successful_time / successful_count if successful_count > 0 else 0
            avg_rows = total_rows // successful_count if successful_count > 0 else 0

            query_result = {
                "query_id": query_id,
                "execution_time_seconds": avg_time,
                "success": successful_count > 0,
                "rows_returned": avg_rows,
                "iterations": query_iterations,
                "min_time": min_time if min_time != float("inf") else 0,
                "max_time": max_time,
                "sql_text": self.get_query(query_id),
            }

            if last_error:
                query_result["error"] = last_error

            results["query_results"].append(query_result)

        return results

    def get_csv_loading_config(self, table_name: str) -> list[str]:

        return [
            "delim='|'",
            "header=false",
            "nullstr=''",
            "ignore_errors=false",
            "auto_detect=true",
        ]
