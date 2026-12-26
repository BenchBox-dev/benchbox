from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from benchbox.core.benchmark_loader import get_core_benchmark_class
from benchbox.core.dataframe.load_validation import validate_dataframe_loaded_tables
from benchbox.core.validation.expected_tables import created_table_names, expected_table_names
from benchbox.utils.datagen_backend import BoundDatagenBackend
from benchbox.utils.datagen_manifest import DataGenerationManifest

pytestmark = [pytest.mark.unit, pytest.mark.fast]

TABLES = [{"name": "item"}, {"name": "store"}, {"name": "dbgen_version"}]


def _benchmark(backend: str | None) -> SimpleNamespace:
    benchmark = SimpleNamespace(get_schema=lambda: TABLES)
    if backend is not None:
        benchmark.datagen_binding = BoundDatagenBackend(backend, "0.1.0" if backend == "native" else None)
    return benchmark


@pytest.mark.parametrize(
    ("benchmark_id", "tables"),
    [
        ("transaction_primitives", {"orders", "customer", "orders_stage"}),
        ("write_primitives", {"orders", "orders_stage", "lineitem_stage"}),
        ("tpcds", {"store_sales", "dbgen_version"}),
        ("clickbench", {"hits"}),
        ("joinorder", {"title", "cast_info"}),
    ],
)
def test_every_table_a_benchmark_creates_is_named(tmp_path: Path, benchmark_id: str, tables: set[str]) -> None:
    benchmark = get_core_benchmark_class(benchmark_id)(scale_factor=1.0, output_dir=tmp_path)

    assert tables <= created_table_names(benchmark)


def test_native_tpcds_does_not_expect_the_dbgen_version_table() -> None:
    assert expected_table_names(_benchmark("native")) == ["item", "store"]


@pytest.mark.parametrize("backend", ["legacy", None])
def test_legacy_tpcds_still_expects_the_dbgen_version_table(backend: str | None) -> None:
    assert expected_table_names(_benchmark(backend)) == ["item", "store", "dbgen_version"]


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


@pytest.mark.parametrize("name", ["orders", '"orders"', "main.orders", '"main"."orders"', "`shop`.`main`.`orders`"])
def test_created_table_names_ignore_the_schema_prefix(name: str) -> None:
    benchmark = SimpleNamespace(get_create_tables_sql=lambda: f"CREATE TABLE IF NOT EXISTS {name} (id INT)")

    assert created_table_names(benchmark) == {"orders"}
