from __future__ import annotations

from dataclasses import replace

import pytest

pytest.importorskip("polars")
pytest.importorskip("duckdb")

from benchbox.core.tpcdi.dataframe.common import Warehouse, conform
from benchbox.core.tpcdi.dataframe.family.runner import FamilyRun
from tests.unit.core.tpcdi import test_etl_incremental as sql_incremental
from tests.unit.core.tpcdi.test_dataframe_family_slice import adapter_context

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcdi]

sql_warehouse = pytest.fixture(name="sql_warehouse")(sql_incremental.warehouse._get_wrapped_function())

COMPARED = ("DimCustomer", "DimAccount", "Prospect")
PREREQUISITES = ("DimDate", "DimBroker", "StatusType", "TaxRate")


def snapshot(connection, table):
    return conform(connection.cursor().sql(f"SELECT * FROM {table}").to_arrow_table(), table)


@pytest.mark.parametrize("engine", ["polars", "pandas", "dask"])
def test_the_expression_incremental_dimensions_equal_the_sql_dimensions(engine, sql_warehouse, tmp_path):
    expected_connection, _, _ = sql_warehouse
    root = tmp_path / "before"
    root.mkdir()
    before = sql_incremental.build_warehouse(root)
    try:
        tables = {name: snapshot(before, name) for name in (*PREREQUISITES, *COMPARED)}
    finally:
        before.close()
    ctx = adapter_context(engine)
    run = FamilyRun(ctx, Warehouse(sink=lambda _: None, tables=tables), tmp_path, lambda *_: None)
    run.transforms = replace(
        run.transforms, incremental=tuple(step for step in run.transforms.incremental if step.table in COMPARED)
    )
    run.incremental(2)
    for table in COMPARED:
        expected = snapshot(expected_connection, table)
        keys = [(name, "ascending") for name in expected.column_names]
        assert tables[table].sort_by(keys).equals(expected.sort_by(keys)), table
