from __future__ import annotations

import polars as pl

from benchbox.core.tpcdi.dataframe.common import EPOCH_1800, INACTIVE_STATUS
from benchbox.core.tpcdi.dataframe.polars_support import (
    PolarsWarehouse,
    batch_messages,
    cents,
    cents_to_decimal,
    half_away_quotient,
    upper_key,
    upper_key_blank,
)

FIFTY_TWO_WEEK_SCALE = 100_000_000
CUSTOMER_FILL = (
    "taxid",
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
)
ACCOUNT_FILL = ("accountdesc", "taxstatus", "brokerid")
CUSTOMER_FIELDS = (
    "CustomerID",
    "TaxID",
    "Status",
    "LastName",
    "FirstName",
    "MiddleInitial",
    "Gender",
    "Tier",
    "DOB",
    "AddressLine1",
    "AddressLine2",
    "PostalCode",
    "City",
    "StateProv",
    "Country",
    "Phone1",
    "Phone2",
    "Phone3",
    "Email1",
    "Email2",
    "NationalTaxRateDesc",
    "NationalTaxRate",
    "LocalTaxRateDesc",
    "LocalTaxRate",
    "AgencyID",
    "CreditRating",
    "NetWorth",
    "MarketingNameplate",
)
PROSPECT_FIELDS = (
    "agencyid",
    "lastname",
    "firstname",
    "middleinitial",
    "gender",
    "addressline1",
    "addressline2",
    "postalcode",
    "city",
    "state",
    "country",
    "phone",
    "income",
    "numbercars",
    "numberchildren",
    "maritalstatus",
    "age",
    "creditrating",
    "ownorrentflag",
    "employer",
    "numbercreditcards",
    "networth",
    "marketingnameplate",
)


def name_key_columns(prefix: str, *, blank_second_line: bool = True) -> list[pl.Expr]:
    second = upper_key_blank if blank_second_line else upper_key
    return [
        upper_key("lastname").alias(f"{prefix}_last"),
        upper_key("firstname").alias(f"{prefix}_first"),
        upper_key("addressline1").alias(f"{prefix}_line1"),
        second("addressline2").alias(f"{prefix}_line2"),
        upper_key("postalcode").alias(f"{prefix}_postal"),
    ]


def name_keys(prefix: str) -> list[str]:
    return [f"{prefix}_{part}" for part in ("last", "first", "line1", "line2", "postal")]


def date_lookup(wh: PolarsWarehouse, key: str, value: str) -> pl.DataFrame:
    return wh.tables["DimDate"].select(pl.col("DateValue").alias(key), pl.col("SK_DateID").alias(value))


def time_lookup(wh: PolarsWarehouse, key: str, value: str) -> pl.DataFrame:
    return wh.tables["DimTime"].select(pl.col("TimeValue").alias(key), pl.col("SK_TimeID").alias(value))


def status_lookup(wh: PolarsWarehouse, key: str, value: str) -> pl.DataFrame:
    return wh.tables["StatusType"].select(pl.col("ST_ID").alias(key), pl.col("ST_NAME").alias(value))


def inactive_status_name(wh: PolarsWarehouse) -> str:
    return wh.status_name(INACTIVE_STATUS)


def trade_alerts(trades: pl.DataFrame, batch_id: int) -> pl.DataFrame:
    limit = cents(pl.col("tradeprice")) * pl.col("quantity").cast(pl.Int64)
    commission = trades.filter(cents(pl.col("commission")) > limit).select(
        "t_id", pl.col("commission").cast(pl.String).alias("amount"), pl.lit(", T_COMM = ").alias("label")
    )
    fee = trades.filter(cents(pl.col("fee")) > limit).select(
        "t_id", pl.col("fee").cast(pl.String).alias("amount"), pl.lit(", T_CHRG = ").alias("label")
    )
    commission = commission.with_columns(pl.lit("Invalid trade commission").alias("text"))
    fee = fee.with_columns(pl.lit("Invalid trade fee").alias("text"))
    alerts = pl.concat([commission, fee])
    decimals = pl.col("amount").str.find(r"\.", literal=False)
    suffix = (
        pl.when(decimals.is_null())
        .then(pl.lit(".00"))
        .when(decimals == pl.col("amount").str.len_chars() - 2)
        .then(pl.lit("0"))
        .otherwise(pl.lit(""))
    )
    frames = [
        batch_messages(
            alerts.filter(pl.col("text") == text),
            batch_id=batch_id,
            source="DimTrade",
            text=text,
            kind="Alert",
            data=pl.concat_str(
                [pl.lit("T_ID = "), pl.col("t_id").cast(pl.String), pl.col("label"), pl.col("amount"), suffix]
            ),
        )
        for text in ("Invalid trade commission", "Invalid trade fee")
    ]
    return pl.concat(frames)


