from __future__ import annotations

import csv
import re
from collections.abc import Iterator, Mapping, Sequence
from datetime import date, datetime, time
from decimal import Decimal
from itertools import islice
from threading import Lock
from typing import TYPE_CHECKING, Any

from benchbox.core.tpcdi.hooks import TPCDIHooks
from benchbox.core.tpcdi.platform_profile import SHARED_APPEND_TABLE
from benchbox.core.tpcdi.schema import CORE_TABLES

if TYPE_CHECKING:
    import pyarrow as pa

    from benchbox.core.tpcdi.etl.ingest_spec import IngestSpec

TPCDI_BENCHMARK_ID = "tpcdi"
FILENAME_COLUMN = "filename"
CSV_FIELD_LIMIT = 1 << 27
_NAMED_PARAMETER = re.compile(r"(?<![:\w]):([A-Za-z_]\w*)")
_STRING_LITERAL = re.compile(r"'(?:[^']|'')*'")
_DECIMAL = re.compile(r"^DECIMAL\((\d+),\s*(\d+)\)$")
_TRUE = frozenset({"1", "true", "t", "yes"})
_FALSE = frozenset({"0", "false", "f", "no"})
_NO_QUOTE = "\x01"


def chunked(items: Iterator[Any] | Sequence[Any], size: int) -> Iterator[list[Any]]:
    iterator = iter(items)
    while chunk := list(islice(iterator, size)):
        yield chunk


class HookSession:
    def __init__(self, connection: Any, *, hooks: DatabaseAPIHooks, visibility: bool = False, owned: bool = False):
        self.connection = connection
        self._hooks = hooks
        self.visibility = visibility
        self._owned = owned

    def execute(self, sql: str, parameters: Mapping[str, Any] | None = None) -> Any:
        return self._hooks.execute(self, sql, parameters)

    def cursor(self) -> Any:
        return self.connection.cursor()

    def close(self) -> None:
        if self._owned:
            self.connection.close()


def unwrap(connection: Any) -> Any:
    return connection.connection if isinstance(connection, HookSession) else connection


class Rows:
    def __init__(self, rows: Sequence[Sequence[Any]]):
        self._rows = [tuple(row) for row in rows]
        self._position = 0

    def fetchone(self) -> tuple[Any, ...] | None:
        if self._position >= len(self._rows):
            return None
        self._position += 1
        return self._rows[self._position - 1]

    def fetchall(self) -> list[tuple[Any, ...]]:
        remaining = self._rows[self._position :]
        self._position = len(self._rows)
        return remaining

    def close(self) -> None:
        return None


def bind_named_parameters(sql: str, parameters: Mapping[str, Any], *, backslash_escapes: bool = False) -> str:
    if not parameters:
        return sql
    pieces = []
    position = 0
    for literal in _STRING_LITERAL.finditer(sql):
        pieces.append(_bind_segment(sql[position : literal.start()], parameters, backslash_escapes))
        pieces.append(literal.group())
        position = literal.end()
    pieces.append(_bind_segment(sql[position:], parameters, backslash_escapes))
    return "".join(pieces)


def _bind_segment(segment: str, parameters: Mapping[str, Any], backslash_escapes: bool) -> str:
    return _NAMED_PARAMETER.sub(lambda match: sql_literal(parameters[match[1]], backslash_escapes), segment)


def sql_literal(value: Any, backslash_escapes: bool = False) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, Decimal)):
        return str(value)
    text = str(value)
    if backslash_escapes:
        return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"
    return "'" + text.replace("'", "''") + "'"


def parse_flag(text: str) -> bool:
    lowered = text.strip().lower()
    if lowered in _TRUE:
        return True
    if lowered in _FALSE:
        return False
    raise ValueError(f"{text!r} is not a boolean flag")


def timestamp_text(text: str) -> str:
    return datetime.fromisoformat(text.strip()).isoformat(sep=" ")


def read_csv_rows(path: str, spec: IngestSpec) -> Iterator[list[str | None]]:
    csv.field_size_limit(CSV_FIELD_LIMIT)
    quote = spec.quote or _NO_QUOTE
    escape = spec.escape if spec.escape and spec.escape != quote else None
    with open(path, newline="", encoding="utf-8") as handle:
        reader = csv.reader(
            handle,
            delimiter=spec.delimiter,
            quotechar=quote,
            escapechar=escape,
            doublequote=spec.escape == quote or not spec.escape,
            quoting=csv.QUOTE_MINIMAL if spec.quote else csv.QUOTE_NONE,
        )
        if spec.header:
            next(reader, None)
        width = len(spec.columns)
        for fields in reader:
            if not fields:
                continue
            if len(fields) != width:
                raise ValueError(f"{path} has a row of {len(fields)} fields where {width} are expected")
            yield [
                None if field == (spec.null_string if spec.null_string is not None else "") else field
                for field in fields
            ]


