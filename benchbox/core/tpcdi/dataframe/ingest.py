from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import polars as pl

from benchbox.core.tpcdi import xml_client
from benchbox.core.tpcdi.dataframe.common import OPEN_END
from benchbox.core.tpcdi.dataframe.polars_support import PolarsWarehouse, blank_to_null, conform, polars_dtype
from benchbox.core.tpcdi.etl.incremental import INCREMENTAL_INGEST_DIR
from benchbox.core.tpcdi.etl.ingest_spec import FINWIRE_PATTERN, IngestSpec, parse_ingest_spec, resolve_paths
from benchbox.core.tpcdi.etl.staging import INGEST_DIR

STATIC_TABLES = {
    "dim_date": ("DimDate", "Date.txt"),
    "dim_time": ("DimTime", "Time.txt"),
    "industry": ("Industry", "Industry.txt"),
    "status_type": ("StatusType", "StatusType.txt"),
    "tax_rate": ("TaxRate", "TaxRate.txt"),
    "trade_type": ("TradeType", "TradeType.txt"),
}
HISTORICAL_RAW = (
    ("trade", "TradeRaw", "Trade.txt"),
    ("trade_history", "TradeHistoryRaw", "TradeHistory.txt"),
    ("holding_history", "HoldingHistoryRaw", "HoldingHistory.txt"),
    ("watch_history", "WatchHistoryRaw", "WatchHistory.txt"),
    ("cash_transaction", "CashTransactionRaw", "CashTransaction.txt"),
    ("daily_market", "DailyMarketRaw", "DailyMarket.txt"),
)
INCREMENTAL_RAW = (
    ("account", "AccountRaw", "Account.txt"),
    ("trade", "TradeRaw", "Trade.txt"),
    ("cash_transaction", "CashTransactionRaw", "CashTransaction.txt"),
    ("holding_history", "HoldingHistoryRaw", "HoldingHistory.txt"),
    ("watch_history", "WatchHistoryRaw", "WatchHistory.txt"),
    ("daily_market", "DailyMarketRaw", "DailyMarket.txt"),
)
PHONE_PREFIXES = ("phone1", "phone2", "phone3")
HISTORICAL_BATCH = 1

IngestResult = tuple[str, str, int]


def batch_directory(source_dir: str | Path, batch_id: int) -> Path:
    return Path(source_dir) / f"Batch{batch_id}"


def _typed(name: str, sql_type: str) -> pl.Expr:
    column = pl.col(name)
    match sql_type.upper():
        case "VARCHAR":
            return column
        case "DATE":
            return column.str.to_date("%Y-%m-%d")
        case "TIMESTAMP":
            return column.str.to_datetime("%Y-%m-%d %H:%M:%S")
        case "TIME":
            return column.str.to_time("%H:%M:%S")
        case "BOOLEAN":
            return column.str.to_lowercase() == "true"
        case _:
            return column.cast(polars_dtype(sql_type))


def _read_spec(spec: IngestSpec, paths: list[str]) -> pl.DataFrame:
    names = [name for name, _ in spec.columns]
    frames = [
        pl.read_csv(
            path,
            separator=spec.delimiter,
            has_header=spec.header,
            new_columns=names,
            infer_schema=False,
            quote_char=spec.quote or None,
        )
        for path in paths
    ]
    raw = frames[0] if len(frames) == 1 else pl.concat(frames)
    return raw.select([_typed(name, sql_type).alias(name) for name, sql_type in spec.columns])


def read_ingest(directory: Path, name: str, source: Path) -> pl.DataFrame:
    spec = parse_ingest_spec((directory / f"{name}.sql").read_text(encoding="utf-8"))
    assert spec is not None
    return _read_spec(spec, resolve_paths(str(source)))


def _with_batch(frame: pl.DataFrame, batch_id: int) -> pl.DataFrame:
    return frame.with_columns(pl.lit(batch_id, dtype=pl.Int32).alias("batchid"))