def company_keys(wh: PolarsWarehouse) -> pl.DataFrame:
    company = wh.tables["DimCompany"]
    by_id = company.select(
        "SK_CompanyID",
        pl.lit("CIK").alias("company_key_kind"),
        pl.col("CompanyID").cast(pl.String).alias("company_key"),
        pl.col("EffectiveDate").alias("key_effective"),
        pl.col("EndDate").alias("key_end"),
    )
    by_name = company.select(
        "SK_CompanyID",
        pl.lit("NAME").alias("company_key_kind"),
        pl.col("Name").alias("company_key"),
        pl.col("EffectiveDate").alias("key_effective"),
        pl.col("EndDate").alias("key_end"),
    )
    return pl.concat([by_id, by_name])


def company_key_columns(column: str) -> list[pl.Expr]:
    numeric = pl.col(column).cast(pl.Int64, strict=False)
    return [
        pl.when(numeric.is_null()).then(pl.lit("NAME")).otherwise(pl.lit("CIK")).alias("company_key_kind"),
        pl.when(numeric.is_null()).then(pl.col(column)).otherwise(numeric.cast(pl.String)).alias("company_key"),
    ]


def fifty_two_week_window(market: pl.DataFrame) -> pl.DataFrame:
    days = (pl.col("dm_date") - pl.lit(EPOCH_1800)).dt.total_days()
    ordered = market.sort(["dm_s_symb", "dm_date"]).with_columns(
        (cents(pl.col("dm_high")) * FIFTY_TWO_WEEK_SCALE - days).alias("high_key"),
        (cents(pl.col("dm_low")) * FIFTY_TWO_WEEK_SCALE + days).alias("low_key"),
    )
    window = ordered.rolling(index_column="dm_date", period="1y", closed="right", group_by="dm_s_symb").agg(
        pl.col("high_key").max().alias("window_high_key"),
        pl.col("low_key").min().alias("window_low_key"),
    )
    high_cents = (pl.col("window_high_key") + (FIFTY_TWO_WEEK_SCALE - 1)) // FIFTY_TWO_WEEK_SCALE
    low_cents = pl.col("window_low_key") // FIFTY_TWO_WEEK_SCALE
    return (
        ordered.with_columns(window["window_high_key"], window["window_low_key"])
        .with_columns(
            cents_to_decimal(high_cents, 8).alias("fiftytwoweekhigh"),
            (
                pl.lit(EPOCH_1800) + pl.duration(days=high_cents * FIFTY_TWO_WEEK_SCALE - pl.col("window_high_key"))
            ).alias("fiftytwoweekhighdate"),
            cents_to_decimal(low_cents, 8).alias("fiftytwoweeklow"),
            (pl.lit(EPOCH_1800) + pl.duration(days=pl.col("window_low_key") - low_cents * FIFTY_TWO_WEEK_SCALE)).alias(
                "fiftytwoweeklowdate"
            ),
        )
        .drop("high_key", "low_key", "window_high_key", "window_low_key")
    )


