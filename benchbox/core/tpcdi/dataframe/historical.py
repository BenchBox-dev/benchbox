from __future__ import annotations

import polars as pl

from benchbox.core.tpcdi.dataframe.common import ACTIVE_STATUS, INACTIVE_STATUS, OPEN_END, TransformStep
from benchbox.core.tpcdi.dataframe.polars_support import PolarsWarehouse, batch_messages, count_message, surrogate_key
from benchbox.core.tpcdi.dataframe.shared import (
    ACCOUNT_FILL,
    CUSTOMER_FILL,
    PROSPECT_FIELDS,
    company_key_columns,
    company_keys,
    customer_alerts,
    date_lookup,
    dob_out_of_range,
    earnings,
    fifty_two_week_window,
    inactive_status_name,
    market_history_rows,
    name_key_columns,
    name_keys,
    no_earnings_messages,
    status_lookup,
    time_lookup,
    trade_alerts,
)

HISTORICAL_BATCH = 1
RATINGS = [
    "AAA",
    "AA+",
    "AA",
    "AA-",
    "A+",
    "A",
    "A-",
    "BBB+",
    "BBB",
    "BBB-",
    "BB+",
    "BB",
    "BB-",
    "B+",
    "B",
    "B-",
    "CCC+",
    "CCC",
    "CCC-",
    "CC",
    "C",
    "D",
]


def _field(start: int, length: int) -> pl.Expr:
    return pl.col("value").str.slice(start - 1, length).str.strip_chars(" ")


def _blank_to_null(expression: pl.Expr) -> pl.Expr:
    return pl.when(expression == "").then(None).otherwise(expression)


def _fin_records(wh: PolarsWarehouse, record_type: str) -> pl.DataFrame:
    assert wh.finwire is not None
    return wh.finwire.filter(pl.col("rectype") == record_type)


def dim_company(wh: PolarsWarehouse, raw: dict[str, pl.DataFrame]) -> None:
    records = _fin_records(wh, "CMP").select(
        pl.col("recdate").alias("effectivedate"),
        "rects",
        pl.col("value").alias("record"),
        _field(1, 60).alias("name"),
        _field(61, 10).alias("companyid_text"),
        _field(61, 10).cast(pl.Int64).alias("companyid"),
        _field(71, 4).alias("status"),
        _field(75, 2).alias("industryid"),
        _field(77, 4).alias("sprating"),
        _blank_to_null(_field(81, 8)).alias("foundingdate"),
        _field(89, 80).alias("addressline1"),
        _field(169, 80).alias("addressline2"),
        _field(249, 12).alias("postalcode"),
        _field(261, 25).alias("city"),
        _field(286, 20).alias("stateprov"),
        _field(306, 24).alias("country"),
        _field(330, 46).alias("ceo"),
        _field(376, 150).alias("description"),
    )
    wh.emit(
        batch_messages(
            records.filter(~pl.col("sprating").is_in(RATINGS)),
            batch_id=HISTORICAL_BATCH,
            source="DimCompany",
            text="Invalid SPRating",
            kind="Alert",
            data=pl.concat_str(
                [pl.lit("CO_ID = "), pl.col("companyid_text"), pl.lit(", CO_SP_RATE = "), pl.col("sprating")]
            ),
        )
    )
    valid = pl.col("sprating").is_in(RATINGS)
    rated = records.sort(["companyid", "rects", "record"]).with_columns(
        pl.col("effectivedate").shift(-1).over("companyid").fill_null(OPEN_END).alias("enddate"),
        valid.alias("valid_rating"),
    )
    joined = rated.join(status_lookup(wh, "status", "status_name"), on="status").join(
        wh.tables["Industry"].select(pl.col("IN_ID").alias("industryid"), "IN_NAME"), on="industryid"
    )
    rows = joined.filter(pl.col("effectivedate") < pl.col("enddate"))
    wh.append(
        "DimCompany",
        rows.select(
            surrogate_key(pl.col("effectivedate"), pl.col("companyid")).alias("SK_CompanyID"),
            pl.col("companyid").alias("CompanyID"),
            pl.col("status_name").alias("Status"),
            pl.col("name").alias("Name"),
            pl.col("IN_NAME").alias("Industry"),
            pl.when(pl.col("valid_rating")).then(pl.col("sprating")).alias("SPrating"),
            pl.when(pl.col("valid_rating"))
            .then(~(pl.col("sprating").str.starts_with("A") | pl.col("sprating").str.starts_with("BBB")))
            .alias("isLowGrade"),
            pl.col("ceo").alias("CEO"),
            pl.col("addressline1").alias("AddressLine1"),
            pl.col("addressline2").alias("AddressLine2"),
            pl.col("postalcode").alias("PostalCode"),
            pl.col("city").alias("City"),
            pl.col("stateprov").alias("StateProv"),
            pl.col("country").alias("Country"),
            pl.col("description").alias("Description"),
            pl.col("foundingdate").str.to_date("%Y%m%d").alias("FoundingDate"),
            (pl.col("enddate") == OPEN_END).alias("IsCurrent"),
            pl.lit(HISTORICAL_BATCH).alias("BatchID"),
            pl.col("effectivedate").alias("EffectiveDate"),
            pl.col("enddate").alias("EndDate"),
        ),
    )


