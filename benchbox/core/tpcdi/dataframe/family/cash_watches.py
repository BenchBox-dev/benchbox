from __future__ import annotations

from typing import Any

from benchbox.core.dataframe.window_spec import OrderKey
from benchbox.core.tpcdi.dataframe.common import table_schema
from benchbox.core.tpcdi.dataframe.family.context import FamilyContext
from benchbox.core.tpcdi.dataframe.family.steps import PhaseInputs, TableChange, _target

CASH_RAW = "CashTransactionRaw"
WATCH_RAW = "WatchHistoryRaw"
_CASH = "FactCashBalances"
_WATCHES = "FactWatches"
_WATCH_KEYS = ["SK_CustomerID", "SK_SecurityID"]
_REMOVED_DATE = "SK_DateID_DateRemoved"


def _select(ctx: FamilyContext, rows: Any, table: str, batch_id: int) -> Any:
    return rows.select(
        *[
            _target(ctx, ctx.lit(batch_id) if name == "BatchID" else ctx.col(name), table, name)
            for name in table_schema(table).names
        ]
    )


def _date(ctx: FamilyContext, source: str, output: str) -> Any:
    return ctx.get_table("DimDate").select(ctx.col("DateValue").alias(source), ctx.col("SK_DateID").alias(output))


def _batch_date(ctx: FamilyContext, inputs: PhaseInputs) -> Any:
    return ctx.get_table("DimDate").filter(ctx.col("DateValue") == ctx.lit(inputs.batch_date)).select("SK_DateID")


def _version(ctx: FamilyContext, dimension: str, alias: str, natural_key: str, output: str, *, current: bool) -> Any:
    col = ctx.col
    rows = ctx.get_table(dimension)
    key = [col(natural_key).alias(alias), col(output)]
    if current:
        return rows.filter(col("IsCurrent")).select(*key)
    return rows.select(*key, col("EffectiveDate").alias(f"{alias}_effective"), col("EndDate").alias(f"{alias}_end"))


def _in_version(ctx: FamilyContext, day: str, key: str) -> Any:
    col = ctx.col
    return (col(day) >= col(f"{key}_effective")) & (col(day) < col(f"{key}_end"))


def cash_historical(ctx: FamilyContext, inputs: PhaseInputs) -> list[TableChange]:
    col = ctx.col
    accounts = ctx.get_table("DimAccount").select(
        col("AccountID").alias("accountid"),
        "SK_CustomerID",
        "SK_AccountID",
        col("EffectiveDate").alias("accountid_effective"),
        col("EndDate").alias("accountid_end"),
    )
    rows = (
        ctx.get_table(CASH_RAW)
        .with_columns(col("ct_dts").cast_date().alias("datevalue"))
        .group_by("accountid", "datevalue")
        .agg(col("ct_amt").sum().alias("amount"))
        .with_columns(col("amount").cum_sum().over("accountid", order_by="datevalue").alias("Cash"))
        .join(_date(ctx, "datevalue", "SK_DateID"), on="datevalue")
        .join(accounts, on="accountid")
        .filter(_in_version(ctx, "datevalue", "accountid"))
    )
    return [TableChange(_CASH, append=_select(ctx, rows, _CASH, inputs.batch_id))]


def cash_incremental(ctx: FamilyContext, inputs: PhaseInputs) -> list[TableChange]:
    col = ctx.col
    daily = ctx.get_table(CASH_RAW).group_by("accountid").agg(col("ct_amt").sum().alias("amount"))
    accounts = ctx.get_table("DimAccount")
    order = (OrderKey("SK_DateID", descending=True), OrderKey("SK_AccountID"), OrderKey("BatchID", descending=True))
    prior = (
        ctx.get_table(_CASH)
        .filter(col("Cash").is_not_null())
        .join(accounts.select("SK_AccountID", col("AccountID").alias("accountid")), on="SK_AccountID")
        .join(daily.select("accountid"), on="accountid", how="semi")
        .with_columns(ctx.ordered_row_number(order, ("accountid",)).alias("rank"))
        .filter(col("rank") == 1)
        .select("accountid", col("Cash").alias("prior_cash"))
    )
    current = accounts.filter(col("IsCurrent")).select(
        col("AccountID").alias("accountid"), "SK_AccountID", "SK_CustomerID"
    )
    rows = (
        daily.join(current, on="accountid")
        .join(prior, on="accountid", how="left")
        .join(_batch_date(ctx, inputs), how="cross")
        .with_columns((ctx.coalesce(col("prior_cash"), ctx.lit(0)) + col("amount")).alias("Cash"))
    )
    return [TableChange(_CASH, append=_select(ctx, rows, _CASH, inputs.batch_id))]


