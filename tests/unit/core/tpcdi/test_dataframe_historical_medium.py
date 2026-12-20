from __future__ import annotations

from datetime import datetime

import pytest

pl = pytest.importorskip("polars")
pytest.importorskip("duckdb")

from benchbox.core.tpcdi.dataframe import historical, ingest
from benchbox.core.tpcdi.dataframe.common import Warehouse, empty_table
from benchbox.core.tpcdi.dataframe.polars_support import PolarsWarehouse
from benchbox.core.tpcdi.schema import CORE_TABLES
from tests.unit.core.tpcdi import test_etl_historical as sql_historical
from tests.unit.core.tpcdi.test_etl_historical import ACTIONS, BATCH_FILES, FINWIRE

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcdi]

sql_warehouse = pytest.fixture(name="sql_warehouse")(sql_historical.warehouse._get_wrapped_function())

COMPARED = ("DimCompany", "DimSecurity", "Financial", "DimCustomer", "DimAccount", "Prospect")
CUSTOMER_TYPES = {
    "customerid": pl.Int64,
    "accountid": pl.Int64,
    "brokerid": pl.Int64,
    "taxstatus": pl.Int16,
    "tier": pl.Int16,
    "dob": pl.Date,
    "update_ts": pl.Datetime("us"),
}


def polars_warehouse(tmp_path):
    batch = tmp_path / "Batch1"
    assert batch.is_dir() and set(BATCH_FILES) <= {path.name for path in batch.iterdir()}
    messages = []
    wh = PolarsWarehouse(Warehouse(sink=messages.append, tables={name: empty_table(name) for name in CORE_TABLES}))
    for name, (table, _) in ingest.STATIC_TABLES.items():
        if (batch / ingest.STATIC_TABLES[name][1]).exists():
            wh.replace(
                table,
                ingest.conform(
                    ingest.read_ingest(ingest.INGEST_DIR, name, batch / ingest.STATIC_TABLES[name][1]), table
                ),
            )
    ingest._record_batch_date(wh, batch / "BatchDate.txt", 1)
    wh.replace(
        "DimBroker", ingest.conform(ingest.read_broker(batch / "HR.csv", datetime(2017, 7, 7).date()), "DimBroker")
    )
    wh.finwire = pl.DataFrame(
        [(r, d, v, datetime.fromisoformat(t)) for r, d, v, t in FINWIRE],
        schema={"rectype": pl.String, "recdate": pl.Date, "value": pl.String, "rects": pl.Datetime("us")},
        orient="row",
    )
    names = [
        "customerid",
        "accountid",
        "brokerid",
        "taxid",
        "accountdesc",
        "taxstatus",
        "lastname",
        "firstname",
        "middleinitial",
        "gender",
        "tier",
        "dob",
        "addressline1",
        "addressline2",
        "postalcode",
        "city",
        "stateprov",
        "country",
        "phone1",
        "phone2",
        "phone3",
        "email1",
        "email2",
        "lcl_tx_id",
        "nat_tx_id",
        "update_ts",
        "actiontype",
    ]
    records = [dict.fromkeys(names) | action for action in ACTIONS]
    strings = pl.DataFrame(
        [{n: None if r[n] is None else str(r[n]) for n in names} for r in records],
        schema=dict.fromkeys(names, pl.String),
    )
    management = strings.with_columns(
        [pl.col(n).cast(t) for n, t in CUSTOMER_TYPES.items() if n not in ("dob", "update_ts")]
        + [pl.col("dob").str.to_date("%Y-%m-%d"), pl.col("update_ts").str.to_datetime("%Y-%m-%d %H:%M:%S")]
    )
    raw = {
        "customer_mgmt": management,
        "prospect": ingest.read_prospect(batch / "Prospect.csv", 1),
    }
    return wh, raw, messages


def test_the_polars_dimensions_equal_the_sql_dimensions(sql_warehouse, tmp_path):
    connection, _ = sql_warehouse
    wh, raw, messages = polars_warehouse(tmp_path)
    for step in historical.HISTORICAL_STEPS:
        if step.table in COMPARED:
            step.run(wh, raw)
    for table in COMPARED:
        expected = pl.from_arrow(connection.cursor().sql(f"SELECT * FROM {table}").to_arrow_table())
        actual = wh.tables[table].select([pl.col(c).cast(expected.schema[c]) for c in expected.columns])
        key = expected.columns
        assert actual.sort(key, nulls_last=True).equals(expected.sort(key, nulls_last=True)), table
    alerts = sorted(
        (row[0], row[1], row[2])
        for row in connection.execute(
            "SELECT MessageSource, MessageText, MessageData FROM DImessages WHERE MessageType = 'Alert'"
        ).fetchall()
    )
    produced = sorted(
        (m["MessageSource"], m["MessageText"], m["MessageData"])
        for frame in messages
        for m in pl.from_arrow(frame).filter(pl.col("MessageType") == "Alert").to_dicts()
    )
    assert produced == alerts