def dim_security(wh: PolarsWarehouse, raw: dict[str, pl.DataFrame]) -> None:
    securities = _fin_records(wh, "SEC").select(
        pl.col("recdate").alias("effectivedate"),
        "rects",
        pl.col("value").alias("record"),
        _field(1, 15).alias("symbol"),
        _field(16, 6).alias("issue"),
        _field(22, 4).alias("status"),
        _field(26, 70).alias("name"),
        _field(96, 6).alias("exchangeid"),
        _field(102, 13).cast(pl.Int64).alias("sharesoutstanding"),
        pl.col("value").str.slice(114, 8).str.to_date("%Y%m%d").alias("firsttrade"),
        pl.col("value").str.slice(122, 8).str.to_date("%Y%m%d").alias("firsttradeonexchange"),
        _field(131, 12).cast(pl.Decimal(10, 2)).alias("dividend"),
        _field(143, 60).alias("conameorcik"),
    )
    dated = (
        securities.sort(["symbol", "rects", "record"])
        .with_columns(*company_key_columns("conameorcik"))
        .with_columns(pl.col("effectivedate").shift(-1).over("symbol").fill_null(OPEN_END).alias("enddate"))
    )
    split = (
        dated.join(company_keys(wh), on=["company_key_kind", "company_key"])
        .filter(
            (pl.col("key_effective") < pl.col("enddate"))
            & (pl.col("key_end") > pl.col("effectivedate"))
            & (pl.col("effectivedate") < pl.col("enddate"))
        )
        .join(status_lookup(wh, "status", "status_name"), on="status")
        .with_columns(
            pl.max_horizontal("effectivedate", "key_effective").alias("split_effective"),
            pl.min_horizontal("enddate", "key_end").alias("split_end"),
        )
        .filter(pl.col("split_effective") < pl.col("split_end"))
        .sort(["split_effective", "symbol"], maintain_order=True)
    )
    wh.append(
        "DimSecurity",
        split.select(
            pl.int_range(1, split.height + 1, dtype=pl.Int64).alias("SK_SecurityID"),
            pl.col("symbol").alias("Symbol"),
            pl.col("issue").alias("Issue"),
            pl.col("status_name").alias("Status"),
            pl.col("name").alias("Name"),
            pl.col("exchangeid").alias("ExchangeID"),
            pl.col("SK_CompanyID"),
            pl.col("sharesoutstanding").alias("SharesOutstanding"),
            pl.col("firsttrade").alias("FirstTrade"),
            pl.col("firsttradeonexchange").alias("FirstTradeOnExchange"),
            pl.col("dividend").alias("Dividend"),
            (pl.col("split_end") == OPEN_END).alias("IsCurrent"),
            pl.lit(HISTORICAL_BATCH).alias("BatchID"),
            pl.col("split_effective").alias("EffectiveDate"),
            pl.col("split_end").alias("EndDate"),
        ),
    )