def phone(prefix: str) -> pl.Expr:
    country, area, local, extension = (pl.col(f"{prefix}_{part}") for part in ("ctry", "area", "local", "ext"))
    return (
        pl.when(local.is_not_null())
        .then(
            pl.concat_str(
                [
                    pl.when(country.is_not_null() & area.is_not_null())
                    .then(pl.lit("+") + country + pl.lit(" "))
                    .otherwise(pl.lit("")),
                    pl.when(area.is_not_null()).then(pl.lit("(") + area + pl.lit(") ")).otherwise(pl.lit("")),
                    local,
                    extension.fill_null(""),
                ]
            )
        )
        .alias(prefix)
    )


def read_customer_mgmt(source: Path) -> pl.DataFrame:
    sql = (INGEST_DIR / "customer_mgmt.sql").read_text(encoding="utf-8")
    fields = pl.from_arrow(xml_client.parse(sql, source))
    assert isinstance(fields, pl.DataFrame)
    blanked = fields.with_columns(blank_to_null(fields.columns))
    return blanked.select(
        pl.col("customerid").cast(pl.Int64),
        pl.col("accountid").cast(pl.Int64),
        pl.col("brokerid").cast(pl.Int64),
        "taxid",
        "accountdesc",
        pl.col("taxstatus").cast(pl.Int16),
        "lastname",
        "firstname",
        "middleinitial",
        "gender",
        pl.col("tier").cast(pl.Int16),
        pl.col("dob").str.to_date("%Y-%m-%d"),
        "addressline1",
        "addressline2",
        "postalcode",
        "city",
        "stateprov",
        "country",
        *(phone(prefix) for prefix in PHONE_PREFIXES),
        "email1",
        "email2",
        "lcl_tx_id",
        "nat_tx_id",
        pl.col("actionts").str.to_datetime("%Y-%m-%dT%H:%M:%S").alias("update_ts"),
        "actiontype",
    )


MARKETING_TAGS = (
    ("HighValue+", (pl.col("networth") > 1000000) | (pl.col("income") > 200000)),
    ("Expenses+", (pl.col("numberchildren") > 3) | (pl.col("numbercreditcards") > 5)),
    ("Boomer+", pl.col("age") > 45),
    ("MoneyAlert+", (pl.col("income") < 50000) | (pl.col("creditrating") < 600) | (pl.col("networth") < 100000)),
    ("Spender+", (pl.col("numbercars") > 3) | (pl.col("numbercreditcards") > 7)),
    ("Inherited+", (pl.col("age") < 25) & (pl.col("networth") > 1000000)),
)


def read_prospect(source: Path, batch_id: int) -> pl.DataFrame:
    prospect = read_ingest(INGEST_DIR, "prospect", source)
    tags = pl.concat_str(
        [pl.when(condition).then(pl.lit(tag)).otherwise(pl.lit("")) for tag, condition in MARKETING_TAGS]
    )
    nameplate = tags.str.strip_chars_end("+")
    return _with_batch(
        prospect.with_columns(pl.when(nameplate == "").then(None).otherwise(nameplate).alias("marketingnameplate")),
        batch_id,
    )


def read_finwire(batch_dir: Path) -> pl.DataFrame:
    spec = parse_ingest_spec((INGEST_DIR / "finwire.sql").read_text(encoding="utf-8"))
    assert spec is not None
    lines = _read_spec(spec, resolve_paths(str(batch_dir / FINWIRE_PATTERN))).filter(pl.col("line").is_not_null())
    return lines.select(
        pl.col("line").str.slice(15, 3).alias("rectype"),
        pl.col("line").str.slice(0, 8).str.to_date("%Y%m%d").alias("recdate"),
        pl.col("line").str.slice(18).alias("value"),
        pl.col("line").str.slice(0, 15).str.to_datetime("%Y%m%d-%H%M%S").alias("rects"),
    )


