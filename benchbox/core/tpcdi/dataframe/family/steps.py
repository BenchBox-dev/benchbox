from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import pyarrow as pa

from benchbox.core.dataframe.window_spec import CalendarAggregate, OrderKey
from benchbox.core.tpcdi.dataframe.common import (
    ACTIVE_STATUS,
    EPOCH_1800,
    INACTIVE_STATUS,
    INITIALIZATION_BATCH,
    OPEN_END,
    table_schema,
)
from benchbox.core.tpcdi.dataframe.family.context import FamilyContext
from benchbox.core.tpcdi.dataframe.family.staging import ACCOUNT_RAW, CUSTOMER_MGMT, DAILY_MARKET, SEQUENCE

HISTORICAL_BATCH = INITIALIZATION_BATCH + 1
ACCOUNT_ACTIONS = ["NEW", "ADDACCT", "UPDACCT", "CLOSEACCT"]
ACCOUNT_FILL = ("accountdesc", "taxstatus", "brokerid")
HISTORY_ORDER = (OrderKey("update_ts"), OrderKey(SEQUENCE))
LATEST_ORDER = (OrderKey("cdc_dsn", descending=True), OrderKey(SEQUENCE))
FIFTY_TWO_WEEK_SCALE = 100_000_000
FIFTY_TWO_WEEK_MONTHS = 12
CENT = Decimal("0.01")


@dataclass(frozen=True)
class PhaseInputs:
    batch_id: int
    batch_date: date


@dataclass(frozen=True)
class TableChange:
    table: str
    replace: Any | None = None
    append: Any | None = None
    messages: Any | None = None


@dataclass(frozen=True)
class FamilyStep:
    name: str
    table: str
    reads: tuple[str, ...]
    run: Callable[[FamilyContext, PhaseInputs], list[TableChange]]


def _target(ctx: FamilyContext, expr: Any, table: str, column: str) -> Any:
    return ctx.cast_arrow_type(expr, table_schema(table).field(column).type).alias(column)


def _ymd(date_expr: Any) -> Any:
    return (
        date_expr.dt.year().cast_int64() * 10000
        + date_expr.dt.month().cast_int64() * 100
        + date_expr.dt.day().cast_int64()
    )


def _surrogate_key(effective: Any, identifier: Any) -> Any:
    return _ymd(effective).cast_string().concat_str(identifier.cast_string()).cast_int64()


def _greatest(ctx: FamilyContext, left: str, right: str) -> Any:
    return ctx.when(ctx.col(left) >= ctx.col(right)).then(ctx.col(left)).otherwise(ctx.col(right))


def _least(ctx: FamilyContext, left: str, right: str) -> Any:
    return ctx.when(ctx.col(left) <= ctx.col(right)).then(ctx.col(left)).otherwise(ctx.col(right))


def _statuses(ctx: FamilyContext) -> tuple[Any, Any]:
    names = ctx.get_table("StatusType").select(
        ctx.col("ST_ID").alias("status_key"), ctx.col("ST_NAME").alias("status_name")
    )
    inactive = names.filter(ctx.col("status_key") == ctx.lit(INACTIVE_STATUS)).select(
        ctx.col("status_name").alias("inactive_name")
    )
    return names, inactive