def financial(wh: PolarsWarehouse, raw: dict[str, pl.DataFrame]) -> None:
    records = _fin_records(wh, "FIN").select(
        "recdate",
        pl.col("value").str.slice(0, 4).cast(pl.Int16).alias("fi_year"),
        pl.col("value").str.slice(4, 1).cast(pl.Int16).alias("fi_qtr"),
        pl.col("value").str.slice(5, 8).str.to_date("%Y%m%d").alias("fi_qtr_start_date"),
        _field(22, 17).cast(pl.Decimal(15, 2)).alias("fi_revenue"),
        _field(39, 17).cast(pl.Decimal(15, 2)).alias("fi_net_earn"),
        _field(56, 12).cast(pl.Decimal(10, 2)).alias("fi_basic_eps"),
        _field(68, 12).cast(pl.Decimal(10, 2)).alias("fi_dilut_eps"),
        _field(80, 12).cast(pl.Decimal(10, 2)).alias("fi_margin"),
        _field(92, 17).cast(pl.Decimal(15, 2)).alias("fi_inventory"),
        _field(109, 17).cast(pl.Decimal(15, 2)).alias("fi_assets"),
        _field(126, 17).cast(pl.Decimal(15, 2)).alias("fi_liability"),
        _field(143, 13).cast(pl.Int64).alias("fi_out_basic"),
        _field(156, 13).cast(pl.Int64).alias("fi_out_dilut"),
        _field(169, 60).alias("conameorcik"),
    )
    keyed = records.with_columns(*company_key_columns("conameorcik"))
    joined = keyed.join(company_keys(wh), on=["company_key_kind", "company_key"]).filter(
        (pl.col("recdate") >= pl.col("key_effective")) & (pl.col("recdate") < pl.col("key_end"))
    )
    wh.append(
        "Financial",
        joined.select(
            "SK_CompanyID",
            pl.col("fi_year").alias("FI_YEAR"),
            pl.col("fi_qtr").alias("FI_QTR"),
            pl.col("fi_qtr_start_date").alias("FI_QTR_START_DATE"),
            pl.col("fi_revenue").alias("FI_REVENUE"),
            pl.col("fi_net_earn").alias("FI_NET_EARN"),
            pl.col("fi_basic_eps").alias("FI_BASIC_EPS"),
            pl.col("fi_dilut_eps").alias("FI_DILUT_EPS"),
            pl.col("fi_margin").alias("FI_MARGIN"),
            pl.col("fi_inventory").alias("FI_INVENTORY"),
            pl.col("fi_assets").alias("FI_ASSETS"),
            pl.col("fi_liability").alias("FI_LIABILITY"),
            pl.col("fi_out_basic").alias("FI_OUT_BASIC"),
            pl.col("fi_out_dilut").alias("FI_OUT_DILUT"),
        ),
    )


def _forward_filled(frame: pl.DataFrame, columns: tuple[str, ...], key: str) -> pl.DataFrame:
    return frame.with_columns([pl.col(column).forward_fill().over(key) for column in columns])


def _versioned(frame: pl.DataFrame, key: str) -> pl.DataFrame:
    return (
        frame.sort([key, "update_ts"], maintain_order=True)
        .with_columns(pl.col("update_ts").dt.date().alias("effectivedate"))
        .with_columns(pl.col("effectivedate").shift(-1).over(key).fill_null(OPEN_END).alias("enddate"))
    )


