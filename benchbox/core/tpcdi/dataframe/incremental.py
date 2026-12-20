from __future__ import annotations

import polars as pl

from benchbox.core.tpcdi.dataframe.common import ACTIVE_STATUS, OPEN_END, TransformStep
from benchbox.core.tpcdi.dataframe.historical import holdings_rows
from benchbox.core.tpcdi.dataframe.polars_support import PolarsWarehouse, conform, count_message, surrogate_key
from benchbox.core.tpcdi.dataframe.shared import (
    CUSTOMER_FIELDS,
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


def _latest(frame: pl.DataFrame, key: str) -> pl.DataFrame:
    return frame.sort("cdc_dsn", descending=True).unique(subset=key, keep="first", maintain_order=True)


def _prospect_values(wh: PolarsWarehouse, raw: dict[str, pl.DataFrame], batch_id: int) -> pl.DataFrame:
    staged = (
        raw["prospect"]
        .filter(pl.col("batchid") == batch_id)
        .with_columns(*name_key_columns("k"), pl.lit(1).alias("source_rank"))
        .select("source_rank", "agencyid", *name_keys("k"), "creditrating", "networth", "marketingnameplate")
    )
    stored = wh.tables["Prospect"].select(
        pl.col("AgencyID").alias("agencyid"),
        pl.col("LastName").alias("lastname"),
        pl.col("FirstName").alias("firstname"),
        pl.col("AddressLine1").alias("addressline1"),
        pl.col("AddressLine2").alias("addressline2"),
        pl.col("PostalCode").alias("postalcode"),
        pl.col("CreditRating").alias("creditrating"),
        pl.col("NetWorth").alias("networth"),
        pl.col("MarketingNameplate").alias("marketingnameplate"),
    )
    stored = stored.with_columns(*name_key_columns("k"), pl.lit(2).alias("source_rank")).select(
        "source_rank", "agencyid", *name_keys("k"), "creditrating", "networth", "marketingnameplate"
    )
    return pl.concat([staged, stored.cast(staged.schema)])


def _distinct_demographics(values: pl.DataFrame, order: list[str], descending: list[bool]) -> pl.DataFrame:
    return values.sort(order, descending=descending, nulls_last=True, maintain_order=True).unique(
        subset=name_keys("k"), keep="first", maintain_order=True
    )


def _customer_updates(wh: PolarsWarehouse, latest: pl.DataFrame, demographics: pl.DataFrame) -> pl.DataFrame:
    taxes = wh.tables["TaxRate"]
    updates = (
        latest.join(status_lookup(wh, "status", "Status"), on="status")
        .join(
            taxes.select(
                pl.col("TX_ID").alias("nat_tx_id"),
                pl.col("TX_NAME").alias("NationalTaxRateDesc"),
                pl.col("TX_RATE").alias("NationalTaxRate"),
            ),
            on="nat_tx_id",
            how="left",
        )
        .join(
            taxes.select(
                pl.col("TX_ID").alias("lcl_tx_id"),
                pl.col("TX_NAME").alias("LocalTaxRateDesc"),
                pl.col("TX_RATE").alias("LocalTaxRate"),
            ),
            on="lcl_tx_id",
            how="left",
        )
        .with_columns(*name_key_columns("k"))
        .join(
            demographics.select(
                *name_keys("k"),
                pl.col("agencyid").alias("AgencyID"),
                pl.col("creditrating").alias("CreditRating"),
                pl.col("networth").alias("NetWorth"),
                pl.col("marketingnameplate").alias("MarketingNameplate"),
            ),
            on=name_keys("k"),
            how="left",
        )
        .select(
            pl.col("customerid").alias("CustomerID"),
            pl.col("taxid").alias("TaxID"),
            "Status",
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
            "NationalTaxRateDesc",
            "NationalTaxRate",
            "LocalTaxRateDesc",
            "LocalTaxRate",
            "AgencyID",
            "CreditRating",
            "NetWorth",
            "MarketingNameplate",
        )
    )
    return updates


def _prospect_only_customers(
    wh: PolarsWarehouse, latest: pl.DataFrame, batch_demographics: pl.DataFrame
) -> pl.DataFrame:
    current = wh.tables["DimCustomer"]
    prospect_only = (
        current.filter(pl.col("IsCurrent") & ~pl.col("CustomerID").is_in(latest["customerid"].implode()))
        .with_columns(
            pl.col("LastName").alias("lastname"),
            pl.col("FirstName").alias("firstname"),
            pl.col("AddressLine1").alias("addressline1"),
            pl.col("AddressLine2").alias("addressline2"),
            pl.col("PostalCode").alias("postalcode"),
        )
        .with_columns(*name_key_columns("k"))
        .join(
            batch_demographics.select(
                *name_keys("k"),
                pl.col("agencyid").alias("batch_agency"),
                pl.col("creditrating").alias("batch_rating"),
                pl.col("networth").alias("batch_worth"),
                pl.col("marketingnameplate").alias("batch_nameplate"),
            ),
            on=name_keys("k"),
        )
        .filter(
            pl.col("batch_agency").ne_missing(pl.col("AgencyID"))
            | pl.col("batch_rating").ne_missing(pl.col("CreditRating"))
            | pl.col("batch_worth").ne_missing(pl.col("NetWorth"))
            | pl.col("batch_nameplate").ne_missing(pl.col("MarketingNameplate"))
        )
        .with_columns(
            pl.col("batch_agency").alias("AgencyID"),
            pl.col("batch_rating").alias("CreditRating"),
            pl.col("batch_worth").alias("NetWorth"),
            pl.col("batch_nameplate").alias("MarketingNameplate"),
        )
        .select(CUSTOMER_FIELDS)
    )
    return prospect_only


def dim_customer(wh: PolarsWarehouse, raw: dict[str, pl.DataFrame], batch_id: int) -> None:
    batch_date = wh.batch_date(batch_id)
    incoming = raw["customer"].filter(pl.col("batchid") == batch_id)
    wh.emit(
        customer_alerts(
            incoming,
            batch_id,
            tier_filter=pl.col("tier").is_null() | ~pl.col("tier").is_in([1, 2, 3]),
            dob_filter=dob_out_of_range(batch_date),
        )
    )
    latest = _latest(incoming, "customerid")
    values = _prospect_values(wh, raw, batch_id)
    demographics = _distinct_demographics(values, ["source_rank", "agencyid"], [False, True])
    batch_demographics = _distinct_demographics(values.filter(pl.col("source_rank") == 1), ["agencyid"], [True])
    updates = _customer_updates(wh, latest, demographics)
    prospect_only = _prospect_only_customers(wh, latest, batch_demographics)
    current = wh.tables["DimCustomer"]
    changes = pl.concat([updates.select(CUSTOMER_FIELDS), prospect_only.cast(updates.select(CUSTOMER_FIELDS).schema)])
    closed = pl.col("IsCurrent") & pl.col("CustomerID").is_in(changes["CustomerID"].implode())
    retired = current.with_columns(
        pl.when(closed).then(pl.lit(False)).otherwise(pl.col("IsCurrent")).alias("IsCurrent"),
        pl.when(closed).then(pl.lit(batch_date)).otherwise(pl.col("EndDate")).alias("EndDate"),
    )
    added = changes.with_columns(
        surrogate_key(pl.lit(batch_date, dtype=pl.Date), pl.col("CustomerID")).alias("SK_CustomerID"),
        pl.lit(True).alias("IsCurrent"),
        pl.lit(batch_id).alias("BatchID"),
        pl.lit(batch_date, dtype=pl.Date).alias("EffectiveDate"),
        pl.lit(OPEN_END).alias("EndDate"),
    )
    wh.replace("DimCustomer", pl.concat([retired, conform(added, "DimCustomer")]))


def dim_account(wh: PolarsWarehouse, raw: dict[str, pl.DataFrame], batch_id: int) -> None:
    batch_date = wh.batch_date(batch_id)
    latest = _latest(raw["account"].filter(pl.col("batchid") == batch_id), "accountid")
    customers = wh.tables["DimCustomer"]
    moves = (
        customers.filter(pl.col("IsCurrent") & (pl.col("BatchID") == batch_id))
        .select(pl.col("CustomerID").alias("customerid"), pl.col("SK_CustomerID").alias("new_sk"))
        .join(
            customers.filter(~pl.col("IsCurrent") & (pl.col("EndDate") == batch_date)).select(
                pl.col("CustomerID").alias("customerid"),
                pl.col("SK_CustomerID").alias("old_sk"),
                pl.col("Status").alias("old_status"),
            ),
            on="customerid",
        )
    )
    brokers = (
        wh.tables["DimBroker"]
        .filter(pl.col("IsCurrent"))
        .select(pl.col("BrokerID").alias("brokerid"), pl.col("SK_BrokerID").alias("sk_brokerid"))
    )
    current_customers = customers.filter(pl.col("IsCurrent")).select(
        pl.col("CustomerID").alias("customerid"), pl.col("SK_CustomerID").alias("sk_customerid")
    )
    updated = (
        latest.join(brokers, on="brokerid")
        .join(current_customers, on="customerid")
        .join(status_lookup(wh, "status", "status_name"), on="status")
        .select(
            "accountid",
            "sk_brokerid",
            "sk_customerid",
            pl.col("status_name").alias("status"),
            "accountdesc",
            "taxstatus",
        )
    )
    cascaded = (
        wh.tables["DimAccount"]
        .filter(pl.col("IsCurrent") & ~pl.col("AccountID").is_in(latest["accountid"].implode()))
        .join(moves, left_on="SK_CustomerID", right_on="old_sk")
        .select(
            pl.col("AccountID").alias("accountid"),
            pl.col("SK_BrokerID").alias("sk_brokerid"),
            pl.col("new_sk").alias("sk_customerid"),
            pl.col("Status").alias("status"),
            pl.col("AccountDesc").alias("accountdesc"),
            pl.col("TaxStatus").alias("taxstatus"),
        )
    )
    inactive = inactive_status_name(wh)
    combined = pl.concat([updated, cascaded.cast(updated.schema)])
    changes = (
        combined.join(
            customers.select(
                pl.col("SK_CustomerID").alias("sk_customerid"),
                pl.col("CustomerID").alias("customerid"),
                pl.col("Status").alias("customer_status"),
            ),
            on="sk_customerid",
        )
        .join(moves.select("customerid", "old_status"), on="customerid", how="left")
        .with_columns(
            pl.when(
                (pl.col("customer_status") == inactive)
                & pl.col("old_status").is_not_null()
                & (pl.col("old_status") != inactive)
            )
            .then(pl.lit(inactive))
            .otherwise(pl.col("status"))
            .alias("status")
        )
    )
    accounts = wh.tables["DimAccount"]
    closed = pl.col("IsCurrent") & pl.col("AccountID").is_in(changes["accountid"].implode())
    retired = accounts.with_columns(
        pl.when(closed).then(pl.lit(False)).otherwise(pl.col("IsCurrent")).alias("IsCurrent"),
        pl.when(closed).then(pl.lit(batch_date)).otherwise(pl.col("EndDate")).alias("EndDate"),
    )
    added = changes.select(
        surrogate_key(pl.lit(batch_date, dtype=pl.Date), pl.col("accountid")).alias("SK_AccountID"),
        pl.col("accountid").alias("AccountID"),
        pl.col("sk_brokerid").alias("SK_BrokerID"),
        pl.col("sk_customerid").alias("SK_CustomerID"),
        pl.col("status").alias("Status"),
        pl.col("accountdesc").alias("AccountDesc"),
        pl.col("taxstatus").alias("TaxStatus"),
        pl.lit(True).alias("IsCurrent"),
        pl.lit(batch_id).alias("BatchID"),
        pl.lit(batch_date, dtype=pl.Date).alias("EffectiveDate"),
        pl.lit(OPEN_END).alias("EndDate"),
    )
    wh.replace("DimAccount", pl.concat([retired, conform(added, "DimAccount")]))


def _flag_current_customers(wh: PolarsWarehouse, merged: pl.DataFrame, columns: list[str]) -> pl.DataFrame:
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
        .select(*name_key_columns("k"))
        .unique()
        .with_columns(pl.lit(True).alias("flag"))
    )
    flagged = (
        merged.with_columns(
            pl.col("LastName").alias("lastname"),
            pl.col("FirstName").alias("firstname"),
            pl.col("AddressLine1").alias("addressline1"),
            pl.col("AddressLine2").alias("addressline2"),
            pl.col("PostalCode").alias("postalcode"),
        )
        .with_columns(*name_key_columns("k"))
        .join(customers, on=name_keys("k"), how="left")
        .with_columns(pl.col("flag").fill_null(False).alias("IsCustomer"))
        .select(columns)
    )
    return flagged