def dim_account_history(ctx: FamilyContext, inputs: PhaseInputs) -> list[TableChange]:
    col, lit = ctx.col, ctx.lit
    names, inactive = _statuses(ctx)
    versions = (
        ctx.get_table(CUSTOMER_MGMT)
        .filter(col("actiontype").is_in(ACCOUNT_ACTIONS))
        .select(
            col("accountid"),
            col("customerid"),
            col("actiontype"),
            col("update_ts"),
            col(SEQUENCE),
            *[col(name) for name in ACCOUNT_FILL],
        )
        .with_columns(
            *[ctx.ordered_last_non_null(name, HISTORY_ORDER, ["accountid"]).alias(name) for name in ACCOUNT_FILL],
            ctx.when(col("actiontype") == lit("CLOSEACCT"))
            .then(lit(INACTIVE_STATUS))
            .otherwise(lit(ACTIVE_STATUS))
            .alias("status_id"),
            col("update_ts").cast_date().alias("effectivedate"),
        )
        .with_columns(
            ctx.coalesce(ctx.ordered_lead("effectivedate", HISTORY_ORDER, ["accountid"]), lit(OPEN_END)).alias(
                "enddate"
            )
        )
        .filter(col("effectivedate") < col("enddate"))
    )
    customers = ctx.get_table("DimCustomer").select(
        col("CustomerID").alias("customer_key"),
        col("SK_CustomerID").alias("sk_customerid"),
        col("Status").alias("customer_status"),
        col("EffectiveDate").alias("customer_effective"),
        col("EndDate").alias("customer_end"),
    )
    brokers = ctx.get_table("DimBroker").select(
        col("BrokerID").alias("broker_key"), col("SK_BrokerID").alias("sk_brokerid")
    )
    split = (
        versions.join(customers, left_on="customerid", right_on="customer_key")
        .filter((col("customer_effective") < col("enddate")) & (col("customer_end") > col("effectivedate")))
        .join(inactive, how="cross")
        .with_columns(
            ctx.when(col("customer_status") == col("inactive_name"))
            .then(lit(INACTIVE_STATUS))
            .otherwise(col("status_id"))
            .alias("status_id"),
            _greatest(ctx, "effectivedate", "customer_effective").alias("split_effective"),
            _least(ctx, "enddate", "customer_end").alias("split_end"),
        )
        .join(brokers, left_on="brokerid", right_on="broker_key")
        .join(names, left_on="status_id", right_on="status_key")
        .filter(col("split_effective") < col("split_end"))
    )
    rows = split.select(
        _surrogate_key(col("split_effective"), col("accountid")).alias("SK_AccountID"),
        col("accountid").alias("AccountID"),
        col("sk_brokerid").alias("SK_BrokerID"),
        col("sk_customerid").alias("SK_CustomerID"),
        col("status_name").alias("Status"),
        col("accountdesc").alias("AccountDesc"),
        col("taxstatus").alias("TaxStatus"),
        (col("split_end") == lit(OPEN_END)).alias("IsCurrent"),
        lit(HISTORICAL_BATCH).alias("BatchID"),
        col("split_effective").alias("EffectiveDate"),
        col("split_end").alias("EndDate"),
    )
    return [TableChange("DimAccount", append=rows)]


def _latest_account_changes(ctx: FamilyContext, batch_id: int) -> Any:
    col, lit = ctx.col, ctx.lit
    return (
        ctx.get_table(ACCOUNT_RAW)
        .filter(col("batchid") == lit(batch_id))
        .with_columns(ctx.ordered_row_number(LATEST_ORDER, ["accountid"]).alias("change_rank"))
        .filter(col("change_rank") == lit(1))
    )


def _customer_moves(ctx: FamilyContext, inputs: PhaseInputs) -> Any:
    col, lit = ctx.col, ctx.lit
    customers = ctx.get_table("DimCustomer")
    return (
        customers.filter(col("IsCurrent") & (col("BatchID") == lit(inputs.batch_id)))
        .select(col("CustomerID").alias("move_customerid"), col("SK_CustomerID").alias("new_sk"))
        .join(
            customers.filter(~col("IsCurrent") & (col("EndDate") == lit(inputs.batch_date))).select(
                col("CustomerID").alias("prior_customerid"),
                col("SK_CustomerID").alias("old_sk"),
                col("Status").alias("old_status"),
            ),
            left_on="move_customerid",
            right_on="prior_customerid",
        )
    )


def _updated_accounts(ctx: FamilyContext, latest: Any) -> Any:
    col = ctx.col
    names, _ = _statuses(ctx)
    brokers = (
        ctx.get_table("DimBroker")
        .filter(col("IsCurrent"))
        .select(col("BrokerID").alias("broker_key"), col("SK_BrokerID").alias("current_broker"))
    )
    current_customers = (
        ctx.get_table("DimCustomer")
        .filter(col("IsCurrent"))
        .select(col("CustomerID").alias("customer_key"), col("SK_CustomerID").alias("current_customer"))
    )
    return (
        latest.join(brokers, left_on="brokerid", right_on="broker_key")
        .join(current_customers, left_on="customerid", right_on="customer_key")
        .join(names, left_on="status", right_on="status_key")
        .select(
            col("accountid"),
            col("current_broker").alias("sk_brokerid"),
            col("current_customer").alias("sk_customerid"),
            col("status_name").alias("status"),
            col("accountdesc"),
            _target(ctx, col("taxstatus"), "DimAccount", "TaxStatus").alias("taxstatus"),
        )
    )