def dim_customer(wh: PolarsWarehouse, raw: dict[str, pl.DataFrame]) -> None:
    management = raw["customer_mgmt"]
    batch_date = wh.batch_date(HISTORICAL_BATCH)
    wh.emit(
        customer_alerts(
            management,
            HISTORICAL_BATCH,
            tier_filter=(
                ((pl.col("actiontype") == "NEW") & (pl.col("tier").is_null() | ~pl.col("tier").is_in([1, 2, 3])))
                | (
                    (pl.col("actiontype") == "UPDCUST")
                    & pl.col("tier").is_not_null()
                    & ~pl.col("tier").is_in([1, 2, 3])
                )
            ),
            dob_filter=pl.col("actiontype").is_in(["NEW", "UPDCUST"]) & dob_out_of_range(batch_date),
        )
    )
    changes = management.filter(pl.col("actiontype").is_in(["NEW", "UPDCUST", "INACT"]))
    history = _versioned(
        _forward_filled(changes.sort(["customerid", "update_ts"], maintain_order=True), CUSTOMER_FILL, "customerid"),
        "customerid",
    )
    history = history.with_columns(
        pl.when(pl.col("actiontype") == "INACT")
        .then(pl.lit(INACTIVE_STATUS))
        .otherwise(pl.lit(ACTIVE_STATUS))
        .alias("status_id"),
        *name_key_columns("h"),
    )
    taxes = wh.tables["TaxRate"]
    prospects = (
        raw["prospect"]
        .filter(pl.col("batchid") == HISTORICAL_BATCH)
        .with_columns(*name_key_columns("h"))
        .select("agencyid", "creditrating", "networth", "marketingnameplate", *name_keys("h"))
    )
    joined = (
        history.filter(pl.col("effectivedate") < pl.col("enddate"))
        .join(status_lookup(wh, "status_id", "status_name"), on="status_id")
        .join(
            taxes.select(
                pl.col("TX_ID").alias("nat_tx_id"),
                pl.col("TX_NAME").alias("national_desc"),
                pl.col("TX_RATE").alias("national_rate"),
            ),
            on="nat_tx_id",
            how="left",
        )
        .join(
            taxes.select(
                pl.col("TX_ID").alias("lcl_tx_id"),
                pl.col("TX_NAME").alias("local_desc"),
                pl.col("TX_RATE").alias("local_rate"),
            ),
            on="lcl_tx_id",
            how="left",
        )
        .join(prospects, on=name_keys("h"), how="left")
    )
    wh.append(
        "DimCustomer",
        joined.select(
            surrogate_key(pl.col("effectivedate"), pl.col("customerid")).alias("SK_CustomerID"),
            pl.col("customerid").alias("CustomerID"),
            pl.col("taxid").alias("TaxID"),
            pl.col("status_name").alias("Status"),
            pl.col("lastname").alias("LastName"),
            pl.col("firstname").alias("FirstName"),
            pl.col("middleinitial").alias("MiddleInitial"),
            pl.when(pl.col("gender").str.to_uppercase().is_in(["M", "F"]))
            .then(pl.col("gender").str.to_uppercase())
            .otherwise(pl.lit("U"))
            .alias("Gender"),
            pl.col("tier").alias("Tier"),
            pl.col("dob").alias("DOB"),
            pl.col("addressline1").alias("AddressLine1"),
            pl.col("addressline2").alias("AddressLine2"),
            pl.col("postalcode").alias("PostalCode"),
            pl.col("city").alias("City"),
            pl.col("stateprov").alias("StateProv"),
            pl.col("country").alias("Country"),
            pl.col("phone1").alias("Phone1"),
            pl.col("phone2").alias("Phone2"),
            pl.col("phone3").alias("Phone3"),
            pl.col("email1").alias("Email1"),
            pl.col("email2").alias("Email2"),
            pl.col("national_desc").alias("NationalTaxRateDesc"),
            pl.col("national_rate").alias("NationalTaxRate"),
            pl.col("local_desc").alias("LocalTaxRateDesc"),
            pl.col("local_rate").alias("LocalTaxRate"),
            pl.col("agencyid").alias("AgencyID"),
            pl.col("creditrating").alias("CreditRating"),
            pl.col("networth").alias("NetWorth"),
            pl.col("marketingnameplate").alias("MarketingNameplate"),
            (pl.col("enddate") == OPEN_END).alias("IsCurrent"),
            pl.lit(HISTORICAL_BATCH).alias("BatchID"),
            pl.col("effectivedate").alias("EffectiveDate"),
            pl.col("enddate").alias("EndDate"),
        ),
    )


