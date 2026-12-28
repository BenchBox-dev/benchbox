from __future__ import annotations

from datetime import datetime
from typing import Any

from benchbox.core.tpcdi.dataframe.common import table_schema
from benchbox.core.tpcdi.dataframe.family.context import FamilyContext
from benchbox.core.tpcdi.dataframe.family.steps import LATEST_ORDER, PhaseInputs, TableChange, _cents, _target

TRADE_RAW = "TradeRaw"
TRADE_HISTORY_RAW = "TradeHistoryRaw"
HOLDING_RAW = "HoldingHistoryRaw"
_TABLE = "DimTrade"
_FIELDS = {
    "Status": "status_name",
    "Type": "type_name",
    "Quantity": "quantity",
    "BidPrice": "bidprice",
    "ExecutedBy": "executedby",
    "TradePrice": "tradeprice",
    "Fee": "fee",
    "Commission": "commission",
    "Tax": "tax",
}
_TERMINAL = ["CMPT", "CNCL"]


def _alerts(ctx: FamilyContext, trades: Any, batch_id: int) -> Any:
    col, lit = ctx.col, ctx.lit
    amount_limit = _cents(col("tradeprice")) * col("quantity").cast_int64()
    now = datetime.now()
    alerts = []
    for key, label in (("commission", "T_COMM"), ("fee", "T_CHRG")):
        amount = col(key).cast_string()
        point = amount.str.position(".")
        suffix = (
            ctx.when(point == 0)
            .then(lit(".00"))
            .otherwise(ctx.when(point == amount.str.len_chars() - 1).then(lit("0")).otherwise(lit("")))
        )
        message = lit("T_ID = ").concat_str(col("t_id").cast_string(), f", {label} = ", amount, suffix)
        values = (lit(now), lit(batch_id), lit(_TABLE), lit(f"Invalid trade {key}"), lit("Alert"), message)
        alerts.append(
            trades.filter(_cents(col(key)) > amount_limit).select(
                *[
                    _target(ctx, value, "DImessages", name)
                    for name, value in zip(table_schema("DImessages").names, values, strict=True)
                ]
            )
        )
    return ctx.concat(alerts)


def _clock(ctx: FamilyContext, rows: Any, which: str, *, how: str) -> Any:
    col = ctx.col
    stamp = col(f"{which}_ts")
    date_key, time_key = f"{which}_date", f"{which}_time"
    day = ctx.get_table("DimDate").select(col("DateValue").alias(date_key), col("SK_DateID").alias(f"SK_{which}DateID"))
    clock = ctx.get_table("DimTime").select(
        col("TimeValue").cast_string().alias(time_key), col("SK_TimeID").alias(f"SK_{which}TimeID")
    )
    time = stamp.cast_string().str.slice(11).str.replace(r"\.0+$", "")
    return (
        rows.with_columns(stamp.cast_date().alias(date_key), time.alias(time_key))
        .join(day, on=date_key, how=how)
        .join(clock, on=time_key, how=how)
    )


def _lookups(ctx: FamilyContext, rows: Any) -> Any:
    col = ctx.col
    statuses = ctx.get_table("StatusType").select(col("ST_ID").alias("t_st_id"), col("ST_NAME").alias("status_name"))
    types = ctx.get_table("TradeType").select(col("TT_ID").alias("t_tt_id"), col("TT_NAME").alias("type_name"))
    return _clock(ctx, rows.join(statuses, on="t_st_id").join(types, on="t_tt_id"), "Close", how="left")


def _project(ctx: FamilyContext, rows: Any, table: str, values: dict[str, Any]) -> Any:
    return rows.select(
        *[
            _target(ctx, values[name] if name in values else ctx.col(name), table, name)
            for name in table_schema(table).names
        ]
    )


def _changed_fields(ctx: FamilyContext, batch_id: int) -> dict[str, Any]:
    return {
        **{name: ctx.col(raw) for name, raw in _FIELDS.items()},
        "CashFlag": ctx.col("t_is_cash") == 1,
        "BatchID": ctx.lit(batch_id),
    }


def _inserts(ctx: FamilyContext, rows: Any, batch_id: int, *, historical: bool) -> Any:
    col = ctx.col
    accounts = ctx.get_table("DimAccount")
    securities = ctx.get_table("DimSecurity")
    if not historical:
        accounts = accounts.filter(col("IsCurrent"))
        securities = securities.filter(col("IsCurrent"))
    account_fields = [col("AccountID").alias("t_ca_id"), col("SK_BrokerID"), col("SK_AccountID"), col("SK_CustomerID")]
    security_fields = [col("Symbol").alias("t_s_symb"), col("SK_SecurityID"), col("SK_CompanyID")]
    if historical:
        account_fields += [col("EffectiveDate").alias("account_begin"), col("EndDate").alias("account_end")]
        security_fields += [col("EffectiveDate").alias("security_begin"), col("EndDate").alias("security_end")]
    created = (
        _clock(ctx, rows, "Create", how="inner")
        .join(securities.select(*security_fields), on="t_s_symb")
        .join(accounts.select(*account_fields), on="t_ca_id")
    )
    if historical:
        day = col("Create_date")
        created = created.filter(
            (day >= col("account_begin"))
            & (day < col("account_end"))
            & (day >= col("security_begin"))
            & (day < col("security_end"))
        )
    return _project(ctx, created, _TABLE, {**_changed_fields(ctx, batch_id), "TradeID": col("t_id")})


