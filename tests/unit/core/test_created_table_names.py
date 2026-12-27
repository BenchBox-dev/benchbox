from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from benchbox.core.benchmark_loader import get_core_benchmark_class
from benchbox.core.dataframe.load_validation import validate_dataframe_loaded_tables
from benchbox.core.validation.expected_tables import created_table_names, expected_table_names
from benchbox.utils.datagen_backend import BoundDatagenBackend
from benchbox.utils.datagen_manifest import DataGenerationManifest

pytestmark = [pytest.mark.unit, pytest.mark.medium]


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


@pytest.mark.parametrize("name", ["orders", '"orders"', "main.orders", '"main"."orders"', "`shop`.`main`.`orders`"])
def test_created_table_names_ignore_the_schema_prefix(name: str) -> None:
    benchmark = SimpleNamespace(get_create_tables_sql=lambda: f"CREATE TABLE IF NOT EXISTS {name} (id INT)")

    assert created_table_names(benchmark) == {"orders"}