def dim_account(wh: PolarsWarehouse, raw: dict[str, pl.DataFrame]) -> None:
    management = raw["customer_mgmt"]
    changes = management.filter(pl.col("actiontype").is_in(["NEW", "ADDACCT", "UPDACCT", "CLOSEACCT"]))
    accounts = _versioned(
        _forward_filled(changes.sort(["accountid", "update_ts"], maintain_order=True), ACCOUNT_FILL, "accountid"),
        "accountid",
    )
    accounts = accounts.with_columns(
        pl.when(pl.col("actiontype") == "CLOSEACCT")
        .then(pl.lit(INACTIVE_STATUS))
        .otherwise(pl.lit(ACTIVE_STATUS))
        .alias("status_id")
    )
    customers = wh.tables["DimCustomer"].select(
        pl.col("CustomerID").alias("customerid"),
        pl.col("SK_CustomerID").alias("sk_customerid"),
        pl.col("Status").alias("customer_status"),
        pl.col("EffectiveDate").alias("customer_effective"),
        pl.col("EndDate").alias("customer_end"),
    )
    brokers = wh.tables["DimBroker"].select(
        pl.col("BrokerID").alias("brokerid"), pl.col("SK_BrokerID").alias("sk_brokerid")
    )
    split = (
        accounts.filter(pl.col("effectivedate") < pl.col("enddate"))
        .join(customers, on="customerid")
        .filter((pl.col("customer_effective") < pl.col("enddate")) & (pl.col("customer_end") > pl.col("effectivedate")))
        .with_columns(
            pl.when(pl.col("customer_status") == inactive_status_name(wh))
            .then(pl.lit(INACTIVE_STATUS))
            .otherwise(pl.col("status_id"))
            .alias("status_id"),
            pl.max_horizontal("effectivedate", "customer_effective").alias("split_effective"),
            pl.min_horizontal("enddate", "customer_end").alias("split_end"),
        )
        .join(brokers, on="brokerid")
        .join(status_lookup(wh, "status_id", "status_name"), on="status_id")
        .filter(pl.col("split_effective") < pl.col("split_end"))
    )
    wh.append(
        "DimAccount",
        split.select(
            surrogate_key(pl.col("split_effective"), pl.col("accountid")).alias("SK_AccountID"),
            pl.col("accountid").alias("AccountID"),
            pl.col("sk_brokerid").alias("SK_BrokerID"),
            pl.col("sk_customerid").alias("SK_CustomerID"),
            pl.col("status_name").alias("Status"),
            pl.col("accountdesc").alias("AccountDesc"),
            pl.col("taxstatus").alias("TaxStatus"),
            (pl.col("split_end") == OPEN_END).alias("IsCurrent"),
            pl.lit(HISTORICAL_BATCH).alias("BatchID"),
            pl.col("split_effective").alias("EffectiveDate"),
            pl.col("split_end").alias("EndDate"),
        ),
    )