def _cascaded_accounts(ctx: FamilyContext, latest: Any, moves: Any) -> Any:
    col = ctx.col
    return (
        ctx.get_table("DimAccount")
        .filter(col("IsCurrent"))
        .join(
            latest.select(col("accountid").alias("latest_accountid")),
            left_on="AccountID",
            right_on="latest_accountid",
            how="anti",
        )
        .join(moves.select(col("old_sk"), col("new_sk")), left_on="SK_CustomerID", right_on="old_sk")
        .select(
            col("AccountID").alias("accountid"),
            col("SK_BrokerID").alias("sk_brokerid"),
            col("new_sk").alias("sk_customerid"),
            col("Status").alias("status"),
            col("AccountDesc").alias("accountdesc"),
            col("TaxStatus").alias("taxstatus"),
        )
    )


def _account_changes(ctx: FamilyContext, inputs: PhaseInputs) -> Any:
    col = ctx.col
    _, inactive = _statuses(ctx)
    latest = _latest_account_changes(ctx, inputs.batch_id)
    moves = _customer_moves(ctx, inputs)
    owners = ctx.get_table("DimCustomer").select(
        col("SK_CustomerID").alias("owner_sk"),
        col("CustomerID").alias("owner_customerid"),
        col("Status").alias("owner_status"),
    )
    return (
        ctx.concat([_updated_accounts(ctx, latest), _cascaded_accounts(ctx, latest, moves)])
        .join(owners, left_on="sk_customerid", right_on="owner_sk")
        .join(
            moves.select(col("move_customerid").alias("moved_customerid"), col("old_status")),
            left_on="owner_customerid",
            right_on="moved_customerid",
            how="left",
        )
        .join(inactive, how="cross")
        .with_columns(
            ctx.when(
                (col("owner_status") == col("inactive_name"))
                & col("old_status").is_not_null()
                & (col("old_status") != col("inactive_name"))
            )
            .then(col("inactive_name"))
            .otherwise(col("status"))
            .alias("status")
        )
        .select(
            col("accountid"),
            col("sk_brokerid"),
            col("sk_customerid"),
            col("status"),
            col("accountdesc"),
            col("taxstatus"),
        )
    )


def _retire_changed_accounts(ctx: FamilyContext, changes: Any, batch_date: date) -> Any:
    col, lit = ctx.col, ctx.lit
    flagged = ctx.get_table("DimAccount").join(
        changes.select(col("accountid").alias("changed_accountid")).with_columns(lit(True).alias("changed")),
        left_on="AccountID",
        right_on="changed_accountid",
        how="left",
    )
    retiring = col("IsCurrent") & col("changed").is_not_null()
    return flagged.select(
        *[col(name) for name in table_schema("DimAccount").names if name not in ("IsCurrent", "EndDate")],
        ctx.when(retiring).then(lit(False)).otherwise(col("IsCurrent")).alias("IsCurrent"),
        ctx.when(retiring).then(lit(batch_date)).otherwise(col("EndDate")).alias("EndDate"),
    ).select(*table_schema("DimAccount").names)


def _open_account_versions(ctx: FamilyContext, changes: Any, inputs: PhaseInputs) -> Any:
    col, lit = ctx.col, ctx.lit
    return changes.select(
        _surrogate_key(lit(inputs.batch_date), col("accountid")).alias("SK_AccountID"),
        col("accountid").alias("AccountID"),
        col("sk_brokerid").alias("SK_BrokerID"),
        col("sk_customerid").alias("SK_CustomerID"),
        col("status").alias("Status"),
        col("accountdesc").alias("AccountDesc"),
        col("taxstatus").alias("TaxStatus"),
        lit(True).alias("IsCurrent"),
        lit(inputs.batch_id).alias("BatchID"),
        lit(inputs.batch_date).alias("EffectiveDate"),
        lit(OPEN_END).alias("EndDate"),
    )