def prospect(wh: PolarsWarehouse, raw: dict[str, pl.DataFrame], batch_id: int) -> None:
    incoming = raw["prospect"].filter(pl.col("batchid") == batch_id)
    wh.emit(count_message(incoming.height, batch_id=batch_id, source="Prospect", text="Source rows"))
    date_id = date_lookup(wh, "batchdate", "date_id").filter(pl.col("batchdate") == wh.batch_date(batch_id))["date_id"][
        0
    ]
    stored = wh.tables["Prospect"]
    stored_fields = {
        "lastname": "LastName",
        "firstname": "FirstName",
        "middleinitial": "MiddleInitial",
        "gender": "Gender",
        "addressline1": "AddressLine1",
        "addressline2": "AddressLine2",
        "postalcode": "PostalCode",
        "city": "City",
        "state": "State",
        "country": "Country",
        "phone": "Phone",
        "income": "Income",
        "numbercars": "NumberCars",
        "numberchildren": "NumberChildren",
        "maritalstatus": "MaritalStatus",
        "age": "Age",
        "creditrating": "CreditRating",
        "ownorrentflag": "OwnOrRentFlag",
        "employer": "Employer",
        "numbercreditcards": "NumberCreditCards",
        "networth": "NetWorth",
        "marketingnameplate": "MarketingNameplate",
    }
    existing = stored.select(
        pl.col("AgencyID").alias("agencyid"),
        pl.lit(True).alias("known"),
        *(pl.col(old).alias(f"t_{new}") for new, old in stored_fields.items()),
    )
    different = pl.any_horizontal(*(pl.col(name).ne_missing(pl.col(f"t_{name}")) for name in stored_fields))
    compared = incoming.join(existing, on="agencyid", how="left").with_columns(
        pl.when(pl.col("known").is_null())
        .then(pl.lit("new"))
        .when(different)
        .then(pl.lit("changed"))
        .otherwise(pl.lit("seen"))
        .alias("change_kind")
    )
    changes = compared.select("agencyid", *stored_fields, "change_kind")
    new = changes.filter(pl.col("change_kind") == "new")
    changed = changes.filter(pl.col("change_kind") == "changed").unique(
        subset="agencyid", keep="last", maintain_order=True
    )
    seen = changes.filter(pl.col("change_kind") == "seen").unique(subset="agencyid", keep="last", maintain_order=True)
    wh.emit(count_message(new.height, batch_id=batch_id, source="Prospect", text="Inserted rows"))
    wh.emit(count_message(changed.height, batch_id=batch_id, source="Prospect", text="Updated rows"))
    touched = pl.col("AgencyID").is_in(changed["agencyid"].implode()) | pl.col("AgencyID").is_in(
        seen["agencyid"].implode()
    )
    untouched = stored.filter(~touched)
    seen_rows = stored.filter(pl.col("AgencyID").is_in(seen["agencyid"].implode())).with_columns(
        pl.lit(date_id, dtype=pl.Int64).alias("SK_RecordDateID")
    )
    changed_rows = changed.join(
        stored.select(pl.col("AgencyID").alias("agencyid"), "IsCustomer"), on="agencyid"
    ).select(
        pl.col("agencyid").alias("AgencyID"),
        pl.lit(date_id).alias("SK_RecordDateID"),
        pl.lit(date_id).alias("SK_UpdateDateID"),
        pl.lit(batch_id).alias("BatchID"),
        "IsCustomer",
        *(pl.col(name).alias(stored_fields[name]) for name in stored_fields),
    )
    new_rows = new.select(
        pl.col("agencyid").alias("AgencyID"),
        pl.lit(date_id).alias("SK_RecordDateID"),
        pl.lit(date_id).alias("SK_UpdateDateID"),
        pl.lit(batch_id).alias("BatchID"),
        pl.lit(False).alias("IsCustomer"),
        *(pl.col(name).alias(stored_fields[name]) for name in stored_fields),
    )
    merged = pl.concat([untouched, seen_rows, conform(changed_rows, "Prospect"), conform(new_rows, "Prospect")])
    flagged = _flag_current_customers(wh, merged, stored.columns)
    wh.replace("Prospect", flagged)