def prospect(wh: PolarsWarehouse, raw: dict[str, pl.DataFrame]) -> None:
    customers = (
        wh.tables["DimCustomer"]
        .filter(pl.col("IsCurrent") & (pl.col("Status") == wh.status_name(ACTIVE_STATUS)))
        .select(
            pl.col("LastName").alias("lastname"),
            pl.col("FirstName").alias("firstname"),
            pl.col("AddressLine1").alias("addressline1"),
            pl.col("AddressLine2").alias("addressline2"),
            pl.col("PostalCode").alias("postalcode"),
        )
        .select(*name_key_columns("c"))
        .unique()
        .with_columns(pl.lit(True).alias("is_customer"))
    )
    batch_dates = wh.batch_dates.join(date_lookup(wh, "batchdate", "date_id"), on="batchdate")
    staged = (
        raw["prospect"]
        .filter(pl.col("batchid") == HISTORICAL_BATCH)
        .join(batch_dates.select("batchid", "date_id"), on="batchid")
        .with_columns(*name_key_columns("c"))
        .join(customers, on=name_keys("c"), how="left")
    )
    wh.append(
        "Prospect",
        staged.select(
            pl.col("agencyid").alias("AgencyID"),
            pl.col("date_id").alias("SK_RecordDateID"),
            pl.col("date_id").alias("SK_UpdateDateID"),
            pl.lit(HISTORICAL_BATCH).alias("BatchID"),
            pl.col("is_customer").fill_null(False).alias("IsCustomer"),
            *(pl.col(name).alias(name) for name in PROSPECT_FIELDS[1:]),
        ),
    )
    inserted = wh.tables["Prospect"].filter(pl.col("BatchID") == HISTORICAL_BATCH).height
    wh.emit(count_message(inserted, batch_id=HISTORICAL_BATCH, source="Prospect", text="Inserted rows"))


def dim_trade(wh: PolarsWarehouse, raw: dict[str, pl.DataFrame]) -> None:
    trades = raw["trade"].filter(pl.col("batchid") == HISTORICAL_BATCH)
    wh.emit(trade_alerts(trades, HISTORICAL_BATCH))
    history = (
        raw["trade_history"]
        .filter(pl.col("batchid") == HISTORICAL_BATCH)
        .group_by("tradeid")
        .agg(
            pl.col("th_dts").min().alias("create_ts"),
            pl.col("th_dts").filter(pl.col("status").is_in(["CMPT", "CNCL"])).max().alias("close_ts"),
        )
    )
    staged = trades.join(history, left_on="t_id", right_on="tradeid").with_columns(
        pl.col("create_ts").dt.date().alias("create_date"),
        pl.col("create_ts").dt.time().alias("create_time"),
        pl.col("close_ts").dt.date().alias("close_date"),
        pl.col("close_ts").dt.time().alias("close_time"),
    )
    securities = wh.tables["DimSecurity"].select(
        pl.col("Symbol").alias("t_s_symb"),
        "SK_SecurityID",
        pl.col("SK_CompanyID").alias("security_company"),
        pl.col("EffectiveDate").alias("security_effective"),
        pl.col("EndDate").alias("security_end"),
    )
    accounts = wh.tables["DimAccount"].select(
        pl.col("AccountID").alias("t_ca_id"),
        pl.col("SK_BrokerID").alias("account_broker"),
        pl.col("SK_CustomerID").alias("account_customer"),
        pl.col("SK_AccountID").alias("account_key"),
        pl.col("EffectiveDate").alias("account_effective"),
        pl.col("EndDate").alias("account_end"),
    )
    joined = (
        staged.join(status_lookup(wh, "t_st_id", "status_name"), on="t_st_id")
        .join(
            wh.tables["TradeType"].select(pl.col("TT_ID").alias("t_tt_id"), pl.col("TT_NAME").alias("type_name")),
            on="t_tt_id",
        )
        .join(date_lookup(wh, "create_date", "SK_CreateDateID"), on="create_date")
        .join(time_lookup(wh, "create_time", "SK_CreateTimeID"), on="create_time")
        .join(date_lookup(wh, "close_date", "SK_CloseDateID"), on="close_date", how="left")
        .join(time_lookup(wh, "close_time", "SK_CloseTimeID"), on="close_time", how="left")
        .join(securities, on="t_s_symb")
        .filter(
            (pl.col("create_date") >= pl.col("security_effective")) & (pl.col("create_date") < pl.col("security_end"))
        )
        .join(accounts, on="t_ca_id")
        .filter(
            (pl.col("create_date") >= pl.col("account_effective")) & (pl.col("create_date") < pl.col("account_end"))
        )
    )
    wh.append(
        "DimTrade",
        joined.select(
            pl.col("t_id").alias("TradeID"),
            pl.col("account_broker").alias("SK_BrokerID"),
            "SK_CreateDateID",
            "SK_CreateTimeID",
            "SK_CloseDateID",
            "SK_CloseTimeID",
            pl.col("status_name").alias("Status"),
            pl.col("type_name").alias("Type"),
            (pl.col("t_is_cash") == 1).alias("CashFlag"),
            "SK_SecurityID",
            pl.col("security_company").alias("SK_CompanyID"),
            pl.col("quantity").alias("Quantity"),
            pl.col("bidprice").alias("BidPrice"),
            pl.col("account_customer").alias("SK_CustomerID"),
            pl.col("account_key").alias("SK_AccountID"),
            pl.col("executedby").alias("ExecutedBy"),
            pl.col("tradeprice").alias("TradePrice"),
            pl.col("fee").alias("Fee"),
            pl.col("commission").alias("Commission"),
            pl.col("tax").alias("Tax"),
            pl.lit(HISTORICAL_BATCH).alias("BatchID"),
        ),
    )