def dim_account_incremental(ctx: FamilyContext, inputs: PhaseInputs) -> list[TableChange]:
    changes = _account_changes(ctx, inputs)
    return [
        TableChange(
            "DimAccount",
            replace=_retire_changed_accounts(ctx, changes, inputs.batch_date),
            append=_open_account_versions(ctx, changes, inputs),
        )
    ]


def _cents(expr: Any) -> Any:
    return (expr * 100).cast_int64()


def _cents_to_decimal(ctx: FamilyContext, cents: Any, table: str, column: str) -> Any:
    exact = ctx.cast_arrow_type(cents, pa.decimal128(18, 0)) * ctx.lit(CENT)
    return _target(ctx, exact, table, column)


def half_away_quotient(ctx: FamilyContext, numerator: Any, denominator: Any) -> Any:
    negative = (numerator < 0) != (denominator < 0)
    magnitude = (numerator.abs() * 2 + denominator.abs()).floordiv(denominator.abs() * 2)
    return ctx.when(negative).then(magnitude * -1).otherwise(magnitude)


def fifty_two_week_window(ctx: FamilyContext, market: Any) -> Any:
    col, lit = ctx.col, ctx.lit
    days = (col("dm_date") - lit(EPOCH_1800)).dt.total_days().cast_int64()
    keyed = market.with_columns(
        (_cents(col("dm_high")) * lit(FIFTY_TWO_WEEK_SCALE) - days).alias("high_key"),
        (_cents(col("dm_low")) * lit(FIFTY_TWO_WEEK_SCALE) + days).alias("low_key"),
    )
    windowed = keyed.with_calendar_window(
        partition_by=["dm_s_symb"],
        order_by="dm_date",
        months=FIFTY_TWO_WEEK_MONTHS,
        aggregates={
            "fiftytwoweekhigh": CalendarAggregate("max", "dm_high"),
            "window_high_key": CalendarAggregate("max", "high_key"),
            "fiftytwoweeklow": CalendarAggregate("min", "dm_low"),
            "window_low_key": CalendarAggregate("min", "low_key"),
        },
    )
    return windowed.with_columns(
        (_cents(col("fiftytwoweekhigh")) * lit(FIFTY_TWO_WEEK_SCALE) - col("window_high_key")).alias("high_days"),
        (col("window_low_key") - _cents(col("fiftytwoweeklow")) * lit(FIFTY_TWO_WEEK_SCALE)).alias("low_days"),
    )


def _with_quarterly_earnings(ctx: FamilyContext, priced: Any) -> Any:
    col = ctx.col
    quarter_month = (col("dm_date").dt.month().cast_int64() - 1).floordiv(3) * 3 + 1
    priced = priced.with_columns(
        (col("dm_date").dt.year().cast_int64() * 10000 + quarter_month * 100 + 1).alias("quarter_ymd")
    )
    earned = (
        priced.select(col("company_id"), col("quarter_ymd"))
        .distinct()
        .join(
            ctx.get_table("DimCompany").select(
                col("CompanyID").alias("version_company"), col("SK_CompanyID").alias("version_sk")
            ),
            left_on="company_id",
            right_on="version_company",
        )
        .join(
            ctx.get_table("Financial").select(
                col("SK_CompanyID").alias("financial_sk"),
                _ymd(col("FI_QTR_START_DATE")).alias("financial_ymd"),
                col("FI_BASIC_EPS"),
            ),
            left_on="version_sk",
            right_on="financial_sk",
        )
        .filter((col("financial_ymd") >= col("quarter_ymd") - 10000) & (col("financial_ymd") < col("quarter_ymd")))
        .group_by("company_id", "quarter_ymd")
        .agg(col("FI_BASIC_EPS").sum().alias("eps"))
        .select(
            col("company_id").alias("earned_company"),
            col("quarter_ymd").alias("earned_quarter"),
            col("eps"),
        )
    )
    return priced.join(
        earned, left_on=["company_id", "quarter_ymd"], right_on=["earned_company", "earned_quarter"], how="left"
    )


