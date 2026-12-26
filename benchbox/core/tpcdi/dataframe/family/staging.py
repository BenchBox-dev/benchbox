from __future__ import annotations

from collections.abc import Iterator, Sequence, Set
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv
import pyarrow.parquet as pq

from benchbox.core.tpcdi import xml_client
from benchbox.core.tpcdi.dataframe.common import arrow_type, table_schema
from benchbox.core.tpcdi.dataframe.family.context import FamilyContext
from benchbox.core.tpcdi.etl.ingest_spec import FINWIRE_PATTERN, IngestSpec, parse_ingest_spec, resolve_paths
from benchbox.core.tpcdi.etl.staging import INGEST_DIR, IngestStep
from benchbox.core.tpcdi.schema import CORE_TABLES

SEQUENCE = "_seq"
CUSTOMER_MGMT = "CustomerMgmtRaw"
ACCOUNT_RAW = "AccountRaw"
DAILY_MARKET = "DailyMarketRaw"
CUSTOMER_RAW = "CustomerRaw"
PROSPECT_RAW = "ProspectRaw"
FINWIRE = "FinWire"
CUSTOMER_MGMT_COLUMNS = (
    ("customerid", "BIGINT"),
    ("accountid", "BIGINT"),
    ("brokerid", "BIGINT"),
    ("taxid", "VARCHAR"),
    ("accountdesc", "VARCHAR"),
    ("taxstatus", "SMALLINT"),
    ("lastname", "VARCHAR"),
    ("firstname", "VARCHAR"),
    ("middleinitial", "VARCHAR"),
    ("gender", "VARCHAR"),
    ("tier", "SMALLINT"),
    ("dob", "DATE"),
    ("addressline1", "VARCHAR"),
    ("addressline2", "VARCHAR"),
    ("postalcode", "VARCHAR"),
    ("city", "VARCHAR"),
    ("stateprov", "VARCHAR"),
    ("country", "VARCHAR"),
    ("email1", "VARCHAR"),
    ("email2", "VARCHAR"),
    ("lcl_tx_id", "VARCHAR"),
    ("nat_tx_id", "VARCHAR"),
    ("actiontype", "VARCHAR"),
    ("update_ts", "TIMESTAMP"),
)
PHONE_PREFIXES = ("phone1", "phone2", "phone3")
PHONE_FIELDS = tuple(f"{prefix}_{part}" for prefix in PHONE_PREFIXES for part in ("ctry", "area", "local", "ext"))

IngestResult = tuple[str, str, int]


def source_column(name: str) -> str:
    return f"src_{name}"


def staged_name(name: str, table: str) -> str:
    feeds = {column.lower() for column in table_schema(table).names}
    return source_column(name) if name in feeds else name


def _sequenced(table: pa.Table, batch_id: int | None) -> pa.Table:
    table = table.append_column(SEQUENCE, pa.array(range(table.num_rows), pa.int64()))
    if batch_id is not None:
        table = table.append_column("batchid", pa.repeat(pa.scalar(batch_id, pa.int32()), table.num_rows))
    return table


def _read_text(source: Path, spec: IngestSpec) -> pa.Table:
    if source.suffix == ".parquet":
        return pq.read_table(source)
    columns = {name: pa.string() for name, _ in spec.columns}
    if source.stat().st_size == 0:
        return pa.schema(columns).empty_table()
    return pacsv.read_csv(
        source,
        read_options=pacsv.ReadOptions(
            column_names=list(columns),
            skip_rows=int(spec.header),
        ),
        parse_options=pacsv.ParseOptions(
            delimiter=spec.delimiter,
            quote_char=spec.quote or False,
            escape_char=spec.escape if spec.escape and spec.escape != spec.quote else False,
        ),
        convert_options=pacsv.ConvertOptions(
            column_types=columns,
            null_values=[spec.null_string] if spec.null_string is not None else [],
            strings_can_be_null=True,
        ),
    )


def read_delimited(
    directory: Path, name: str, source: Path, batch_id: int | None
) -> tuple[pa.Table, tuple[tuple[str, str], ...]]:
    spec = parse_ingest_spec((directory / f"{name}.sql").read_text(encoding="utf-8"))
    assert spec is not None
    paths = resolve_paths(str(source))
    if not paths:
        raise FileNotFoundError(f"No staging files match {source}")
    tables = [_read_text(Path(path), spec) for path in paths]
    text = tables[0] if len(tables) == 1 else pa.concat_tables(tables)
    return _sequenced(text, batch_id), spec.columns


def read_finwire(batch_dir: Path) -> pa.Table:
    records, _ = read_delimited(INGEST_DIR, "finwire", batch_dir / FINWIRE_PATTERN, None)
    records = records.filter(pc.not_equal(records["line"], ""))
    line = records["line"]
    return pa.table(
        {
            "rectype": pc.utf8_slice_codeunits(line, 15, 18),
            "recdate": pc.cast(pc.strptime(pc.utf8_slice_codeunits(line, 0, 8), "%Y%m%d", "s"), pa.date32()),
            "value": pc.utf8_slice_codeunits(line, 18),
            "rects": pc.strptime(pc.utf8_slice_codeunits(line, 0, 15), "%Y%m%d-%H%M%S", "us"),
            SEQUENCE: records[SEQUENCE],
        }
    )


