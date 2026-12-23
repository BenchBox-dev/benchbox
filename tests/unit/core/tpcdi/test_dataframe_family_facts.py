from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pyarrow as pa
import pytest

from benchbox.core.tpcdi.dataframe.common import Warehouse, conform
from benchbox.core.tpcdi.dataframe.family.runner import FamilyRun
from benchbox.core.tpcdi.etl import staging
from benchbox.core.tpcdi.etl.historical import HISTORICAL_STEPS, load_historical
from benchbox.core.tpcdi.etl.incremental import load_incremental
from benchbox.core.tpcdi.etl.ingest_spec import parse_ingest_spec
from benchbox.core.tpcdi.schema import CORE_TABLES, TPCDISchemaManager
from tests.unit.core.tpcdi import test_etl_incremental_facts as sql_facts
from tests.unit.core.tpcdi.test_dataframe_family_slice import adapter_context

duckdb = pytest.importorskip("duckdb")

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcdi]

FACT_TABLES = ("DimTrade", "FactCashBalances", "FactHoldings", "FactWatches", "FactMarketHistory")
HISTORICAL_TABLES = ("DimTrade", "FactCashBalances", "FactHoldings", "FactWatches")
HISTORICAL_SOURCES = {
    "BatchDate.txt": "2017-07-07\n",
    "Trade.txt": (
        "1|2017-07-07 01:30:00|CMPT|TMB|0|AAA|100|4.06|100|exec|4.01|1.00|1.00|50.00\n"
        "2|2017-07-07 02:00:00|CNCL|TMB|1|AAA|10|4.06|100|exec|4.00|500.00|900.00|2.00\n"
        "3|2017-07-07 02:00:00|SBMT|TMB|1|AAA|10|4.06|100|exec||||\n"
    ),
    "TradeHistory.txt": (
        "1|2017-07-07 00:59:31|SBMT\n1|2017-07-07 01:30:00|CMPT\n2|2017-07-07 01:00:00|SBMT\n"
        "2|2017-07-07 02:00:00|CNCL\n3|2017-07-07 02:00:00|SBMT\n"
    ),
    "CashTransaction.txt": (
        "100|2017-07-07 10:00:00|25.50|deposit\n100|2017-07-07 10:05:00|-10.00|withdrawal\n"
        "100|2017-07-06 09:00:00|0.10|deposit\n"
    ),
    "HoldingHistory.txt": "1|1|0|100\n1|2|100|0\n",
    "WatchHistory.txt": (
        "5|AAA|2017-07-07 11:00:00|ACTV\n6|AAA|2017-07-07 11:01:00|ACTV\n6|AAA|2017-07-07 11:02:00|CNCL\n"
    ),
}
HISTORICAL_INGEST = ("batch_date", "trade", "trade_history", "cash_transaction", "holding_history", "watch_history")
MESSAGE_KEY = ("BatchID", "MessageSource", "MessageText", "MessageType", "MessageData")


def seeded():
    connection = duckdb.connect()
    TPCDISchemaManager().create_schema(connection, "duckdb")
    sql_facts.build_batch_one(connection)
    return connection


def table_of(connection, name: str) -> pa.Table:
    return conform(connection.cursor().sql(f"SELECT * FROM {name}").to_arrow_table(), name)


def ordered(table: pa.Table) -> pa.Table:
    return table.sort_by([(name, "ascending") for name in table.column_names])


