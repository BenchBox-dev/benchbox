from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date

import pyarrow as pa
import pyarrow.compute as pc

from benchbox.core.tpcdi.schema import CORE_TABLES

OPEN_END = date(9999, 12, 31)
EPOCH_1800 = date(1800, 1, 1)
ACTIVE_STATUS = "ACTV"
INACTIVE_STATUS = "INAC"
INITIALIZATION_BATCH = 0

_DECIMAL = re.compile(r"DECIMAL\((\d+),\s*(\d+)\)")
_SIMPLE_TYPES: dict[str, pa.DataType] = {
    "BIGINT": pa.int64(),
    "INTEGER": pa.int32(),
    "SMALLINT": pa.int16(),
    "BOOLEAN": pa.bool_(),
    "DATE": pa.date32(),
    "TIME": pa.time64("ns"),
    "TIMESTAMP": pa.timestamp("us"),
}

MessageSink = Callable[[pa.Table], None]


@dataclass(frozen=True)
class StepIdentity:
    name: str
    table: str


@dataclass(frozen=True)
class TransformStep(StepIdentity):
    run: Callable[..., None]


def arrow_type(sql_type: str) -> pa.DataType:
    base = sql_type.upper()
    if base in _SIMPLE_TYPES:
        return _SIMPLE_TYPES[base]
    if match := _DECIMAL.fullmatch(base):
        return pa.decimal128(int(match.group(1)), int(match.group(2)))
    if base.startswith("VARCHAR"):
        return pa.large_string()
    raise ValueError(f"no Arrow type for SQL type {sql_type!r}")


def table_schema(table: str) -> pa.Schema:
    return pa.schema([(column["name"], arrow_type(column["type"])) for column in CORE_TABLES[table]["columns"]])


def empty_table(table: str) -> pa.Table:
    return table_schema(table).empty_table()


def conform(data: pa.Table, table: str) -> pa.Table:
    schema = table_schema(table)
    if data.schema.equals(schema):
        return data
    lowered = {name.lower(): name for name in schema.names}
    renamed = data.rename_columns([lowered[name.lower()] for name in data.column_names]).select(schema.names)
    for index, (source, target) in enumerate(zip(renamed.schema, schema, strict=True)):
        if pa.types.is_time(target.type) and (pa.types.is_string(source.type) or pa.types.is_large_string(source.type)):
            clock = pc.strptime(renamed[index], "%H:%M:%S", unit="ns")
            renamed = renamed.set_column(index, target, pc.cast(clock, target.type))
    return renamed.cast(schema)


@dataclass
class Warehouse:
    sink: MessageSink
    tables: dict[str, pa.Table] = field(default_factory=dict)
    batch_dates: pa.Table = field(
        default_factory=lambda: pa.schema([("batchdate", pa.date32()), ("batchid", pa.int32())]).empty_table()
    )
    pending: dict[str, list[pa.Table] | None] = field(default_factory=dict)

    def emit(self, messages: pa.Table) -> None:
        if messages.num_rows:
            self.sink(messages)

    def rows(self, table: str) -> int:
        return self.tables[table].num_rows

    def replace(self, table: str, data: pa.Table) -> None:
        self.tables[table] = conform(data, table)
        self.pending[table] = None

    def append(self, table: str, data: pa.Table) -> None:
        conformed = conform(data, table)
        current = self.tables[table]
        self.tables[table] = pa.concat_tables([current, conformed]) if current.num_rows else conformed
        if table not in self.pending:
            self.pending[table] = [conformed]
        elif (queued := self.pending[table]) is not None:
            queued.append(conformed)

    def take_pending(self) -> dict[str, pa.Table | None]:
        pending, self.pending = self.pending, {}
        return {table: None if tables is None else pa.concat_tables(tables) for table, tables in pending.items()}