def _created_trades(wh: PolarsWarehouse, resolved: pl.DataFrame, trades: pl.DataFrame, batch_id: int) -> pl.DataFrame:
    securities = (
        wh.tables["DimSecurity"]
        .filter(pl.col("IsCurrent"))
        .select(pl.col("Symbol").alias("t_s_symb"), "SK_SecurityID", pl.col("SK_CompanyID").alias("security_company"))
    )
    accounts = (
        wh.tables["DimAccount"]
        .filter(pl.col("IsCurrent"))
        .select(
            pl.col("AccountID").alias("t_ca_id"),
            pl.col("SK_BrokerID").alias("account_broker"),
            pl.col("SK_CustomerID").alias("account_customer"),
            pl.col("SK_AccountID").alias("account_key"),
        )
    )
    created = (
        resolved.filter(pl.col("create_ts").is_not_null() & ~pl.col("t_id").is_in(trades["TradeID"].implode()))
        .join(date_lookup(wh, "create_date", "SK_CreateDateID"), on="create_date")
        .join(time_lookup(wh, "create_time", "SK_CreateTimeID"), on="create_time")
        .join(securities, on="t_s_symb")
        .join(accounts, on="t_ca_id")
        .select(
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
            pl.lit(batch_id).alias("BatchID"),
        )
    )
    return created


