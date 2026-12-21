from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv

from benchbox.core.tpcdi import xml_client
from benchbox.core.tpcdi.dataframe.common import arrow_type
from benchbox.core.tpcdi.dataframe.family.context import FamilyContext
from benchbox.core.tpcdi.etl.incremental import INCREMENTAL_INGEST_DIR
from benchbox.core.tpcdi.etl.ingest_spec import parse_ingest_spec
from benchbox.core.tpcdi.etl.staging import INGEST_DIR

SEQUENCE = "_seq"
CUSTOMER_MGMT = "CustomerMgmtRaw"
ACCOUNT_RAW = "AccountRaw"
DAILY_MARKET = "DailyMarketRaw"
CUSTOMER_MGMT_COLUMNS = (
    ("customerid", "BIGINT"),
    ("accountid", "BIGINT"),
    ("brokerid", "BIGINT"),
    ("accountdesc", "VARCHAR"),
    ("taxstatus", "SMALLINT"),
    ("actiontype", "VARCHAR"),
    ("update_ts", "TIMESTAMP"),
)

IngestResult = tuple[str, str, int]


def _sequenced(table: pa.Table, batch_id: int | None) -> pa.Table:
    table = table.append_column(SEQUENCE, pa.array(range(table.num_rows), pa.int64()))
    if batch_id is not None:
        table = table.append_column("batchid", pa.array([batch_id] * table.num_rows, pa.int32()))
    return table


def read_delimited(
    directory: Path, name: str, source: Path, batch_id: int
) -> tuple[pa.Table, tuple[tuple[str, str], ...]]:
    spec = parse_ingest_spec((directory / f"{name}.sql").read_text(encoding="utf-8"))
    assert spec is not None
    names = [column for column, _ in spec.columns]
    if source.stat().st_size == 0:
        text = pa.table({column: pa.array([], pa.string()) for column in names})
    else:
        text = pacsv.read_csv(
            source,
            read_options=pacsv.ReadOptions(column_names=names),
            parse_options=pacsv.ParseOptions(delimiter=spec.delimiter, quote_char=False),
            convert_options=pacsv.ConvertOptions(
                column_types={column: pa.string() for column in names}, null_values=[""], strings_can_be_null=True
            ),
        )
    return _sequenced(text, batch_id), spec.columns


def read_customer_mgmt(source: Path) -> pa.Table:
    sql = (INGEST_DIR / "customer_mgmt.sql").read_text(encoding="utf-8")
    fields = xml_client.parse(sql, source)
    blanked = {
        name: pc.if_else(pc.equal(fields[name], ""), pa.scalar(None, pa.string()), fields[name])
        for name in ("customerid", "accountid", "brokerid", "accountdesc", "taxstatus", "actiontype", "actionts")
    }
    blanked["update_ts"] = blanked.pop("actionts")
    return _sequenced(pa.table(blanked), None)


def typed(ctx: FamilyContext, table: pa.Table, columns: Sequence[tuple[str, str]]) -> Any:
    frame = ctx.from_arrow(table)
    extras = [ctx.col(name) for name in (SEQUENCE, "batchid") if name in table.column_names]
    projected = [ctx.parse_text(ctx.col(name), arrow_type(sql_type)).alias(name) for name, sql_type in columns]
    return frame.select(*projected, *extras).native


def register_historical(ctx: FamilyContext, batch_dir: Path, batch_id: int) -> list[IngestResult]:
    management = read_customer_mgmt(batch_dir / "CustomerMgmt.xml")
    market, market_columns = read_delimited(INGEST_DIR, "daily_market", batch_dir / "DailyMarket.txt", batch_id)
    ctx.register_table(CUSTOMER_MGMT, typed(ctx, management, CUSTOMER_MGMT_COLUMNS))
    ctx.register_table(DAILY_MARKET, typed(ctx, market, market_columns))
    return [
        ("customer_mgmt", CUSTOMER_MGMT, management.num_rows),
        ("daily_market", DAILY_MARKET, market.num_rows),
    ]


def register_incremental(ctx: FamilyContext, batch_dir: Path, batch_id: int) -> list[IngestResult]:
    account, account_columns = read_delimited(INCREMENTAL_INGEST_DIR, "account", batch_dir / "Account.txt", batch_id)
    market, market_columns = read_delimited(
        INCREMENTAL_INGEST_DIR, "daily_market", batch_dir / "DailyMarket.txt", batch_id
    )
    ctx.register_table(ACCOUNT_RAW, typed(ctx, account, account_columns))
    ctx.register_table(DAILY_MARKET, typed(ctx, market, market_columns))
    return [("account", ACCOUNT_RAW, account.num_rows), ("daily_market", DAILY_MARKET, market.num_rows)]
