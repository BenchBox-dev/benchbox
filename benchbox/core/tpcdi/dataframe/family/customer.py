from __future__ import annotations

from datetime import datetime
from functools import reduce
from operator import or_
from typing import Any

from benchbox.core.dataframe.window_spec import OrderKey
from benchbox.core.tpcdi.dataframe.common import ACTIVE_STATUS, INACTIVE_STATUS, OPEN_END, table_schema
from benchbox.core.tpcdi.dataframe.family.context import FamilyContext
from benchbox.core.tpcdi.dataframe.family.staging import (
    CUSTOMER_MGMT,
    CUSTOMER_RAW,
    PROSPECT_RAW,
    source_column,
)
from benchbox.core.tpcdi.dataframe.family.steps import (
    HISTORY_ORDER,
    LATEST_ORDER,
    PhaseInputs,
    TableChange,
    _surrogate_key,
    _target,
)

_NAME_FIELDS = ("LastName", "FirstName", "AddressLine1", "AddressLine2", "PostalCode")
_NAME_KEYS = tuple(f"key_{name.lower()}" for name in _NAME_FIELDS)
_DEMOGRAPHICS = ("AgencyID", "CreditRating", "NetWorth", "MarketingNameplate")
_VERSION = ("SK_CustomerID", "IsCurrent", "BatchID", "EffectiveDate", "EndDate")
_CUSTOMER_FIELDS = tuple(name for name in table_schema("DimCustomer").names if name not in _VERSION)
_TAX_IDS = ("nat_tx_id", "lcl_tx_id")
_FILLED_ATTRIBUTES = (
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
)
_FILLED = (*map(source_column, _FILLED_ATTRIBUTES), *_TAX_IDS)
_CUSTOMER_STAGING_FIELDS = tuple(
    name for name in _CUSTOMER_FIELDS if name.lower() in _FILLED_ATTRIBUTES or name == "CustomerID"
)


def name_keys(ctx: FamilyContext, *, canonical: bool = False) -> list[Any]:
    expressions = []
    for name, key in zip(_NAME_FIELDS, _NAME_KEYS, strict=True):
        value = ctx.col(name if canonical else source_column(name.lower()))
        if name == "AddressLine2":
            value = ctx.coalesce(value, ctx.lit(""))
        expressions.append(value.str.to_uppercase().alias(key))
    return expressions


def _customer_alerts(ctx: FamilyContext, rows: Any, batch_id: int, invalid_tier: Any, invalid_dob: Any) -> Any:
    col, lit = ctx.col, ctx.lit
    identifier = col(source_column("customerid")).cast_string()
    prefix = lit("C_ID = ").concat_str(ctx.coalesce(identifier, lit("")))
    now = datetime.now()
    alerts = []
    for predicate, text, field, value in (
        (invalid_tier, "Invalid customer tier", ", C_TIER = ", col(source_column("tier"))),
        (invalid_dob, "DOB out of range", ", C_DOB = ", col(source_column("dob"))),
    ):
        values = (
            lit(now),
            lit(batch_id),
            lit("DimCustomer"),
            lit(text),
            lit("Alert"),
            prefix.concat_str(field, ctx.coalesce(value.cast_string(), lit(""))),
        )
        alerts.append(
            rows.filter(predicate).select(
                *[
                    _target(ctx, expr, "DImessages", name)
                    for expr, name in zip(values, table_schema("DImessages").names, strict=True)
                ]
            )
        )
    return ctx.concat(alerts)


def _invalid_dob(ctx: FamilyContext, inputs: PhaseInputs) -> Any:
    day = ctx.lit(inputs.batch_date)
    dob = ctx.col(source_column("dob"))
    return (dob < day.dt.offset_years(-100)) | (dob > day)