def historical(ctx: FamilyContext, inputs: PhaseInputs) -> list[TableChange]:
    col, lit = ctx.col, ctx.lit
    raw = ctx.get_table(TRADE_RAW)
    terminal_ts = ctx.when(col("status").is_in(_TERMINAL)).then(col("th_dts")).otherwise(lit(None))
    stamps = (
        ctx.get_table(TRADE_HISTORY_RAW)
        .group_by("tradeid")
        .agg(col("th_dts").min().alias("Create_ts"), terminal_ts.max().alias("Close_ts"))
        .select(col("tradeid").alias("t_id"), "Create_ts", "Close_ts")
    )
    resolved = _lookups(ctx, raw.join(stamps, on="t_id"))
    created = _inserts(ctx, resolved, inputs.batch_id, historical=True)
    return [TableChange(_TABLE, append=created, messages=_alerts(ctx, raw, inputs.batch_id))]


def _stamps(ctx: FamilyContext, raw: Any) -> Any:
    col, lit = ctx.col, ctx.lit
    created = raw.group_by("t_id").agg(
        ctx.when(col("cdc_flag") == lit("I")).then(col("t_dts")).otherwise(lit(None)).min().alias("Create_ts")
    )
    closed = (
        raw.filter(col("t_st_id").is_in(_TERMINAL) & col("t_dts").is_not_null())
        .with_columns(ctx.ordered_row_number(LATEST_ORDER, ("t_id",)).alias("close_rank"))
        .filter(col("close_rank") == 1)
        .select("t_id", col("t_dts").alias("Close_ts"))
    )
    return created.join(closed, on="t_id", how="left")


def incremental(ctx: FamilyContext, inputs: PhaseInputs) -> list[TableChange]:
    col, lit = ctx.col, ctx.lit
    raw = ctx.get_table(TRADE_RAW)
    latest = raw.with_columns(ctx.ordered_row_number(LATEST_ORDER, ("t_id",)).alias("rank")).filter(col("rank") == 1)
    resolved = _lookups(ctx, latest.join(_stamps(ctx, raw), on="t_id"))
    stored = ctx.get_table(_TABLE)
    existing = stored.select(col("TradeID").alias("t_id"))
    created = _inserts(ctx, resolved.join(existing, on="t_id", how="anti"), inputs.batch_id, historical=False)
    fields = _changed_fields(ctx, inputs.batch_id)
    close_keys = ("SK_CloseDateID", "SK_CloseTimeID")
    changes = resolved.select(
        col("t_id").alias("trade_key"),
        lit(True).alias("updated"),
        *[expr.alias(f"new_{name}") for name, expr in fields.items()],
        *[col(name).alias(f"new_{name}") for name in close_keys],
    )
    updated = _project(
        ctx,
        stored.join(changes, left_on="TradeID", right_on="trade_key", how="left"),
        _TABLE,
        {
            **{
                name: ctx.when(col("updated").is_not_null()).then(col(f"new_{name}")).otherwise(col(name))
                for name in fields
            },
            **{name: ctx.coalesce(col(f"new_{name}"), col(name)) for name in close_keys},
        },
    )
    return [TableChange(_TABLE, replace=updated, append=created, messages=_alerts(ctx, raw, inputs.batch_id))]


def holdings(ctx: FamilyContext, inputs: PhaseInputs) -> list[TableChange]:
    col = ctx.col
    trades = ctx.get_table(_TABLE).select(
        col("TradeID").alias("hh_t_id"),
        "SK_CustomerID",
        "SK_AccountID",
        "SK_SecurityID",
        "SK_CompanyID",
        col("SK_CloseDateID").alias("SK_DateID"),
        col("SK_CloseTimeID").alias("SK_TimeID"),
        col("TradePrice").alias("CurrentPrice"),
    )
    rows = ctx.get_table(HOLDING_RAW).join(trades, on="hh_t_id")
    added = _project(
        ctx,
        rows,
        "FactHoldings",
        {
            "TradeID": col("hh_h_t_id"),
            "CurrentTradeID": col("hh_t_id"),
            "CurrentHolding": col("hh_after_qty"),
            "BatchID": ctx.lit(inputs.batch_id),
        },
    )
    return [TableChange("FactHoldings", append=added)]