def fact_cash_balances(wh: PolarsWarehouse, raw: dict[str, pl.DataFrame]) -> None:
    daily = (
        raw["cash_transaction"]
        .filter(pl.col("batchid") == HISTORICAL_BATCH)
        .with_columns(pl.col("ct_dts").dt.date().alias("datevalue"))
        .group_by("accountid", "datevalue")
        .agg(pl.col("ct_amt").sum().alias("amount"))
        .sort(["accountid", "datevalue"])
        .with_columns(pl.col("amount").cum_sum().over("accountid").alias("cash"))
    )
    accounts = wh.tables["DimAccount"].select(
        pl.col("AccountID").alias("accountid"),
        "SK_CustomerID",
        "SK_AccountID",
        pl.col("EffectiveDate").alias("account_effective"),
        pl.col("EndDate").alias("account_end"),
    )
    joined = (
        daily.join(date_lookup(wh, "datevalue", "SK_DateID"), on="datevalue")
        .join(accounts, on="accountid")
        .filter((pl.col("datevalue") >= pl.col("account_effective")) & (pl.col("datevalue") < pl.col("account_end")))
    )
    wh.append(
        "FactCashBalances",
        joined.select(
            "SK_CustomerID",
            "SK_AccountID",
            "SK_DateID",
            pl.col("cash").alias("Cash"),
            pl.lit(HISTORICAL_BATCH).alias("BatchID"),
        ),
    )


def holdings_rows(wh: PolarsWarehouse, holdings: pl.DataFrame, batch_id: int) -> pl.DataFrame:
    trades = wh.tables["DimTrade"].select(
        pl.col("TradeID").alias("hh_t_id"),
        "SK_CustomerID",
        "SK_AccountID",
        "SK_SecurityID",
        "SK_CompanyID",
        pl.col("SK_CloseDateID").alias("SK_DateID"),
        pl.col("SK_CloseTimeID").alias("SK_TimeID"),
        pl.col("TradePrice").alias("CurrentPrice"),
    )
    return (
        holdings.filter(pl.col("batchid") == batch_id)
        .join(trades, on="hh_t_id")
        .select(
            pl.col("hh_h_t_id").alias("TradeID"),
            pl.col("hh_t_id").alias("CurrentTradeID"),
            "SK_CustomerID",
            "SK_AccountID",
            "SK_SecurityID",
            "SK_CompanyID",
            "SK_DateID",
            "SK_TimeID",
            "CurrentPrice",
            pl.col("hh_after_qty").alias("CurrentHolding"),
            pl.lit(batch_id).alias("BatchID"),
        )
    )


def fact_holdings(wh: PolarsWarehouse, raw: dict[str, pl.DataFrame]) -> None:
    wh.append("FactHoldings", holdings_rows(wh, raw["holding_history"], HISTORICAL_BATCH))