def _profiles(ctx: FamilyContext, versions: Any) -> Any:
    col = ctx.col
    statuses = ctx.get_table("StatusType").select(col("ST_ID").alias("status_id"), col("ST_NAME").alias("Status"))
    versions = versions.join(statuses, on="status_id")
    tax_rate = ctx.get_table("TaxRate")
    for key, tax_type in zip(_TAX_IDS, ("National", "Local"), strict=True):
        taxes = tax_rate.select(
            col("TX_ID").alias(key),
            col("TX_NAME").alias(f"{tax_type}TaxRateDesc"),
            col("TX_RATE").alias(f"{tax_type}TaxRate"),
        )
        versions = versions.join(taxes, on=key, how="left")
    gender = col(source_column("gender")).str.to_uppercase()
    return versions.with_columns(
        *[
            (
                ctx.when(gender.is_in(["M", "F"])).then(gender).otherwise(ctx.lit("U"))
                if name == "Gender"
                else col(source_column(name.lower()))
            ).alias(name)
            for name in _CUSTOMER_STAGING_FIELDS
        ]
    )


def _incoming_demographics(ctx: FamilyContext) -> Any:
    return ctx.get_table(PROSPECT_RAW).select(
        *name_keys(ctx), *[ctx.col(source_column(name.lower())).alias(name) for name in _DEMOGRAPHICS]
    )


def _revisions(ctx: FamilyContext, rows: Any, batch_id: int, effective: Any, end: Any) -> Any:
    return rows.select(
        *[_target(ctx, ctx.col(name), "DimCustomer", name) for name in _CUSTOMER_FIELDS],
        _target(ctx, _surrogate_key(effective, ctx.col("CustomerID")), "DimCustomer", "SK_CustomerID"),
        _target(ctx, end == ctx.lit(OPEN_END), "DimCustomer", "IsCurrent"),
        _target(ctx, ctx.lit(batch_id), "DimCustomer", "BatchID"),
        _target(ctx, effective, "DimCustomer", "EffectiveDate"),
        _target(ctx, end, "DimCustomer", "EndDate"),
    ).select(*table_schema("DimCustomer").names)


def historical(ctx: FamilyContext, inputs: PhaseInputs) -> list[TableChange]:
    col, lit = ctx.col, ctx.lit
    rows = ctx.get_table(CUSTOMER_MGMT)
    action = col("actiontype")
    tier = col(source_column("tier"))
    invalid = ~tier.is_in([1, 2, 3])
    invalid_tier = ((action == lit("NEW")) & (tier.is_null() | invalid)) | (
        (action == lit("UPDCUST")) & tier.is_not_null() & invalid
    )
    alerts = _customer_alerts(
        ctx, rows, inputs.batch_id, invalid_tier, action.is_in(["NEW", "UPDCUST"]) & _invalid_dob(ctx, inputs)
    )
    key = (source_column("customerid"),)
    versions = rows.filter(action.is_in(["NEW", "UPDCUST", "INACT"])).with_columns(
        col("update_ts").cast_date().alias("effectivedate"),
        ctx.when(action == lit("INACT")).then(lit(INACTIVE_STATUS)).otherwise(lit(ACTIVE_STATUS)).alias("status_id"),
        *[ctx.ordered_last_non_null(name, HISTORY_ORDER, key).alias(name) for name in _FILLED],
    )
    versions = versions.with_columns(
        ctx.coalesce(ctx.ordered_lead("effectivedate", HISTORY_ORDER, key), lit(OPEN_END)).alias("enddate")
    ).filter(col("effectivedate") < col("enddate"))
    joined = _profiles(ctx, versions.with_columns(*name_keys(ctx))).join(
        _incoming_demographics(ctx), on=list(_NAME_KEYS), how="left"
    )
    added = _revisions(ctx, joined, inputs.batch_id, col("effectivedate"), col("enddate"))
    return [TableChange("DimCustomer", append=added, messages=alerts)]