def _watch_changes(ctx: FamilyContext) -> Any:
    col, lit = ctx.col, ctx.lit
    raw = ctx.get_table(WATCH_RAW)
    placed = ctx.when(col("w_action") == lit("ACTV")).then(col("w_dts")).otherwise(lit(None))
    removed = ctx.when(col("w_action") == lit("CNCL")).then(col("w_dts")).otherwise(lit(None))
    return raw.group_by("w_c_id", "w_s_symb").agg(
        placed.min().cast_date().alias("dateplaced"), removed.max().cast_date().alias("dateremoved")
    )


def _watch_versions(ctx: FamilyContext, *, current: bool) -> tuple[Any, Any]:
    return (
        _version(ctx, "DimCustomer", "w_c_id", "CustomerID", "SK_CustomerID", current=current),
        _version(ctx, "DimSecurity", "w_s_symb", "Symbol", "SK_SecurityID", current=current),
    )


def _watch_inserts(ctx: FamilyContext, inputs: PhaseInputs, changes: Any, *, current: bool) -> Any:
    customers, securities = _watch_versions(ctx, current=current)
    rows = (
        changes.join(_date(ctx, "dateplaced", "SK_DateID_DatePlaced"), on="dateplaced")
        .join(_date(ctx, "dateremoved", _REMOVED_DATE), on="dateremoved", how="left")
        .join(customers, on="w_c_id")
        .join(securities, on="w_s_symb")
    )
    if not current:
        rows = rows.filter(_in_version(ctx, "dateplaced", "w_c_id") & _in_version(ctx, "dateplaced", "w_s_symb"))
    return _select(ctx, rows, _WATCHES, inputs.batch_id)


def watches_historical(ctx: FamilyContext, inputs: PhaseInputs) -> list[TableChange]:
    inserted = _watch_inserts(ctx, inputs, _watch_changes(ctx), current=False)
    return [TableChange(_WATCHES, append=inserted)]


def watches_incremental(ctx: FamilyContext, inputs: PhaseInputs) -> list[TableChange]:
    col = ctx.col
    changes = _watch_changes(ctx)
    inserted = _watch_inserts(ctx, inputs, changes, current=True)
    customers, securities = _watch_versions(ctx, current=False)
    removed = (
        changes.filter(col("dateplaced").is_null())
        .join(_date(ctx, "dateremoved", "removed_id"), on="dateremoved")
        .join(customers, on="w_c_id")
        .join(securities, on="w_s_symb")
        .select(*_WATCH_KEYS, "removed_id")
        .unique()
    )
    due = col(_REMOVED_DATE).is_null() & col("removed_id").is_not_null()
    updates = {
        _REMOVED_DATE: ctx.when(due).then(col("removed_id")).otherwise(col(_REMOVED_DATE)),
        "BatchID": ctx.when(due).then(ctx.lit(inputs.batch_id)).otherwise(col("BatchID")),
    }
    revised = (
        ctx.get_table(_WATCHES)
        .join(removed, on=_WATCH_KEYS, how="left")
        .select(
            *[
                _target(ctx, updates[name] if name in updates else col(name), _WATCHES, name)
                for name in table_schema(_WATCHES).names
            ]
        )
    )
    return [TableChange(_WATCHES, replace=revised, append=inserted)]