@pytest.fixture(scope="module")
def batch_two(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("facts")
    sql_facts.write_batch(
        root,
        2,
        {
            "BatchDate.txt": "2017-07-08\n",
            "Trade.txt": sql_facts.BATCH_TWO_TRADES,
            "CashTransaction.txt": sql_facts.BATCH_TWO_CASH,
            "HoldingHistory.txt": sql_facts.BATCH_TWO_HOLDINGS,
            "WatchHistory.txt": sql_facts.BATCH_TWO_WATCHES,
            "DailyMarket.txt": sql_facts.BATCH_TWO_MARKET,
        },
    )
    return root


@pytest.fixture(scope="module")
def canonical(batch_two) -> tuple[dict[str, pa.Table], list[tuple]]:
    connection = seeded()
    staging.load_batch(connection, batch_two, 2, steps=sql_facts.FACT_INGEST_STEPS, allow_third_party_extensions=False)
    load_incremental(connection, 2, steps=sql_facts.FACT_STEPS)
    tables = {name: table_of(connection, name) for name in FACT_TABLES}
    alerts = connection.execute(
        f"SELECT {', '.join(MESSAGE_KEY)} FROM DImessages WHERE MessageType = 'Alert'"
    ).fetchall()
    return tables, sorted(alerts)


@pytest.mark.parametrize("engine", ["polars", "datafusion", "pandas", "dask"])
def test_the_incremental_fact_steps_equal_the_canonical_sql(engine, batch_two, canonical):
    connection = seeded()
    emitted: list[pa.Table] = []
    warehouse = Warehouse(sink=emitted.append, tables={name: table_of(connection, name) for name in CORE_TABLES})
    run = FamilyRun(adapter_context(engine), warehouse, batch_two, lambda tables, pending: None)
    run.transforms = replace(
        run.transforms, incremental=tuple(step for step in run.transforms.incremental if step.table in FACT_TABLES)
    )
    run.incremental(2)
    expected, alerts = canonical
    for name in FACT_TABLES:
        assert ordered(warehouse.tables[name]).equals(ordered(expected[name])), name
    assert alert_rows(emitted) == alerts


def seeded_without_facts():
    connection = seeded()
    for name in (*HISTORICAL_TABLES, "FactMarketHistory"):
        connection.execute(f"DELETE FROM {name}")
    return connection


def alert_rows(emitted: list[pa.Table]) -> list[tuple]:
    return sorted(
        tuple(row[key] for key in MESSAGE_KEY)
        for table in emitted
        for row in table.to_pylist()
        if row["MessageType"] == "Alert"
    )


@pytest.fixture(scope="module")
def batch_one(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("historical_facts")
    sql_facts.write_batch(root, 1, HISTORICAL_SOURCES)
    return root


@pytest.fixture(scope="module")
def canonical_historical(batch_one) -> tuple[dict[str, pa.Table], list[tuple]]:
    connection = seeded_without_facts()
    steps = [step for step in staging.INGEST_STEPS if step.name in HISTORICAL_INGEST]
    staging.load_batch(connection, batch_one, 1, steps=steps, allow_third_party_extensions=False)
    load_historical(connection, steps=[step for step in HISTORICAL_STEPS if step.table in HISTORICAL_TABLES])
    tables = {name: table_of(connection, name) for name in HISTORICAL_TABLES}
    alerts = connection.execute(
        f"SELECT {', '.join(MESSAGE_KEY)} FROM DImessages WHERE MessageType = 'Alert'"
    ).fetchall()
    return tables, sorted(alerts)


@pytest.mark.parametrize("engine", ["polars", "datafusion", "pandas", "dask"])
def test_the_historical_fact_steps_equal_the_canonical_sql(engine, batch_one, canonical_historical):
    connection = seeded_without_facts()
    emitted: list[pa.Table] = []
    warehouse = Warehouse(sink=emitted.append, tables={name: table_of(connection, name) for name in CORE_TABLES})
    run = FamilyRun(adapter_context(engine), warehouse, batch_one, lambda tables, pending: None)
    run.transforms = replace(
        run.transforms,
        historical=tuple(step for step in run.transforms.historical if step.table in HISTORICAL_TABLES),
    )
    run.historical()
    expected, alerts = canonical_historical
    for name in HISTORICAL_TABLES:
        assert expected[name].num_rows, name
        assert ordered(warehouse.tables[name]).equals(ordered(expected[name])), name
    assert alerts
    assert alert_rows(emitted) == alerts


STATIC_STEPS = ("dim_date", "dim_time", "industry", "status_type", "tax_rate", "trade_type", "dim_broker")
STATIC_TABLES = tuple(step.table for step in staging.INGEST_STEPS if step.name in STATIC_STEPS)


def sample_value(column: str, sql_type: str, row: int) -> str:
    if column == "employeejobcode":
        return "314" if row < 3 else "1"
    if sql_type == "BOOLEAN":
        return "true" if row % 2 else "false"
    if sql_type == "DATE":
        return f"2017-07-0{row}"
    if sql_type == "TIME":
        return f"00:59:0{row}"
    if sql_type == "VARCHAR":
        return f"{column}{row}"
    if sql_type.startswith("DECIMAL"):
        return f"0.{row}5"
    return str(row)


@pytest.fixture(scope="module")
def static_batch(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("static")
    files = {"BatchDate.txt": "2017-07-07\n"}
    for step in staging.INGEST_STEPS:
        if step.name in STATIC_STEPS:
            spec = parse_ingest_spec(step.path.read_text(encoding="utf-8"))
            files[step.source] = "".join(
                spec.delimiter.join(sample_value(column, sql_type, row) for column, sql_type in spec.columns) + "\n"
                for row in (1, 2, 3)
            )
    sql_facts.write_batch(root, 1, files)
    return root


@pytest.mark.parametrize("engine", ["polars", "datafusion", "pandas", "dask"])
def test_the_static_dimensions_equal_the_canonical_sql(engine, static_batch):
    connection = duckdb.connect()
    TPCDISchemaManager().create_schema(connection, "duckdb")
    tables = {name: table_of(connection, name) for name in CORE_TABLES}
    staging.load_batch(
        connection,
        static_batch,
        1,
        steps=[step for step in staging.INGEST_STEPS if step.name in (*STATIC_STEPS, "batch_date")],
        allow_third_party_extensions=False,
    )
    warehouse = Warehouse(sink=lambda messages: None, tables=tables)
    run = FamilyRun(adapter_context(engine), warehouse, static_batch, lambda *_: None)
    run.transforms = replace(
        run.transforms,
        historical=tuple(step for step in run.transforms.historical if step.table in STATIC_TABLES),
    )
    run.historical()
    for name in STATIC_TABLES:
        expected = table_of(connection, name)
        assert expected.num_rows, name
        assert ordered(warehouse.tables[name]).equals(ordered(expected)), name
