from __future__ import annotations

from datetime import datetime
from functools import reduce
from operator import or_
from typing import Any

from benchbox.core.dataframe.window_spec import OrderKey
from benchbox.core.tpcdi.dataframe.common import ACTIVE_STATUS, table_schema
from benchbox.core.tpcdi.dataframe.family.context import FamilyContext
from benchbox.core.tpcdi.dataframe.family.customer import _NAME_KEYS, name_keys
from benchbox.core.tpcdi.dataframe.family.staging import PROSPECT_RAW, SEQUENCE, source_column
from benchbox.core.tpcdi.dataframe.family.steps import PhaseInputs, TableChange, _target

_TABLE = "Prospect"
_COLUMNS = table_schema(_TABLE).names
_FIELDS = tuple(_COLUMNS[5:])


def _flag_customers(ctx: FamilyContext, prospects: Any) -> Any:
    col, lit = ctx.col, ctx.lit
    active = (
        ctx.get_table("StatusType").filter(col("ST_ID") == lit(ACTIVE_STATUS)).select(col("ST_NAME").alias("Status"))
    )
    flags = (
        ctx.get_table("DimCustomer")
        .filter(col("IsCurrent"))
        .join(active, on="Status")
        .select(*name_keys(ctx, canonical=True))
        .unique()
        .with_columns(lit(True).alias("customer_flag"))
    )
    return (
        prospects.with_columns(*name_keys(ctx, canonical=True))
        .join(flags, on=list(_NAME_KEYS), how="left")
        .with_columns(ctx.coalesce(col("customer_flag"), lit(False)).alias("IsCustomer"))
        .select(*_COLUMNS)
    )


def _with_date(ctx: FamilyContext, incoming: Any, inputs: PhaseInputs) -> Any:
    col = ctx.col
    dates = ctx.get_table("DimDate").filter(col("DateValue") == ctx.lit(inputs.batch_date))
    return incoming.join(dates.select(col("SK_DateID").alias("date_id")), how="cross")


def _count_message(ctx: FamilyContext, rows: Any, inputs: PhaseInputs, text: str) -> Any:
    lit = ctx.lit
    values = (lit(datetime.now()), lit(inputs.batch_id), lit(_TABLE), lit(text), lit("Status"), ctx.len().cast_string())
    return rows.select(
        *[
            _target(ctx, value, "DImessages", name)
            for name, value in zip(table_schema("DImessages").names, values, strict=True)
        ]
    )


def _insert(ctx: FamilyContext, rows: Any, inputs: PhaseInputs) -> Any:
    col, lit = ctx.col, ctx.lit
    header = (col(source_column("agencyid")), col("date_id"), col("date_id"), lit(inputs.batch_id), lit(False))
    return rows.select(
        *[
            _target(ctx, value, _TABLE, name)
            for name, value in zip(
                _COLUMNS, (*header, *(col(source_column(name.lower())) for name in _FIELDS)), strict=True
            )
        ]
    )


def historical(ctx: FamilyContext, inputs: PhaseInputs) -> list[TableChange]:
    incoming = _with_date(ctx, ctx.get_table(PROSPECT_RAW), inputs)
    inserted = _flag_customers(ctx, _insert(ctx, incoming, inputs))
    return [TableChange(_TABLE, append=inserted, messages=_count_message(ctx, inserted, inputs, "Inserted rows"))]


def incremental(ctx: FamilyContext, inputs: PhaseInputs) -> list[TableChange]:
    col, lit = ctx.col, ctx.lit
    incoming = ctx.get_table(PROSPECT_RAW)
    stored = ctx.get_table(_TABLE)
    comparison_fields = tuple(f"stored_{name}" for name in _FIELDS)
    keys = stored.select(
        col("AgencyID").alias(source_column("agencyid")),
        lit(True).alias("known"),
        *[col(name).alias(other) for name, other in zip(_FIELDS, comparison_fields, strict=True)],
    )
    compared = _with_date(ctx, incoming, inputs).join(keys, on=source_column("agencyid"), how="left")
    different = reduce(
        or_,
        (
            ~col(source_column(name.lower())).eq_null_safe(col(other))
            for name, other in zip(_FIELDS, comparison_fields, strict=True)
        ),
    )
    changes = compared.with_columns(
        ctx.when(col("known").is_null())
        .then(lit("new"))
        .otherwise(ctx.when(different).then(lit("changed")).otherwise(lit("seen")))
        .alias("kind")
    )
    new = changes.filter(col("kind") == lit("new"))
    changed = changes.filter(col("kind") == lit("changed"))
    seen = changes.filter(col("kind") == lit("seen"))
    order = (OrderKey(SEQUENCE, descending=True),)

    def latest(rows: Any) -> Any:
        return rows.with_columns(ctx.ordered_row_number(order, (source_column("agencyid"),)).alias("rank")).filter(
            col("rank") == 1
        )

    updated = _insert(ctx, latest(changed), inputs)
    record_dates = latest(seen).select(col(source_column("agencyid")), col("date_id").alias("record_date"))
    registrations = ctx.concat(
        [
            updated.select(col("AgencyID").alias("seen_id")),
            record_dates.select(col(source_column("agencyid")).alias("seen_id")),
        ]
    ).unique()
    untouched = stored.join(registrations, left_on="AgencyID", right_on="seen_id", how="anti")
    seen_rows = (
        stored.join(record_dates, left_on="AgencyID", right_on=source_column("agencyid"))
        .with_columns(col("record_date").alias("SK_RecordDateID"))
        .select(*_COLUMNS)
    )
    prospects = _flag_customers(ctx, ctx.concat([untouched, seen_rows, updated, _insert(ctx, new, inputs)]))
    messages = ctx.concat(
        [
            _count_message(ctx, incoming, inputs, "Source rows"),
            _count_message(ctx, new, inputs, "Inserted rows"),
            _count_message(ctx, changed, inputs, "Updated rows"),
        ]
    )
    return [TableChange(_TABLE, replace=prospects, messages=messages)]