def dim_trade(wh: PolarsWarehouse, raw: dict[str, pl.DataFrame], batch_id: int) -> None:
    incoming = raw["trade"].filter(pl.col("batchid") == batch_id)
    wh.emit(trade_alerts(incoming, batch_id))
    latest = _latest(incoming, "t_id")
    stamps = incoming.group_by("t_id").agg(
        pl.col("t_dts").filter(pl.col("cdc_flag") == "I").min().alias("create_ts"),
        pl.col("t_dts")
        .filter(pl.col("t_st_id").is_in(["CMPT", "CNCL"]))
        .sort_by(pl.col("cdc_dsn").filter(pl.col("t_st_id").is_in(["CMPT", "CNCL"])))
        .last()
        .alias("close_ts"),
    )
    changes = latest.join(stamps, on="t_id").with_columns(
        pl.col("create_ts").dt.date().alias("create_date"),
        pl.col("create_ts").dt.time().alias("create_time"),
        pl.col("close_ts").dt.date().alias("close_date"),
        pl.col("close_ts").dt.time().alias("close_time"),
    )
    types = wh.tables["TradeType"].select(pl.col("TT_ID").alias("t_tt_id"), pl.col("TT_NAME").alias("type_name"))
    resolved = (
        changes.join(status_lookup(wh, "t_st_id", "status_name"), on="t_st_id")
        .join(types, on="t_tt_id")
        .join(date_lookup(wh, "close_date", "SK_CloseDateID"), on="close_date", how="left")
        .join(time_lookup(wh, "close_time", "SK_CloseTimeID"), on="close_time", how="left")
    )
    trades = wh.tables["DimTrade"]
    revised = resolved.select(
        pl.col("t_id").alias("TradeID"),
        pl.col("status_name").alias("new_status"),
        pl.col("type_name").alias("new_type"),
        (pl.col("t_is_cash") == 1).alias("new_cash"),
        pl.col("quantity").alias("new_quantity"),
        pl.col("bidprice").alias("new_bid"),
        pl.col("executedby").alias("new_executedby"),
        pl.col("tradeprice").alias("new_price"),
        pl.col("fee").alias("new_fee"),
        pl.col("commission").alias("new_commission"),
        pl.col("tax").alias("new_tax"),
        pl.col("SK_CloseDateID").alias("new_close_date"),
        pl.col("SK_CloseTimeID").alias("new_close_time"),
        pl.lit(True).alias("hit"),
    )
    joined = trades.join(revised, on="TradeID", how="left")
    hit = pl.col("hit").is_not_null()

    def take(column: str, replacement: str) -> pl.Expr:
        return pl.when(hit).then(pl.col(replacement)).otherwise(pl.col(column)).alias(column)

    updated = joined.with_columns(
        take("Status", "new_status"),
        take("Type", "new_type"),
        take("CashFlag", "new_cash"),
        pl.when(hit)
        .then(pl.col("new_quantity").cast(pl.Decimal(6, 0)))
        .otherwise(pl.col("Quantity"))
        .alias("Quantity"),
        take("BidPrice", "new_bid"),
        take("ExecutedBy", "new_executedby"),
        take("TradePrice", "new_price"),
        take("Fee", "new_fee"),
        take("Commission", "new_commission"),
        take("Tax", "new_tax"),
        pl.when(hit)
        .then(pl.coalesce("new_close_date", "SK_CloseDateID"))
        .otherwise(pl.col("SK_CloseDateID"))
        .alias("SK_CloseDateID"),
        pl.when(hit)
        .then(pl.coalesce("new_close_time", "SK_CloseTimeID"))
        .otherwise(pl.col("SK_CloseTimeID"))
        .alias("SK_CloseTimeID"),
        pl.when(hit).then(pl.lit(batch_id)).otherwise(pl.col("BatchID")).alias("BatchID"),
    ).select(trades.columns)
    created = _created_trades(wh, resolved, trades, batch_id)
    wh.replace("DimTrade", pl.concat([updated, conform(created, "DimTrade")]))