def read_customer_mgmt(source: Path) -> pa.Table:
    sql = (INGEST_DIR / "customer_mgmt.sql").read_text(encoding="utf-8")
    fields = xml_client.parse(sql, resolve_paths(str(source)))
    blanked = {
        name: pc.if_else(pc.equal(fields[name], ""), pa.scalar(None, pa.string()), fields[name])
        for name in (*[name for name, _ in CUSTOMER_MGMT_COLUMNS if name != "update_ts"], *PHONE_FIELDS, "actionts")
    }
    blanked["update_ts"] = blanked.pop("actionts")
    return _sequenced(pa.table(blanked), None)


def typed(ctx: FamilyContext, table: pa.Table, columns: Sequence[tuple[str, str]]) -> Any:
    frame = ctx.from_arrow(table)
    extras = [ctx.col(name) for name in (SEQUENCE, "batchid") if name in table.column_names]
    projected = [
        ctx.parse_text(ctx.col(name), arrow_type(sql_type)).alias(name)
        if pa.types.is_string(table.schema.field(name).type)
        else ctx.col(name)
        for name, sql_type in columns
    ]
    return frame.select(*projected, *extras)


def _phones(ctx: FamilyContext) -> list[Any]:
    col, lit = ctx.col, ctx.lit
    result = []
    for prefix in PHONE_PREFIXES:
        country, area, local, ext = (col(f"{prefix}_{part}") for part in ("ctry", "area", "local", "ext"))
        country_code = (
            ctx.when(country.is_not_null() & area.is_not_null())
            .then(lit("+").concat_str(country, " "))
            .otherwise(lit(""))
        )
        area_code = ctx.when(area.is_not_null()).then(lit("(").concat_str(area, ") ")).otherwise(lit(""))
        result.append(
            ctx.when(local.is_not_null())
            .then(country_code.concat_str(area_code, local, ctx.coalesce(ext, lit(""))))
            .otherwise(lit(None))
            .alias(staged_name(prefix, "DimCustomer"))
        )
    return result


def typed_customer(ctx: FamilyContext, table: pa.Table, columns: Sequence[tuple[str, str]]) -> Any:
    raw = ctx.from_arrow(table)
    projected = [
        ctx.parse_text(ctx.col(name), arrow_type(sql_type)).alias(staged_name(name, "DimCustomer"))
        for name, sql_type in columns
        if name not in PHONE_FIELDS
    ]
    extras = [ctx.col(name) for name in (SEQUENCE, "batchid") if name in table.column_names]
    return raw.select(*projected, *_phones(ctx), *extras).native


def register_prospect(ctx: FamilyContext, batch_dir: Path, batch_id: int) -> IngestResult:
    table, columns = read_delimited(INGEST_DIR, "prospect", batch_dir / "Prospect.csv", batch_id)
    col, lit = ctx.col, ctx.lit
    tags = (
        ("HighValue+", (col("networth") > 1000000) | (col("income") > 200000)),
        ("Expenses+", (col("numberchildren") > 3) | (col("numbercreditcards") > 5)),
        ("Boomer+", col("age") > 45),
        ("MoneyAlert+", (col("income") < 50000) | (col("creditrating") < 600) | (col("networth") < 100000)),
        ("Spender+", (col("numbercars") > 3) | (col("numbercreditcards") > 7)),
        ("Inherited+", (col("age") < 25) & (col("networth") > 1000000)),
    )
    pieces = [ctx.when(condition).then(lit(tag)).otherwise(lit("")) for tag, condition in tags]
    nameplate = pieces[0].concat_str(*pieces[1:]).str.rtrim("+")
    prospect = typed(ctx, table, columns).with_columns(
        ctx.when(nameplate == lit("")).then(lit(None)).otherwise(nameplate).alias("marketingnameplate")
    )
    staged = [*(name for name, _ in columns), "marketingnameplate"]
    extras = [col(name) for name in (SEQUENCE, "batchid")]
    ctx.register_table(
        PROSPECT_RAW,
        prospect.select(*[col(name).alias(staged_name(name, "Prospect")) for name in staged], *extras).native,
    )
    return "prospect", PROSPECT_RAW, table.num_rows


def input_table(step: IngestStep) -> str:
    return f"{step.table}Raw" if step.table in CORE_TABLES else step.table


def register_batch(
    ctx: FamilyContext, batch_dir: Path, batch_id: int, catalog: Sequence[IngestStep], required: Set[str]
) -> Iterator[IngestResult]:
    for step in catalog:
        target = input_table(step)
        if target not in required:
            continue
        source = batch_dir / step.source
        if target == PROSPECT_RAW:
            yield register_prospect(ctx, batch_dir, batch_id)
            continue
        if target == CUSTOMER_MGMT:
            table = read_customer_mgmt(source)
            native = typed_customer(ctx, table, CUSTOMER_MGMT_COLUMNS)
        elif target == FINWIRE:
            table = read_finwire(batch_dir)
            native = ctx.from_arrow(table).native
        else:
            table, columns = read_delimited(step.directory, step.name, source, batch_id)
            native = (
                typed_customer(ctx, table, columns) if target == CUSTOMER_RAW else typed(ctx, table, columns).native
            )
        ctx.register_table(target, native)
        yield step.name, target, table.num_rows