def arrow_type(sql_type: str) -> pa.DataType:
    import pyarrow as pa

    upper = sql_type.upper()
    decimal = _DECIMAL.match(upper)
    if decimal:
        return pa.decimal128(int(decimal[1]), int(decimal[2]))
    if upper.startswith(("VARCHAR", "CHAR")):
        return pa.string()
    return {
        "TIME": pa.time64("us"),
        "BOOLEAN": pa.bool_(),
        "SMALLINT": pa.int16(),
        "INTEGER": pa.int32(),
        "BIGINT": pa.int64(),
        "DATE": pa.date32(),
        "TIMESTAMP": pa.timestamp("us"),
    }[upper]


def arrow_value(value: Any, sql_type: str) -> Any:
    if value is None:
        return None
    upper = sql_type.upper()
    if upper == "BOOLEAN":
        return bool(value)
    if upper == "TIME":
        return value if isinstance(value, time) else time.fromisoformat(str(value).zfill(8))
    if upper == "DATE" and isinstance(value, datetime):
        return value.date()
    if upper == "DATE" and not isinstance(value, date):
        return date.fromisoformat(str(value))
    if upper == "TIMESTAMP" and isinstance(value, str):
        return datetime.fromisoformat(value)
    if upper == "TIMESTAMP" and value.tzinfo is not None:
        return value.replace(tzinfo=None)
    if upper.startswith("DECIMAL") and not isinstance(value, Decimal):
        return Decimal(str(value))
    return value


