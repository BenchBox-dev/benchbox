from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime

import polars as pl

from benchbox.core.tpcdi.schema import CORE_TABLES

OPEN_END = date(9999, 12, 31)
EPOCH_1800 = date(1800, 1, 1)
ACTIVE_STATUS = "ACTV"
INACTIVE_STATUS = "INAC"
INITIALIZATION_BATCH = 0

_DECIMAL = re.compile(r"DECIMAL\((\d+),\s*(\d+)\)")
_SIMPLE_TYPES: dict[str, pl.DataType] = {
    "BIGINT": pl.Int64(),
    "INTEGER": pl.Int32(),
    "SMALLINT": pl.Int16(),
    "BOOLEAN": pl.Boolean(),
    "DATE": pl.Date(),
    "TIME": pl.Time(),
    "TIMESTAMP": pl.Datetime("us"),
}

MessageSink = Callable[[pl.DataFrame], None]


@dataclass(frozen=True)
class StepIdentity:
    name: str
    table: str


@dataclass(frozen=True)
class TransformStep(StepIdentity):
    run: Callable[..., None]


def polars_dtype(sql_type: str) -> pl.DataType:
    base = sql_type.upper()
    if base in _SIMPLE_TYPES:
        return _SIMPLE_TYPES[base]
    if match := _DECIMAL.fullmatch(base):
        return pl.Decimal(int(match.group(1)), int(match.group(2)))
    if base.startswith("VARCHAR"):
        return pl.String()
    raise ValueError(f"no Polars type for SQL type {sql_type!r}")


def table_schema(table: str) -> dict[str, pl.DataType]:
    return {column["name"]: polars_dtype(column["type"]) for column in CORE_TABLES[table]["columns"]}


def empty_table(table: str) -> pl.DataFrame:
    return pl.DataFrame(schema=table_schema(table))


def conform(frame: pl.DataFrame, table: str) -> pl.DataFrame:
    schema = table_schema(table)
    lowered = {name.lower(): name for name in schema}
    renamed = frame.rename({name: lowered[name.lower()] for name in frame.columns})
    return renamed.select([pl.col(name).cast(dtype) for name, dtype in schema.items()])


def surrogate_key(effective: pl.Expr, identifier: pl.Expr) -> pl.Expr:
    return pl.concat_str([effective.dt.strftime("%Y%m%d"), identifier.cast(pl.String)]).cast(pl.Int64)


def blank_to_null(columns: Iterable[str]) -> list[pl.Expr]:
    return [pl.when(pl.col(name) == "").then(None).otherwise(pl.col(name)).alias(name) for name in columns]


def cents(expression: pl.Expr) -> pl.Expr:
    return (expression * 100).cast(pl.Int64)


def half_away_quotient(numerator: pl.Expr, denominator: pl.Expr) -> pl.Expr:
    negative = (numerator < 0) != (denominator < 0)
    magnitude = (2 * numerator.abs() + denominator.abs()) // (2 * denominator.abs())
    return pl.when(negative).then(-magnitude).otherwise(magnitude)


def cents_to_decimal(expression: pl.Expr, precision: int) -> pl.Expr:
    return (expression.cast(pl.Decimal(38, 2)) / pl.lit(100)).cast(pl.Decimal(precision, 2))


def upper_key(column: str) -> pl.Expr:
    return pl.col(column).str.to_uppercase()


def upper_key_blank(column: str) -> pl.Expr:
    return pl.col(column).str.to_uppercase().fill_null("")


def batch_messages(
    frame: pl.DataFrame, *, batch_id: int, source: str, text: str, kind: str, data: pl.Expr
) -> pl.DataFrame:
    return frame.select(
        pl.lit(datetime.now(), dtype=pl.Datetime("us")).alias("MessageDateAndTime"),
        pl.lit(batch_id, dtype=pl.Int32).alias("BatchID"),
        pl.lit(source).alias("MessageSource"),
        pl.lit(text).alias("MessageText"),
        pl.lit(kind).alias("MessageType"),
        data.alias("MessageData"),
    )


def count_message(count: int, *, batch_id: int, source: str, text: str) -> pl.DataFrame:
    return batch_messages(
        pl.DataFrame({"value": [count]}),
        batch_id=batch_id,
        source=source,
        text=text,
        kind="Status",
        data=pl.col("value").cast(pl.String),
    )


@dataclass
class Warehouse:
    sink: MessageSink
    tables: dict[str, pl.DataFrame] = field(default_factory=dict)
    batch_dates: pl.DataFrame = field(
        default_factory=lambda: pl.DataFrame(schema={"batchdate": pl.Date(), "batchid": pl.Int32()})
    )
    finwire: pl.DataFrame | None = None
    pending: dict[str, list[pl.DataFrame] | None] = field(default_factory=dict)

    def emit(self, messages: pl.DataFrame) -> None:
        if messages.height:
            self.sink(messages)

    def batch_date(self, batch_id: int) -> date:
        return self.batch_dates.filter(pl.col("batchid") == batch_id)["batchdate"][0]

    def status_name(self, status_id: str) -> str:
        return self.tables["StatusType"].filter(pl.col("ST_ID") == status_id)["ST_NAME"][0]

    def replace(self, table: str, frame: pl.DataFrame) -> None:
        self.tables[table] = conform(frame, table)
        self.pending[table] = None

    def append(self, table: str, frame: pl.DataFrame) -> None:
        conformed = conform(frame, table)
        current = self.tables[table]
        self.tables[table] = pl.concat([current, conformed]) if current.height else conformed
        if table not in self.pending:
            self.pending[table] = [conformed]
        elif (queued := self.pending[table]) is not None:
            queued.append(conformed)

    def take_pending(self) -> dict[str, pl.DataFrame | None]:
        pending, self.pending = self.pending, {}
        return {table: None if frames is None else pl.concat(frames) for table, frames in pending.items()}
