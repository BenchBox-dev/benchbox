from __future__ import annotations

from datetime import date

import pyarrow as pa
import pytest

pytest.importorskip("polars")
pytest.importorskip("duckdb")

from benchbox.core.tpcdi.dataframe.common import Warehouse, conform, empty_table
from benchbox.core.tpcdi.dataframe.family.runner import FamilyRun
from benchbox.core.tpcdi.dataframe.family.staging import (
    CUSTOMER_MGMT,
    FINWIRE,
    PROSPECT_RAW,
    SEQUENCE,
    staged_name,
)
from benchbox.core.tpcdi.dataframe.family.steps import PhaseInputs
from tests.unit.core.tpcdi import test_etl_historical as sql_historical
from tests.unit.core.tpcdi.test_dataframe_family_slice import adapter_context

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcdi]

sql_warehouse = pytest.fixture(name="sql_warehouse")(sql_historical.warehouse._get_wrapped_function())

COMPARED = ("DimCompany", "DimSecurity", "Financial", "DimCustomer", "DimAccount", "Prospect")
PREREQUISITES = ("DimDate", "Industry", "StatusType", "TaxRate", "DimBroker")


@pytest.mark.parametrize("engine", ["polars", "pandas", "dask"])
def test_the_expression_dimensions_equal_the_sql_dimensions(engine, sql_warehouse, tmp_path):
    connection, _ = sql_warehouse
    ctx = adapter_context(engine)
    tables = {
        name: conform(connection.cursor().sql(f"SELECT * FROM {name}").to_arrow_table(), name) for name in PREREQUISITES
    }
    tables.update((name, empty_table(name)) for name in COMPARED)
    for name, table in tables.items():
        ctx.register_table(name, ctx.from_arrow(table).native)
    for name, feeds in ((CUSTOMER_MGMT, "DimCustomer"), (FINWIRE, None), (PROSPECT_RAW, "Prospect")):
        raw = connection.cursor().sql(f"SELECT * FROM {name}").to_arrow_table()
        if feeds:
            raw = raw.rename_columns(
                [column if column == "batchid" else staged_name(column, feeds) for column in raw.column_names]
            )
        raw = raw.append_column(SEQUENCE, pa.array(range(raw.num_rows), type=pa.int64()))
        ctx.register_table(name, ctx.from_arrow(raw).native)
    messages = []
    run = FamilyRun(ctx, Warehouse(sink=messages.append, tables=tables), tmp_path, lambda *_: None)
    selected = tuple(step for step in run.transforms.historical if step.table in COMPARED)
    run._publish(ctx, selected, PhaseInputs(1, date(2017, 7, 7)))
    for table in COMPARED:
        expected = conform(connection.cursor().sql(f"SELECT * FROM {table}").to_arrow_table(), table)
        keys = [(name, "ascending") for name in expected.column_names]
        assert tables[table].sort_by(keys).equals(expected.sort_by(keys)), table
    alerts = sorted(
        connection.execute(
            "SELECT MessageSource, MessageText, MessageData FROM DImessages WHERE MessageType = 'Alert'"
        ).fetchall()
    )
    produced = sorted(
        (m["MessageSource"], m["MessageText"], m["MessageData"])
        for frame in messages
        for m in frame.to_pylist()
        if m["MessageType"] == "Alert"
    )
    assert produced == alerts