def earnings(wh: PolarsWarehouse, priced: pl.DataFrame) -> pl.DataFrame:
    quarters = priced.select("CompanyID", "quarter_start").unique()
    companies = wh.tables["DimCompany"].select("CompanyID", "SK_CompanyID")
    financial = wh.tables["Financial"].select("SK_CompanyID", "FI_QTR_START_DATE", "FI_BASIC_EPS")
    joined = quarters.join(companies, on="CompanyID").join(financial, on="SK_CompanyID")
    in_window = joined.filter(
        (pl.col("FI_QTR_START_DATE") >= pl.col("quarter_start").dt.offset_by("-1y"))
        & (pl.col("FI_QTR_START_DATE") < pl.col("quarter_start"))
    )
    return in_window.group_by("CompanyID", "quarter_start").agg(pl.col("FI_BASIC_EPS").sum().alias("eps"))


def market_history_rows(wh: PolarsWarehouse, staging: pl.DataFrame, batch_id: int) -> pl.DataFrame:
    close = cents(pl.col("dm_close"))
    earned = cents(pl.col("eps"))
    pe_ratio = pl.when(earned == 0).then(None).otherwise(half_away_quotient(close * 100, earned))
    dividend_yield = half_away_quotient(cents(pl.col("Dividend")) * 10_000, close)
    placed = (
        staging.join(date_lookup(wh, "dm_date", "SK_DateID"), on="dm_date")
        .join(date_lookup(wh, "fiftytwoweekhighdate", "SK_FiftyTwoWeekHighDate"), on="fiftytwoweekhighdate")
        .join(date_lookup(wh, "fiftytwoweeklowdate", "SK_FiftyTwoWeekLowDate"), on="fiftytwoweeklowdate")
    )
    return placed.select(
        pl.col("SK_SecurityID"),
        pl.col("SK_CompanyID"),
        pl.col("SK_DateID"),
        cents_to_decimal(pe_ratio, 10).alias("PERatio"),
        cents_to_decimal(dividend_yield, 5).alias("Yield"),
        pl.col("fiftytwoweekhigh").alias("FiftyTwoWeekHigh"),
        pl.col("SK_FiftyTwoWeekHighDate"),
        pl.col("fiftytwoweeklow").alias("FiftyTwoWeekLow"),
        pl.col("SK_FiftyTwoWeekLowDate"),
        pl.col("dm_close").alias("ClosePrice"),
        pl.col("dm_high").alias("DayHigh"),
        pl.col("dm_low").alias("DayLow"),
        pl.col("dm_vol").alias("Volume"),
        pl.lit(batch_id).alias("BatchID"),
    )


def no_earnings_messages(staging: pl.DataFrame, batch_id: int) -> pl.DataFrame:
    return batch_messages(
        staging.filter(pl.col("eps").is_null()),
        batch_id=batch_id,
        source="FactMarketHistory",
        text="No earnings for company",
        kind="Alert",
        data=pl.concat_str([pl.lit("DM_S_SYMB = "), pl.col("dm_s_symb")]),
    )


def customer_alerts(
    customers: pl.DataFrame, batch_id: int, *, tier_filter: pl.Expr, dob_filter: pl.Expr
) -> pl.DataFrame:
    tier = batch_messages(
        customers.filter(tier_filter),
        batch_id=batch_id,
        source="DimCustomer",
        text="Invalid customer tier",
        kind="Alert",
        data=pl.concat_str(
            [
                pl.lit("C_ID = "),
                pl.col("customerid").cast(pl.String),
                pl.lit(", C_TIER = "),
                pl.col("tier").cast(pl.String).fill_null(""),
            ]
        ),
    )
    birth = batch_messages(
        customers.filter(dob_filter),
        batch_id=batch_id,
        source="DimCustomer",
        text="DOB out of range",
        kind="Alert",
        data=pl.concat_str(
            [
                pl.lit("C_ID = "),
                pl.col("customerid").cast(pl.String),
                pl.lit(", C_DOB = "),
                pl.col("dob").cast(pl.String),
            ]
        ),
    )
    return pl.concat([tier, birth])


def dob_out_of_range(batch_date: object) -> pl.Expr:
    earliest = pl.lit(batch_date, dtype=pl.Date).dt.offset_by("-100y")
    return (pl.col("dob") < earliest) | (pl.col("dob") > pl.lit(batch_date, dtype=pl.Date))