def _no_earnings_alerts(ctx: FamilyContext, staged: Any, batch_id: int) -> Any:
    col, lit = ctx.col, ctx.lit
    schema = table_schema("DImessages")
    return (
        staged.filter(col("eps").is_null())
        .select(
            _target(ctx, lit(datetime.now()), "DImessages", "MessageDateAndTime"),
            _target(ctx, lit(batch_id), "DImessages", "BatchID"),
            _target(ctx, lit("FactMarketHistory"), "DImessages", "MessageSource"),
            _target(ctx, lit("No earnings for company"), "DImessages", "MessageText"),
            _target(ctx, lit("Alert"), "DImessages", "MessageType"),
            _target(ctx, lit("DM_S_SYMB = ").concat_str(col("dm_s_symb")), "DImessages", "MessageData"),
        )
        .select(*schema.names)
    )


def _market_fact(ctx: FamilyContext, staged: Any, batch_id: int) -> Any:
    col, lit = ctx.col, ctx.lit
    dates = ctx.get_table("DimDate").select(
        col("SK_DateID").alias("date_sk"),
        (col("DateValue") - lit(EPOCH_1800)).dt.total_days().cast_int64().alias("date_days"),
    )
    close = _cents(col("dm_close"))
    earnings = _cents(col("eps"))
    pe_ratio = (
        ctx.when(earnings == 0)
        .then(ctx.cast_arrow_type(lit(None), pa.int64()))
        .otherwise(half_away_quotient(ctx, close * 100, earnings))
    )
    dividend_yield = half_away_quotient(ctx, _cents(col("Dividend")) * 10_000, close)
    placed = (
        staged.with_columns((col("dm_date") - lit(EPOCH_1800)).dt.total_days().cast_int64().alias("trade_days"))
        .join(
            dates.select(col("date_sk").alias("trade_sk"), col("date_days").alias("trade_key")),
            left_on="trade_days",
            right_on="trade_key",
        )
        .join(
            dates.select(col("date_sk").alias("high_sk"), col("date_days").alias("high_key_days")),
            left_on="high_days",
            right_on="high_key_days",
        )
        .join(
            dates.select(col("date_sk").alias("low_sk"), col("date_days").alias("low_key_days")),
            left_on="low_days",
            right_on="low_key_days",
        )
    )
    fact = "FactMarketHistory"
    return placed.select(
        _target(ctx, col("SK_SecurityID"), fact, "SK_SecurityID"),
        _target(ctx, col("SK_CompanyID"), fact, "SK_CompanyID"),
        _target(ctx, col("trade_sk"), fact, "SK_DateID"),
        _cents_to_decimal(ctx, pe_ratio, fact, "PERatio"),
        _cents_to_decimal(ctx, dividend_yield, fact, "Yield"),
        _target(ctx, col("fiftytwoweekhigh"), fact, "FiftyTwoWeekHigh"),
        _target(ctx, col("high_sk"), fact, "SK_FiftyTwoWeekHighDate"),
        _target(ctx, col("fiftytwoweeklow"), fact, "FiftyTwoWeekLow"),
        _target(ctx, col("low_sk"), fact, "SK_FiftyTwoWeekLowDate"),
        _target(ctx, col("dm_close"), fact, "ClosePrice"),
        _target(ctx, col("dm_high"), fact, "DayHigh"),
        _target(ctx, col("dm_low"), fact, "DayLow"),
        _target(ctx, col("dm_vol"), fact, "Volume"),
        _target(ctx, lit(batch_id), fact, "BatchID"),
    )


def _market_change(ctx: FamilyContext, priced: Any, batch_id: int) -> list[TableChange]:
    staged = _with_quarterly_earnings(ctx, priced)
    return [
        TableChange(
            "FactMarketHistory",
            append=_market_fact(ctx, staged, batch_id),
            messages=_no_earnings_alerts(ctx, staged, batch_id),
        )
    ]


