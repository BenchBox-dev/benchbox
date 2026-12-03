from __future__ import annotations

from types import SimpleNamespace

import pytest

from benchbox.core.dataframe.load_validation import validate_dataframe_loaded_tables
from benchbox.core.validation.expected_tables import expected_table_names
from benchbox.utils.datagen_backend import BoundDatagenBackend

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


def test_loaded_table_validation_passes_a_native_run_without_dbgen_version() -> None:
    loaded = {"item": 5, "store": 1}
    assert validate_dataframe_loaded_tables(loaded, {}, _benchmark("native")).status == "PASSED"
    summary = validate_dataframe_loaded_tables(loaded, {}, _benchmark("legacy"))
    assert summary.status == "FAILED"
    assert summary.details["missing_tables"] == ["dbgen_version"]