class DatabaseAPIHooks(TPCDIHooks):
    quote = '"'
    backslash_escapes = False
    native_parameters = False
    materialize_results = False
    staging_create = "CREATE TABLE"
    text_type = "VARCHAR"
    insert_batch_rows = 500
    column_types: Mapping[str, str] = {}

    def __init__(self, adapter: Any) -> None:
        self._adapter = adapter
        self._visibility_lock = Lock()

    def quoted(self, name: str) -> str:
        return self.quote + name.replace(self.quote, self.quote * 2) + self.quote

    def column_type(self, sql_type: str) -> str:
        return self.column_types.get(sql_type.upper(), sql_type)

    def staging_suffix(self, columns: Sequence[str]) -> str:
        return ""

    def open_visibility_connection(self, connection: Any) -> Any:
        return self._adapter.new_stream_connection(connection, benchmark_type=TPCDI_BENCHMARK_ID)

    def shared_visibility_connection(self, connection: Any) -> Any:
        return connection

    def prepare_session(self, connection: Any) -> None:
        return None

    def writer_session(self, connection: Any) -> HookSession:
        return HookSession(unwrap(connection), hooks=self)

    def visibility_session(self, connection: Any) -> HookSession:
        raw = unwrap(connection)
        opened = self.open_visibility_connection(raw)
        return HookSession(opened, hooks=self, visibility=True, owned=opened is not raw)

    def execute(self, connection: Any, sql: str, parameters: Mapping[str, Any] | None = None) -> Any:
        if isinstance(connection, HookSession) and connection.visibility:
            with self._visibility_lock:
                return self.run(connection.connection, sql, parameters)
        return self.run(unwrap(connection), sql, parameters)

    def run(self, raw: Any, sql: str, parameters: Mapping[str, Any] | None = None) -> Any:
        cursor = raw.cursor()
        if parameters and self.native_parameters:
            cursor.execute(sql, dict(parameters))
        else:
            cursor.execute(bind_named_parameters(sql, parameters or {}, backslash_escapes=self.backslash_escapes))
        return Rows(cursor.fetchall()) if self.materialize_results else cursor

    def staging_columns(self, spec: IngestSpec) -> list[tuple[str, str]]:
        columns = [(name.lower(), self.column_type(sql_type)) for name, sql_type in spec.columns]
        if spec.filename:
            columns.append((FILENAME_COLUMN, self.text_type))
        return columns

    def create_staging_table(self, connection: Any, relation: str, columns: Sequence[tuple[str, str]]) -> None:
        definitions = ", ".join(f"{self.quoted(name)} {column_type}" for name, column_type in columns)
        suffix = self.staging_suffix([name for name, _ in columns])
        self.execute(connection, f"{self.staging_create} {relation} ({definitions}){suffix}")

    def value_literal(self, value: str | None, sql_type: str) -> str:
        if value is None:
            return "NULL"
        upper = sql_type.upper()
        if upper == "BOOLEAN":
            return "TRUE" if parse_flag(value) else "FALSE"
        if upper in {"SMALLINT", "INTEGER", "BIGINT"}:
            return str(int(value))
        if upper.startswith("DECIMAL"):
            return str(Decimal(value))
        if upper == "DATE":
            return f"CAST('{date.fromisoformat(value.strip()).isoformat()}' AS DATE)"
        if upper == "TIME" and self.column_type(upper).upper().startswith("TIME"):
            return f"CAST('{value.strip()}' AS TIME)"
        if upper == "TIMESTAMP":
            return f"CAST('{timestamp_text(value)}' AS TIMESTAMP)"
        return sql_literal(value, self.backslash_escapes)

    def insert_rows(self, connection: Any, relation: str, names: Sequence[str], rows: Sequence[str]) -> None:
        columns = ", ".join(self.quoted(name) for name in names)
        self.execute(connection, f"INSERT INTO {relation} ({columns}) VALUES {', '.join(rows)}")

    def copy_file(self, connection: Any, relation: str, spec: IngestSpec, path: str) -> None:
        names = [name.lower() for name, _ in spec.columns]
        types = [sql_type for _, sql_type in spec.columns]
        tagged = [*names, FILENAME_COLUMN] if spec.filename else names
        for chunk in chunked(read_csv_rows(path, spec), self.insert_batch_rows):
            rendered = []
            for fields in chunk:
                values = [self.value_literal(value, sql_type) for value, sql_type in zip(fields, types, strict=True)]
                if spec.filename:
                    values.append(sql_literal(path, self.backslash_escapes))
                rendered.append(f"({', '.join(values)})")
            self.insert_rows(connection, relation, tagged, rendered)

    def load_files(self, connection: Any, relation: str, spec: IngestSpec, paths: Sequence[str]) -> None:
        if not paths:
            raise FileNotFoundError(f"No input matches {spec.parameter}")
        self.create_staging_table(connection, relation, self.staging_columns(spec))
        for path in paths:
            self.copy_file(connection, relation, spec, path)

    def load_arrow(self, connection: Any, relation: str, table: pa.Table) -> None:
        names = [name.lower() for name in table.column_names]
        self.create_staging_table(connection, relation, [(name, self.text_type) for name in names])
        rows = zip(*(column.to_pylist() for column in table.columns), strict=True)
        for chunk in chunked(rows, self.insert_batch_rows):
            literals = [
                "("
                + ", ".join(
                    "NULL" if value is None else sql_literal(str(value), self.backslash_escapes) for value in row
                )
                + ")"
                for row in chunk
            ]
            self.insert_rows(connection, relation, names, literals)

    def clone_statements(self, table: str, clone: str) -> list[str]:
        empty = " WHERE 1 = 0" if table.lower() == SHARED_APPEND_TABLE else ""
        return [f"DROP TABLE IF EXISTS {clone}", f"CREATE TABLE {clone} AS SELECT * FROM {table}{empty}"]

    def clone_table(self, connection: Any, table: str, clone: str) -> None:
        for statement in self.clone_statements(table, clone):
            self.execute(connection, statement)

    def swap_statement(self, table: str, clone: str) -> str:
        raise NotImplementedError(f"{self.platform} has no atomic table replacement")

    def publish(self, connection: Any, swaps: Mapping[str, str]) -> None:
        with self._visibility_lock:
            swapped: list[tuple[str, str]] = []
            try:
                for table, clone in swaps.items():
                    if table.lower() != SHARED_APPEND_TABLE:
                        self.execute(connection, self.swap_statement(table, clone))
                        swapped.append((table, clone))
                for table, clone in swaps.items():
                    if table.lower() == SHARED_APPEND_TABLE:
                        self.execute(connection, f"INSERT INTO {table} SELECT * FROM {clone}")
            except BaseException:
                for table, clone in reversed(swapped):
                    self.execute(connection, self.swap_statement(table, clone))
                raise
            for clone in swaps.values():
                self.drop_table(connection, clone)

    def drop_table(self, connection: Any, table: str) -> None:
        self.execute(connection, f"DROP TABLE IF EXISTS {table}")

    def export_arrow(self, connection: Any, table: str) -> pa.Table:
        import pyarrow as pa

        columns = next(spec["columns"] for spec in CORE_TABLES.values() if spec["name"] == table)
        select = ", ".join(self.quoted(column["name"].lower()) for column in columns)
        rows = self.execute(connection, f"SELECT {select} FROM {table}").fetchall()
        arrays = [
            pa.array(
                [arrow_value(row[position], str(column["type"])) for row in rows],
                type=arrow_type(str(column["type"])),
            )
            for position, column in enumerate(columns)
        ]
        return pa.Table.from_arrays(arrays, names=[column["name"] for column in columns])


PUBLICATION_ORDER = (
    "dimdate",
    "dimtime",
    "dimbroker",
    "dimcompany",
    "dimsecurity",
    "financial",
    "dimcustomer",
    "dimaccount",
    "prospect",
    "dimtrade",
    "factcashbalances",
    "factholdings",
    "factmarkethistory",
    "factwatches",
)


class ReplacingHooks(DatabaseAPIHooks):
    table_using = ""

    def swap_statement(self, table: str, clone: str) -> str:
        return f"CREATE OR REPLACE TABLE {table}{self.table_using} AS SELECT * FROM {clone}"

    def publish(self, connection: Any, swaps: Mapping[str, str]) -> None:
        with self._visibility_lock:
            replaced = [table for table in swaps if table.lower() != SHARED_APPEND_TABLE]
            for table in sorted(replaced, key=lambda name: PUBLICATION_ORDER.index(name.lower())):
                self.execute(connection, self.swap_statement(table, swaps[table]))
            for table, clone in swaps.items():
                if table.lower() == SHARED_APPEND_TABLE:
                    self.execute(connection, f"INSERT INTO {table} SELECT * FROM {clone}")
            for clone in swaps.values():
                self.drop_table(connection, clone)
