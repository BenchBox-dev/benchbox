from __future__ import annotations

from datetime import datetime
from typing import Any

from benchbox.core.dataframe.window_spec import OrderKey
from benchbox.core.tpcdi.dataframe.common import OPEN_END, table_schema
from benchbox.core.tpcdi.dataframe.family.context import FamilyContext
from benchbox.core.tpcdi.dataframe.family.staging import FINWIRE, SEQUENCE
from benchbox.core.tpcdi.dataframe.family.steps import PhaseInputs, TableChange, _surrogate_key, _target
from benchbox.core.tpcdi.schema import arrow_type

_RATINGS = [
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
_ORDER = (OrderKey("rects"), OrderKey("record"), OrderKey(SEQUENCE))
_COMPANY_TEXT = {
    "name": (1, 60),
    "status": (71, 4),
    "industryid": (75, 2),
    "sprating": (77, 4),
    "addressline1": (89, 80),
    "addressline2": (169, 80),
    "postalcode": (249, 12),
    "city": (261, 25),
    "stateprov": (286, 20),
    "country": (306, 24),
    "ceo": (330, 46),
    "description": (376, 150),
}
_SEC_TEXT = {
    "symbol": (1, 15),
    "issue": (16, 6),
    "status": (22, 4),
    "name": (26, 70),
    "exchangeid": (96, 6),
}
_FIN_NUMBERS = {
    "FI_YEAR": (1, 4),
    "FI_QTR": (5, 1),
    "FI_REVENUE": (22, 17),
    "FI_NET_EARN": (39, 17),
    "FI_BASIC_EPS": (56, 12),
    "FI_DILUT_EPS": (68, 12),
    "FI_MARGIN": (80, 12),
    "FI_INVENTORY": (92, 17),
    "FI_ASSETS": (109, 17),
    "FI_LIABILITY": (126, 17),
    "FI_OUT_BASIC": (143, 13),
    "FI_OUT_DILUT": (156, 13),
}


def _field(ctx: FamilyContext, start: int, length: int) -> Any:
    return ctx.col("value").str.slice(start - 1, length).str.trim()


def _wire_date(ctx: FamilyContext, start: int) -> Any:
    raw = _field(ctx, start, 8)
    iso = raw.str.slice(0, 4).concat_str("-", raw.str.slice(4, 2), "-", raw.str.slice(6, 2))
    optional = ctx.when(raw != ctx.lit("")).then(iso).otherwise(ctx.lit(None))
    return ctx.parse_text(optional, arrow_type("DATE"))


def _records(ctx: FamilyContext, kind: str) -> Any:
    return ctx.get_table(FINWIRE).filter(ctx.col("rectype") == ctx.lit(kind))


def _with_history(ctx: FamilyContext, rows: Any, key: str) -> Any:
    return rows.with_columns(
        ctx.coalesce(ctx.ordered_lead("effectivedate", _ORDER, (key,)), ctx.lit(OPEN_END)).alias("enddate")
    ).filter(ctx.col("effectivedate") < ctx.col("enddate"))


def _statuses(ctx: FamilyContext) -> Any:
    return ctx.get_table("StatusType").select(ctx.col("ST_ID").alias("status"), ctx.col("ST_NAME").alias("status_name"))


def _warehouse_rows(ctx: FamilyContext, rows: Any, table: str, values: dict[str, Any]) -> Any:
    return rows.select(
        *[
            _target(ctx, values[name] if name in values else ctx.col(name.lower()), table, name)
            for name in table_schema(table).names
        ]
    )


def dim_company(ctx: FamilyContext, inputs: PhaseInputs) -> list[TableChange]:
    col, lit = ctx.col, ctx.lit
    company_id = _field(ctx, 61, 10)
    rows = _records(ctx, "CMP").select(
        col("recdate").alias("effectivedate"),
        "rects",
        col("value").alias("record"),
        SEQUENCE,
        company_id.alias("companyid_text"),
        company_id.cast_int64().alias("companyid"),
        _wire_date(ctx, 81).alias("foundingdate"),
        *[_field(ctx, *bounds).alias(name) for name, bounds in _COMPANY_TEXT.items()],
    )
    rating = col("sprating")
    valid = rating.is_in(_RATINGS)
    data = lit("CO_ID = ").concat_str(col("companyid_text"), ", CO_SP_RATE = ", rating)
    msg = (lit(datetime.now()), lit(inputs.batch_id), lit("DimCompany"), lit("Invalid SPRating"), lit("Alert"), data)
    alerts = rows.filter(~valid).select(
        *[
            _target(ctx, value, "DImessages", name)
            for name, value in zip(table_schema("DImessages").names, msg, strict=True)
        ]
    )
    industries = ctx.get_table("Industry").select(col("IN_ID").alias("industryid"), col("IN_NAME").alias("industry"))
    history = _with_history(ctx, rows, "companyid").join(_statuses(ctx), on="status").join(industries, on="industryid")
    company = _warehouse_rows(
        ctx,
        history,
        "DimCompany",
        {
            "SK_CompanyID": _surrogate_key(col("effectivedate"), col("companyid")),
            "Status": col("status_name"),
            "SPrating": ctx.when(valid).then(rating).otherwise(lit(None)),
            "isLowGrade": ctx.when(valid)
            .then(~(rating.str.starts_with("A") | rating.str.starts_with("BBB")))
            .otherwise(lit(None)),
            "IsCurrent": col("enddate") == lit(OPEN_END),
            "BatchID": lit(inputs.batch_id),
        },
    )
    return [TableChange("DimCompany", append=company, messages=alerts)]


def _join_company(ctx: FamilyContext, rows: Any) -> Any:
    col, lit = ctx.col, ctx.lit
    key = col("companyref")
    numeric = key.str.regex_find(r"^[+-]?[0-9]{1,18}$").is_not_null()
    cik = ctx.when(numeric).then(key).otherwise(lit(None)).cast_int64()
    keyed = rows.with_columns(
        numeric.alias("numeric_key"), ctx.when(numeric).then(cik.cast_string()).otherwise(key).alias("company_key")
    )
    companies = ctx.get_table("DimCompany")
    keys = ctx.concat(
        [
            companies.select(
                lit(by_id).alias("numeric_key"),
                value.alias("company_key"),
                "SK_CompanyID",
                col("EffectiveDate").alias("company_begin"),
                col("EndDate").alias("company_end"),
            )
            for by_id, value in ((True, col("CompanyID").cast_string()), (False, col("Name")))
        ]
    )
    return keyed.join(keys, on=["numeric_key", "company_key"])


def dim_security(ctx: FamilyContext, inputs: PhaseInputs) -> list[TableChange]:
    col, lit = ctx.col, ctx.lit
    rows = _records(ctx, "SEC").select(
        col("recdate").alias("effectivedate"),
        "rects",
        col("value").alias("record"),
        SEQUENCE,
        *[_field(ctx, *bounds).alias(name) for name, bounds in _SEC_TEXT.items()],
        _field(ctx, 102, 13).cast_int64().alias("sharesoutstanding"),
        _wire_date(ctx, 115).alias("firsttrade"),
        _wire_date(ctx, 123).alias("firsttradeonexchange"),
        ctx.parse_text(_field(ctx, 131, 12), arrow_type("DECIMAL(10, 2)")).alias("dividend"),
        _field(ctx, 143, 60).alias("companyref"),
    )
    split = (
        _join_company(ctx, _with_history(ctx, rows, "symbol"))
        .filter((col("company_begin") < col("enddate")) & (col("company_end") > col("effectivedate")))
        .join(_statuses(ctx), on="status")
        .with_columns(
            ctx.greatest(col("effectivedate"), col("company_begin")).alias("split_start"),
            ctx.least(col("enddate"), col("company_end")).alias("split_end"),
        )
        .filter(col("split_start") < col("split_end"))
    )
    order = (OrderKey("split_start"), OrderKey("symbol"), OrderKey(SEQUENCE), OrderKey("SK_CompanyID"))
    security = _warehouse_rows(
        ctx,
        split,
        "DimSecurity",
        {
            "SK_SecurityID": ctx.ordered_row_number(order),
            "SK_CompanyID": col("SK_CompanyID"),
            "Status": col("status_name"),
            "EffectiveDate": col("split_start"),
            "EndDate": col("split_end"),
            "IsCurrent": col("split_end") == lit(OPEN_END),
            "BatchID": lit(inputs.batch_id),
        },
    )
    return [TableChange("DimSecurity", append=security)]


def financial(ctx: FamilyContext, inputs: PhaseInputs) -> list[TableChange]:
    col = ctx.col
    schema = table_schema("Financial")
    rows = _records(ctx, "FIN").select(
        "recdate",
        _field(ctx, 169, 60).alias("companyref"),
        _wire_date(ctx, 6).alias("FI_QTR_START_DATE"),
        *[
            ctx.parse_text(_field(ctx, *bounds), schema.field(name).type).alias(name)
            for name, bounds in _FIN_NUMBERS.items()
        ],
    )
    matched = _join_company(ctx, rows).filter(
        (col("recdate") >= col("company_begin")) & (col("recdate") < col("company_end"))
    )
    return [TableChange("Financial", append=matched.select(*schema.names))]