def fact_cash_balances(wh: PolarsWarehouse, raw: dict[str, pl.DataFrame], batch_id: int) -> None:
    daily = (
        raw["cash_transaction"]
        .filter(pl.col("batchid") == batch_id)
        .group_by("accountid")
        .agg(pl.col("ct_amt").sum().alias("amount"))
    )
    accounts = wh.tables["DimAccount"]
    prior = (
        wh.tables["FactCashBalances"]
        .join(accounts.select("SK_AccountID", pl.col("AccountID").alias("accountid")), on="SK_AccountID")
        .filter(pl.col("accountid").is_in(daily["accountid"].implode()))
        .group_by("accountid")
        .agg(pl.col("Cash").sort_by("SK_DateID").last().alias("prior_cash"))
    )
    current = accounts.filter(pl.col("IsCurrent")).select(
        pl.col("AccountID").alias("accountid"), "SK_CustomerID", "SK_AccountID"
    )
    batch_date = wh.batch_date(batch_id)
    date_id = date_lookup(wh, "batchdate", "date_id").filter(pl.col("batchdate") == batch_date)["date_id"][0]
    rows = daily.join(current, on="accountid").join(prior, on="accountid", how="left")
    wh.append(
        "FactCashBalances",
        rows.select(
            "SK_CustomerID",
            "SK_AccountID",
            pl.lit(date_id).alias("SK_DateID"),
            (pl.col("prior_cash").fill_null(0) + pl.col("amount")).alias("Cash"),
            pl.lit(batch_id).alias("BatchID"),
        ),
    )


