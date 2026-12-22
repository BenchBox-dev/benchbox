from __future__ import annotations

import pytest

pl = pytest.importorskip("polars")
pytest.importorskip("duckdb")

from benchbox.core.tpcdi.dataframe import incremental, ingest
from benchbox.core.tpcdi.dataframe.common import Warehouse
from benchbox.core.tpcdi.dataframe.polars_support import PolarsWarehouse, conform
from benchbox.core.tpcdi.etl.incremental import INCREMENTAL_INGEST_DIR
from benchbox.core.tpcdi.schema import CORE_TABLES
from tests.unit.core.tpcdi import test_etl_incremental as sql_incremental

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcdi]

sql_warehouse = pytest.fixture(name="sql_warehouse")(sql_incremental.warehouse._get_wrapped_function())

STEPS = ("dim_customer", "dim_account", "prospect")
COMPARED = ("DimCustomer", "DimAccount", "Prospect")


def snapshot(connection, table):
    return conform(pl.from_arrow(connection.cursor().sql(f"SELECT * FROM {table}").to_arrow_table()), table)


def test_the_polars_incremental_dimensions_equal_the_sql_dimensions(sql_warehouse, tmp_path):
    expected_connection, _, _ = sql_warehouse
    root = tmp_path / "before"
    root.mkdir()
    before = sql_incremental.build_warehouse(root)
    messages = []
    wh = PolarsWarehouse(
        Warehouse(
            sink=messages.append,
            tables={name: snapshot(before, name).to_arrow() for name in CORE_TABLES if name != "DImessages"},
        )
    )
    wh.batch_dates = pl.DataFrame({"batchdate": [wh.tables["DimDate"]["DateValue"].min()], "batchid": [1]}).cast(
        wh.batch_dates.schema
    )
    batch = tmp_path / "Batch2"
    wh.batch_dates = pl.concat(
        [
            wh.batch_dates,
            ingest._with_batch(ingest.read_ingest(ingest.INGEST_DIR, "batch_date", batch / "BatchDate.txt"), 2).select(
                wh.batch_dates.columns
            ),
        ]
    )
    raw = {
        "customer": ingest.read_incremental_customer(batch / "Customer.txt", 2),
        "account": ingest._with_batch(ingest.read_ingest(INCREMENTAL_INGEST_DIR, "account", batch / "Account.txt"), 2),
        "prospect": ingest.read_prospect(batch / "Prospect.csv", 2),
    }
    for step in incremental.INCREMENTAL_STEPS:
        if step.name in STEPS:
            step.run(wh, raw, 2)
    for table in COMPARED:
        expected = snapshot(expected_connection, table)
        actual = wh.tables[table].select(expected.columns)
        key = expected.columns
        assert actual.sort(key, nulls_last=True).equals(expected.sort(key, nulls_last=True)), table
