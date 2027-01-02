from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest

from benchbox.core.benchmark_loader import get_core_benchmark_class
from benchbox.core.dataframe.load_validation import validate_dataframe_loaded_tables
from benchbox.core.validation.expected_tables import created_table_names, expected_table_names
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.utils.datagen_backend import BoundDatagenBackend
from benchbox.utils.datagen_manifest import DataGenerationManifest

pytestmark = [pytest.mark.unit, pytest.mark.fast]

TABLES = [{"name": "item"}, {"name": "store"}, {"name": "dbgen_version"}]


def _benchmark(backend: str | None) -> SimpleNamespace:
    benchmark = SimpleNamespace(get_schema=lambda: TABLES)
    if backend is not None:
        benchmark.datagen_binding = BoundDatagenBackend(backend, "0.1.0" if backend == "native" else None)
    return benchmark


def test_native_tpcds_does_not_expect_the_dbgen_version_table() -> None:
    assert expected_table_names(_benchmark("native")) == ["item", "store"]


@pytest.mark.parametrize("backend", ["legacy", None])
def test_legacy_tpcds_still_expects_the_dbgen_version_table(backend: str | None) -> None:
    assert expected_table_names(_benchmark(backend)) == ["item", "store", "dbgen_version"]


@pytest.mark.parametrize(("backend", "status"), [("native", "PASSED"), ("legacy", "FAILED")])
def test_a_reused_database_may_hold_an_empty_dbgen_version_only_for_native_data(backend: str, status: str) -> None:
    benchmark = _benchmark(backend)
    benchmark.get_schema = lambda: {table["name"]: table for table in TABLES}
    with duckdb.connect() as connection:
        for table in TABLES:
            connection.execute(f"CREATE TABLE {table['name']} (value INTEGER)")
        connection.execute("INSERT INTO item VALUES (1)")
        connection.execute("INSERT INTO store VALUES (1)")
        adapter = DuckDBAdapter()

        table_stats = adapter._setup_reused_database_phases(benchmark, connection)[3]

    assert adapter._validate_table_row_counts(benchmark, table_stats)[0] == status
    assert adapter._validate_table_row_counts(benchmark, {**table_stats, "store": 0})[0] == "FAILED"


def test_loaded_table_validation_passes_a_native_run_without_dbgen_version() -> None:
    loaded = {"item": 5, "store": 1}
    assert validate_dataframe_loaded_tables(loaded, {}, _benchmark("native")).status == "PASSED"
    summary = validate_dataframe_loaded_tables(loaded, {}, _benchmark("legacy"))
    assert summary.status == "FAILED"
    assert summary.details["missing_tables"] == ["dbgen_version"]


@pytest.mark.parametrize(
    ("binding", "recorded", "expected"),
    [
        ("legacy", "native", ["item", "store"]),
        ("native", None, ["item", "store", "dbgen_version"]),
    ],
)
def test_the_data_manifest_decides_over_the_bound_backend(
    tmp_path: Path, binding: str, recorded: str | None, expected: list[str]
) -> None:
    DataGenerationManifest(
        output_dir=tmp_path,
        benchmark="tpcds",
        scale_factor=1.0,
        parallel=1,
        generator_backend=recorded,
        generator_backend_version="0.1.0" if recorded else None,
    ).write()
    benchmark = _benchmark(binding)
    benchmark.output_dir = tmp_path

    assert expected_table_names(benchmark) == expected