def fact_holdings(wh: PolarsWarehouse, raw: dict[str, pl.DataFrame], batch_id: int) -> None:
    wh.append("FactHoldings", holdings_rows(wh, raw["holding_history"], batch_id))


def fact_watches(wh: PolarsWarehouse, raw: dict[str, pl.DataFrame], batch_id: int) -> None:
    changes = (
        raw["watch_history"]
        .filter(pl.col("batchid") == batch_id)
        .group_by("w_c_id", "w_s_symb")
        .agg(
            pl.col("w_dts").filter(pl.col("w_action") == "ACTV").min().dt.date().alias("dateplaced"),
            pl.col("w_dts").filter(pl.col("w_action") == "CNCL").max().dt.date().alias("dateremoved"),
        )
    )
    securities = wh.tables["DimSecurity"]
    customers = wh.tables["DimCustomer"]
    inserted = (
        changes.filter(pl.col("dateplaced").is_not_null())
        .join(date_lookup(wh, "dateplaced", "SK_DateID_DatePlaced"), on="dateplaced")
        .join(date_lookup(wh, "dateremoved", "SK_DateID_DateRemoved"), on="dateremoved", how="left")
        .join(
            securities.filter(pl.col("IsCurrent")).select(pl.col("Symbol").alias("w_s_symb"), "SK_SecurityID"),
            on="w_s_symb",
        )
        .join(
            customers.filter(pl.col("IsCurrent")).select(pl.col("CustomerID").alias("w_c_id"), "SK_CustomerID"),
            on="w_c_id",
        )
        .select(
            "SK_CustomerID",
            "SK_SecurityID",
            "SK_DateID_DatePlaced",
            "SK_DateID_DateRemoved",
            pl.lit(batch_id).alias("BatchID"),
        )
    )
    removals = (
        changes.filter(pl.col("dateplaced").is_null())
        .join(date_lookup(wh, "dateremoved", "removed_id"), on="dateremoved")
        .join(customers.select(pl.col("CustomerID").alias("w_c_id"), "SK_CustomerID"), on="w_c_id")
        .join(securities.select(pl.col("Symbol").alias("w_s_symb"), "SK_SecurityID"), on="w_s_symb")
        .select("SK_CustomerID", "SK_SecurityID", "removed_id")
        .unique(subset=["SK_CustomerID", "SK_SecurityID"], keep="last", maintain_order=True)
    )
    wh.append("FactWatches", inserted)
    watches = wh.tables["FactWatches"]
    revised = watches.join(removals, on=["SK_CustomerID", "SK_SecurityID"], how="left")
    due = pl.col("SK_DateID_DateRemoved").is_null() & pl.col("removed_id").is_not_null()
    wh.replace(
        "FactWatches",
        revised.with_columns(
            pl.when(due)
            .then(pl.col("removed_id"))
            .otherwise(pl.col("SK_DateID_DateRemoved"))
            .alias("SK_DateID_DateRemoved"),
            pl.when(due).then(pl.lit(batch_id)).otherwise(pl.col("BatchID")).alias("BatchID"),
        ).select(watches.columns),
    )


