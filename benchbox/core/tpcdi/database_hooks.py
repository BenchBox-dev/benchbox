from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, time
from decimal import Decimal
from itertools import islice
from typing import TYPE_CHECKING, Any

from benchbox.core.tpcdi.hooks import TPCDIHooks
from benchbox.core.tpcdi.schema import CORE_TABLES

if TYPE_CHECKING:
    import pyarrow as pa

    from benchbox.core.tpcdi.etl.ingest_spec import IngestSpec

TPCDI_BENCHMARK_ID = "tpcdi"
FILENAME_COLUMN = "filename"
_DECIMAL = re.compile(r"^DECIMAL\((\d+),\s*(\d+)\)$")


class HookSession:
    def __init__(self, connection: Any, *, hooks: DatabaseAPIHooks, owned: bool = False):
        self.connection = connection
        self._hooks = hooks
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


INSERT_BATCH_ROWS = 500


_TOKEN = re.compile(r"'(?:[^']|'')*'|(?<![:\w]):([A-Za-z_]\w*)")
_BACKSLASH_TOKEN = re.compile(r"'(?:[^'\\]|''|\\.)*'|(?<![:\w]):([A-Za-z_]\w*)")


def sql_literal(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, Decimal)):
        return str(value)
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


def bind_named_parameters(
    sql: str,
    parameters: Mapping[str, Any],
    literal: Callable[[Any], str] = sql_literal,
    *,
    backslash_escapes: bool = False,
) -> str:
    token = _BACKSLASH_TOKEN if backslash_escapes else _TOKEN
    return token.sub(lambda match: literal(parameters[match[1]]) if match[1] else match[0], sql)


class DatabaseAPIHooks(TPCDIHooks):
    quote = '"'
    staging_create = "CREATE TABLE"
    text_type = "VARCHAR"
    column_types: Mapping[str, str] = {}

    def __init__(self, adapter: Any) -> None:
        self._adapter = adapter

    def quoted(self, name: str) -> str:
        return self.quote + name.replace(self.quote, self.quote * 2) + self.quote

    def column_type(self, sql_type: str) -> str:
        return self.column_types.get(sql_type.upper(), sql_type)

    def staging_suffix(self, columns: Sequence[str]) -> str:
        return ""

    def open_visibility_connection(self, connection: Any) -> Any:
        return self._adapter.new_stream_connection(connection, benchmark_type=TPCDI_BENCHMARK_ID)

    def writer_session(self, connection: Any) -> HookSession:
        return HookSession(unwrap(connection), hooks=self)

    def visibility_session(self, connection: Any) -> HookSession:
        raw = unwrap(connection)
        opened = self.open_visibility_connection(raw)
        return HookSession(opened, hooks=self, owned=opened is not raw)

    def execute(self, connection: Any, sql: str, parameters: Mapping[str, Any] | None = None) -> Any:
        return self.run(unwrap(connection), sql, parameters)

    def run(self, raw: Any, sql: str, parameters: Mapping[str, Any] | None = None) -> Any:
        cursor = raw.cursor()
        if parameters:
            cursor.execute(sql, dict(parameters))
        else:
            cursor.execute(sql)
        return cursor

    def staging_columns(self, spec: IngestSpec) -> list[tuple[str, str]]:
        columns = [(name.lower(), self.column_type(sql_type)) for name, sql_type in spec.columns]
        if spec.filename:
            columns.append((FILENAME_COLUMN, self.text_type))
        return columns

    def create_staging_table(self, connection: Any, relation: str, columns: Sequence[tuple[str, str]]) -> None:
        definitions = ", ".join(f"{self.quoted(name)} {column_type}" for name, column_type in columns)
        suffix = self.staging_suffix([name for name, _ in columns])
        self.execute(connection, f"{self.staging_create} {relation} ({definitions}){suffix}")

    def copy_file(self, connection: Any, relation: str, spec: IngestSpec, path: str) -> None:
        raise NotImplementedError(f"{self.platform} cannot copy {path}")

    def load_files(self, connection: Any, relation: str, spec: IngestSpec, paths: Sequence[str]) -> None:
        if not paths:
            raise FileNotFoundError(f"No input matches {spec.parameter}")
        self.create_staging_table(connection, relation, self.staging_columns(spec))
        self.copy_files(connection, relation, spec, paths)

    def copy_files(self, connection: Any, relation: str, spec: IngestSpec, paths: Sequence[str]) -> None:
        for path in paths:
            self.copy_file(connection, relation, spec, path)

    def insert_arrow(self, connection: Any, relation: str, table: pa.Table) -> None:
        names = [name.lower() for name in table.column_names]
        self.create_staging_table(connection, relation, [(name, self.text_type) for name in names])
        columns = ", ".join(self.quoted(name) for name in names)
        rows = zip(*(column.to_pylist() for column in table.columns), strict=True)
        while chunk := list(islice(rows, INSERT_BATCH_ROWS)):
            values = ", ".join(
                "(" + ", ".join("NULL" if value is None else sql_literal(str(value)) for value in row) + ")"
                for row in chunk
            )
            self.execute(connection, f"INSERT INTO {relation} ({columns}) VALUES {values}")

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