def read_broker(source: Path, earliest_date: object) -> pl.DataFrame:
    hr = read_ingest(INGEST_DIR, "dim_broker", source).filter(pl.col("employeejobcode") == 314)
    return hr.select(
        pl.col("employeeid").alias("SK_BrokerID"),
        pl.col("employeeid").alias("BrokerID"),
        pl.col("managerid").alias("ManagerID"),
        pl.col("employeefirstname").alias("FirstName"),
        pl.col("employeelastname").alias("LastName"),
        pl.col("employeemi").alias("MiddleInitial"),
        pl.col("employeebranch").alias("Branch"),
        pl.col("employeeoffice").alias("Office"),
        pl.col("employeephone").alias("Phone"),
        pl.lit(True).alias("IsCurrent"),
        pl.lit(HISTORICAL_BATCH).alias("BatchID"),
        pl.lit(earliest_date, dtype=pl.Date).alias("EffectiveDate"),
        pl.lit(OPEN_END).alias("EndDate"),
    )


def read_incremental_customer(source: Path, batch_id: int) -> pl.DataFrame:
    frame = read_ingest(INCREMENTAL_INGEST_DIR, "customer", source)
    phones = [f"{prefix}_{part}" for prefix in PHONE_PREFIXES for part in ("ctry", "area", "local", "ext")]
    return _with_batch(frame.with_columns(*(phone(prefix) for prefix in PHONE_PREFIXES)).drop(phones), batch_id)


def _record_batch_date(wh: PolarsWarehouse, source: Path, batch_id: int) -> int:
    incoming = _with_batch(read_ingest(INGEST_DIR, "batch_date", source), batch_id)
    wh.batch_dates = pl.concat([wh.batch_dates, incoming.select(wh.batch_dates.columns)])
    return incoming.height


def historical_ingest(wh: PolarsWarehouse, raw: dict[str, pl.DataFrame], batch_dir: Path) -> Iterator[IngestResult]:
    for name, (table, filename) in STATIC_TABLES.items():
        frame = conform(read_ingest(INGEST_DIR, name, batch_dir / filename), table)
        wh.replace(table, frame)
        yield name, table, frame.height
    yield "batch_date", "BatchDate", _record_batch_date(wh, batch_dir / "BatchDate.txt", HISTORICAL_BATCH)
    earliest = wh.tables["DimDate"]["DateValue"].min()
    broker = conform(read_broker(batch_dir / "HR.csv", earliest), "DimBroker")
    wh.replace("DimBroker", broker)
    yield "dim_broker", "DimBroker", broker.height
    wh.finwire = read_finwire(batch_dir)
    yield "finwire", "FinWire", wh.finwire.height
    raw["customer_mgmt"] = read_customer_mgmt(batch_dir / "CustomerMgmt.xml")
    yield "customer_mgmt", "CustomerMgmtRaw", raw["customer_mgmt"].height
    raw["prospect"] = read_prospect(batch_dir / "Prospect.csv", HISTORICAL_BATCH)
    yield "prospect", "ProspectRaw", raw["prospect"].height
    for name, table, filename in HISTORICAL_RAW:
        raw[name] = _with_batch(read_ingest(INGEST_DIR, name, batch_dir / filename), HISTORICAL_BATCH)
        yield name, table, raw[name].height


def incremental_ingest(
    wh: PolarsWarehouse, raw: dict[str, pl.DataFrame], batch_dir: Path, batch_id: int
) -> Iterator[IngestResult]:
    yield "batch_date", "BatchDate", _record_batch_date(wh, batch_dir / "BatchDate.txt", batch_id)
    raw["prospect"] = read_prospect(batch_dir / "Prospect.csv", batch_id)
    yield "prospect", "ProspectRaw", raw["prospect"].height
    raw["customer"] = read_incremental_customer(batch_dir / "Customer.txt", batch_id)
    yield "customer", "CustomerRaw", raw["customer"].height
    for name, table, filename in INCREMENTAL_RAW:
        raw[name] = _with_batch(read_ingest(INCREMENTAL_INGEST_DIR, name, batch_dir / filename), batch_id)
        yield name, table, raw[name].height