def fact_watches(wh: PolarsWarehouse, raw: dict[str, pl.DataFrame]) -> None:
    watches = (
        raw["watch_history"]
        .filter(pl.col("batchid") == HISTORICAL_BATCH)
        .group_by("w_c_id", "w_s_symb")
        .agg(
            pl.col("w_dts").filter(pl.col("w_action") == "ACTV").min().dt.date().alias("dateplaced"),
            pl.col("w_dts").filter(pl.col("w_action") == "CNCL").max().dt.date().alias("dateremoved"),
        )
    )
    securities = wh.tables["DimSecurity"].select(
        pl.col("Symbol").alias("w_s_symb"),
        "SK_SecurityID",
        pl.col("EffectiveDate").alias("security_effective"),
        pl.col("EndDate").alias("security_end"),
    )
    customers = wh.tables["DimCustomer"].select(
        pl.col("CustomerID").alias("w_c_id"),
        "SK_CustomerID",
        pl.col("EffectiveDate").alias("customer_effective"),
        pl.col("EndDate").alias("customer_end"),
    )
    joined = (
        watches.join(date_lookup(wh, "dateplaced", "SK_DateID_DatePlaced"), on="dateplaced")
        .join(date_lookup(wh, "dateremoved", "SK_DateID_DateRemoved"), on="dateremoved", how="left")
        .join(securities, on="w_s_symb")
        .filter(
            (pl.col("dateplaced") >= pl.col("security_effective")) & (pl.col("dateplaced") < pl.col("security_end"))
        )
        .join(customers, on="w_c_id")
        .filter(
            (pl.col("dateplaced") >= pl.col("customer_effective")) & (pl.col("dateplaced") < pl.col("customer_end"))
        )
    )
    wh.append(
        "FactWatches",
        joined.select(
            "SK_CustomerID",
            "SK_SecurityID",
            "SK_DateID_DatePlaced",
            "SK_DateID_DateRemoved",
            pl.lit(HISTORICAL_BATCH).alias("BatchID"),
        ),
    )


def fact_market_history(wh: PolarsWarehouse, raw: dict[str, pl.DataFrame]) -> None:
    market = (
        raw["daily_market"]
        .filter(pl.col("batchid") == HISTORICAL_BATCH)
        .select("dm_date", "dm_s_symb", "dm_close", "dm_high", "dm_low", "dm_vol")
    )
    windowed = fifty_two_week_window(market)
    securities = wh.tables["DimSecurity"].select(
        pl.col("Symbol").alias("dm_s_symb"),
        "SK_SecurityID",
        "SK_CompanyID",
        "Dividend",
        pl.col("EffectiveDate").alias("security_effective"),
        pl.col("EndDate").alias("security_end"),
    )
    companies = wh.tables["DimCompany"].select("SK_CompanyID", "CompanyID")
    priced = (
        windowed.join(securities, on="dm_s_symb")
        .filter((pl.col("dm_date") >= pl.col("security_effective")) & (pl.col("dm_date") < pl.col("security_end")))
        .join(companies, on="SK_CompanyID")
        .with_columns(pl.col("dm_date").dt.truncate("1q").alias("quarter_start"))
    )
    staging = priced.join(earnings(wh, priced), on=["CompanyID", "quarter_start"], how="left")
    wh.emit(no_earnings_messages(staging, HISTORICAL_BATCH))
    wh.append("FactMarketHistory", market_history_rows(wh, staging, HISTORICAL_BATCH))


HISTORICAL_STEPS = (
    TransformStep("dim_company", "DimCompany", dim_company),
    TransformStep("dim_security", "DimSecurity", dim_security),
    TransformStep("financial", "Financial", financial),
    TransformStep("dim_customer", "DimCustomer", dim_customer),
    TransformStep("dim_account", "DimAccount", dim_account),
    TransformStep("prospect", "Prospect", prospect),
    TransformStep("dim_trade", "DimTrade", dim_trade),
    TransformStep("fact_cash_balances", "FactCashBalances", fact_cash_balances),
    TransformStep("fact_holdings", "FactHoldings", fact_holdings),
    TransformStep("fact_watches", "FactWatches", fact_watches),
    TransformStep("fact_market_history", "FactMarketHistory", fact_market_history),
)