def _demographics_for_updates(ctx: FamilyContext, incoming: Any) -> tuple[Any, Any]:
    col, lit = ctx.col, ctx.lit
    batch = incoming.with_columns(lit(1).alias("source_rank"))
    stored = ctx.get_table("Prospect").select(
        *name_keys(ctx, canonical=True), *[col(name) for name in _DEMOGRAPHICS], lit(2).alias("source_rank")
    )
    order = (OrderKey("source_rank"), OrderKey("AgencyID", descending=True, nulls_last=True))

    def choose(values: Any) -> Any:
        return (
            values.with_columns(ctx.ordered_row_number(order, _NAME_KEYS).alias("rank"))
            .filter(col("rank") == 1)
            .select(*_NAME_KEYS, *_DEMOGRAPHICS)
        )

    return choose(ctx.concat([batch, stored])), choose(batch)


def incremental(ctx: FamilyContext, inputs: PhaseInputs) -> list[TableChange]:
    col, lit = ctx.col, ctx.lit
    incoming = ctx.get_table(CUSTOMER_RAW)
    tier = col(source_column("tier"))
    alerts = _customer_alerts(
        ctx, incoming, inputs.batch_id, tier.is_null() | ~tier.is_in([1, 2, 3]), _invalid_dob(ctx, inputs)
    )
    latest = incoming.with_columns(
        ctx.ordered_row_number(LATEST_ORDER, (source_column("customerid"),)).alias("rank")
    ).filter(col("rank") == 1)
    demographics, batch = _demographics_for_updates(ctx, _incoming_demographics(ctx))
    changes = _profiles(
        ctx, latest.with_columns(col(source_column("status")).alias("status_id"), *name_keys(ctx))
    ).join(demographics, on=list(_NAME_KEYS), how="left")
    current = ctx.get_table("DimCustomer")
    batch_names = [f"batch_{name}" for name in _DEMOGRAPHICS]
    prospect_only = (
        current.filter(col("IsCurrent"))
        .join(
            latest.select(col(source_column("customerid")).alias("staged_customer")),
            left_on="CustomerID",
            right_on="staged_customer",
            how="anti",
        )
        .with_columns(*name_keys(ctx, canonical=True))
        .join(
            batch.select(
                *_NAME_KEYS,
                *[
                    col(name).alias(incoming_name)
                    for name, incoming_name in zip(_DEMOGRAPHICS, batch_names, strict=True)
                ],
            ),
            on=list(_NAME_KEYS),
        )
        .filter(
            reduce(
                or_,
                (
                    ~col(name).eq_null_safe(col(incoming_name))
                    for name, incoming_name in zip(_DEMOGRAPHICS, batch_names, strict=True)
                ),
            )
        )
        .with_columns(
            *[col(incoming_name).alias(name) for name, incoming_name in zip(_DEMOGRAPHICS, batch_names, strict=True)]
        )
    )
    day = lit(inputs.batch_date)
    revisions = _revisions(
        ctx,
        ctx.concat(
            [
                frame.select(*[_target(ctx, col(name), "DimCustomer", name) for name in _CUSTOMER_FIELDS])
                for frame in (changes, prospect_only)
            ]
        ),
        inputs.batch_id,
        day,
        lit(OPEN_END),
    )
    affected = revisions.select(col("CustomerID").alias("changed_id")).unique().with_columns(lit(True).alias("changed"))
    retiring = col("IsCurrent") & col("changed").is_not_null()
    retire = {
        "IsCurrent": ctx.when(retiring).then(lit(False)).otherwise(col("IsCurrent")),
        "EndDate": ctx.when(retiring).then(day).otherwise(col("EndDate")),
    }
    retired = current.join(affected, left_on="CustomerID", right_on="changed_id", how="left").select(
        *[
            _target(ctx, retire[name] if name in retire else col(name), "DimCustomer", name)
            for name in table_schema("DimCustomer").names
        ]
    )
    return [TableChange("DimCustomer", replace=retired, append=revisions, messages=alerts)]