def fact_market_history(wh: PolarsWarehouse, raw: dict[str, pl.DataFrame], batch_id: int) -> None:
    batch = (
        raw["daily_market"]
        .filter(pl.col("batchid") == batch_id)
        .select("dm_date", "dm_s_symb", "dm_close", "dm_high", "dm_low", "dm_vol")
        .with_columns(pl.lit(True).alias("in_batch"))
    )
    floor = pl.select(pl.lit(batch["dm_date"].min()).dt.offset_by("-1y")).item()
    history = (
        wh.tables["FactMarketHistory"]
        .join(wh.tables["DimSecurity"].select("SK_SecurityID", pl.col("Symbol").alias("dm_s_symb")), on="SK_SecurityID")
        .join(wh.tables["DimDate"].select("SK_DateID", pl.col("DateValue").alias("dm_date")), on="SK_DateID")
        .filter(pl.col("dm_s_symb").is_in(batch["dm_s_symb"].implode()) & (pl.col("dm_date") > floor))
        .select(
            "dm_date",
            "dm_s_symb",
            pl.lit(None, dtype=batch.schema["dm_close"]).alias("dm_close"),
            pl.col("DayHigh").alias("dm_high"),
            pl.col("DayLow").alias("dm_low"),
            pl.lit(None, dtype=pl.Int64).alias("dm_vol"),
            pl.lit(False).alias("in_batch"),
        )
    )
    windowed = fifty_two_week_window(pl.concat([batch, history.cast(batch.schema)]))
    securities = (
        wh.tables["DimSecurity"]
        .filter(pl.col("IsCurrent"))
        .select(pl.col("Symbol").alias("dm_s_symb"), "SK_SecurityID", "SK_CompanyID", "Dividend")
    )
    priced = (
        windowed.filter(pl.col("in_batch"))
        .join(securities, on="dm_s_symb")
        .join(wh.tables["DimCompany"].select("SK_CompanyID", "CompanyID"), on="SK_CompanyID")
        .with_columns(pl.col("dm_date").dt.truncate("1q").alias("quarter_start"))
    )
    staging = priced.join(earnings(wh, priced), on=["CompanyID", "quarter_start"], how="left")
    wh.emit(no_earnings_messages(staging, batch_id))
    wh.append("FactMarketHistory", market_history_rows(wh, staging, batch_id))


INCREMENTAL_STEPS = (
    TransformStep("dim_customer", "DimCustomer", dim_customer),
    TransformStep("dim_account", "DimAccount", dim_account),
    TransformStep("prospect", "Prospect", prospect),
    TransformStep("dim_trade", "DimTrade", dim_trade),
    TransformStep("fact_cash_balances", "FactCashBalances", fact_cash_balances),
    TransformStep("fact_holdings", "FactHoldings", fact_holdings),
    TransformStep("fact_watches", "FactWatches", fact_watches),
    TransformStep("fact_market_history", "FactMarketHistory", fact_market_history),
)