def fact_market_history_historical(ctx: FamilyContext, inputs: PhaseInputs) -> list[TableChange]:
    col = ctx.col
    market = (
        ctx.get_table(DAILY_MARKET)
        .filter(col("batchid") == ctx.lit(HISTORICAL_BATCH))
        .select(col("dm_date"), col("dm_s_symb"), col("dm_close"), col("dm_high"), col("dm_low"), col("dm_vol"))
    )
    securities = ctx.get_table("DimSecurity").select(
        col("Symbol").alias("security_symbol"),
        col("SK_SecurityID"),
        col("SK_CompanyID"),
        col("Dividend"),
        col("EffectiveDate").alias("security_effective"),
        col("EndDate").alias("security_end"),
    )
    companies = ctx.get_table("DimCompany").select(
        col("SK_CompanyID").alias("company_sk"), col("CompanyID").alias("company_id")
    )
    priced = (
        fifty_two_week_window(ctx, market)
        .join(securities, left_on="dm_s_symb", right_on="security_symbol")
        .filter((col("dm_date") >= col("security_effective")) & (col("dm_date") < col("security_end")))
        .join(companies, left_on="SK_CompanyID", right_on="company_sk")
    )
    return _market_change(ctx, priced, HISTORICAL_BATCH)


def fact_market_history_incremental(ctx: FamilyContext, inputs: PhaseInputs) -> list[TableChange]:
    col, lit = ctx.col, ctx.lit
    fact = ctx.get_table("FactMarketHistory")
    market_types = table_schema("FactMarketHistory")
    batch = (
        ctx.get_table(DAILY_MARKET)
        .filter(col("batchid") == lit(inputs.batch_id))
        .select(col("dm_date"), col("dm_s_symb"), col("dm_close"), col("dm_high"), col("dm_low"), col("dm_vol"))
        .with_columns(lit(True).alias("in_batch"))
    )
    history = (
        fact.join(
            ctx.get_table("DimSecurity").select(
                col("SK_SecurityID").alias("history_security"), col("Symbol").alias("dm_s_symb")
            ),
            left_on="SK_SecurityID",
            right_on="history_security",
        )
        .join(
            batch.select(col("dm_s_symb").alias("batch_symbol")).distinct(),
            left_on="dm_s_symb",
            right_on="batch_symbol",
            how="semi",
        )
        .join(
            ctx.get_table("DimDate").select(col("SK_DateID").alias("history_date"), col("DateValue").alias("dm_date")),
            left_on="SK_DateID",
            right_on="history_date",
        )
        .select(
            col("dm_date"),
            col("dm_s_symb"),
            ctx.cast_arrow_type(lit(None), market_types.field("ClosePrice").type).alias("dm_close"),
            col("DayHigh").alias("dm_high"),
            col("DayLow").alias("dm_low"),
            ctx.cast_arrow_type(lit(None), market_types.field("Volume").type).alias("dm_vol"),
            lit(False).alias("in_batch"),
        )
    )
    securities = (
        ctx.get_table("DimSecurity")
        .filter(col("IsCurrent"))
        .select(col("Symbol").alias("security_symbol"), col("SK_SecurityID"), col("SK_CompanyID"), col("Dividend"))
    )
    companies = ctx.get_table("DimCompany").select(
        col("SK_CompanyID").alias("company_sk"), col("CompanyID").alias("company_id")
    )
    priced = (
        fifty_two_week_window(ctx, ctx.concat([batch.select(*[col(n) for n in history.columns]), history]))
        .filter(col("in_batch"))
        .join(securities, left_on="dm_s_symb", right_on="security_symbol")
        .join(companies, left_on="SK_CompanyID", right_on="company_sk")
    )
    return _market_change(ctx, priced, inputs.batch_id)


HISTORICAL_STEPS = (
    FamilyStep(
        "dim_account", "DimAccount", (CUSTOMER_MGMT, "DimCustomer", "DimBroker", "StatusType"), dim_account_history
    ),
    FamilyStep(
        "fact_market_history",
        "FactMarketHistory",
        (DAILY_MARKET, "DimSecurity", "DimCompany", "Financial", "DimDate"),
        fact_market_history_historical,
    ),
)
INCREMENTAL_STEPS = (
    FamilyStep(
        "dim_account",
        "DimAccount",
        (ACCOUNT_RAW, "DimAccount", "DimCustomer", "DimBroker", "StatusType"),
        dim_account_incremental,
    ),
    FamilyStep(
        "fact_market_history",
        "FactMarketHistory",
        (DAILY_MARKET, "FactMarketHistory", "DimSecurity", "DimCompany", "Financial", "DimDate"),
        fact_market_history_incremental,
    ),
)
