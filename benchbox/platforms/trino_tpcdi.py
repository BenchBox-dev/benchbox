from __future__ import annotations

import csv
import re
from collections.abc import Iterator, Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from itertools import islice
from typing import TYPE_CHECKING, Any

from benchbox.core.tpcdi.database_hooks import FILENAME_COLUMN, DatabaseAPIHooks, quoted, unwrap
from benchbox.core.tpcdi.platform_profile import SHARED_APPEND_TABLE

if TYPE_CHECKING:
    import pyarrow as pa

    from benchbox.core.tpcdi.etl.ingest_spec import IngestSpec

INSERT_BATCH_ROWS = 500
CSV_FIELD_LIMIT = 1 << 27
NO_QUOTE_CHARACTER = "\x01"
FLAG_LITERALS = dict.fromkeys(("1", "true", "t", "yes"), "TRUE") | dict.fromkeys(("0", "false", "f", "no"), "FALSE")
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
_NAMED_PARAMETER = re.compile(r"(?<![:\w]):([A-Za-z_]\w*)")
_STRING_LITERAL = re.compile(r"'(?:[^']|'')*'")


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


def sql_literal(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, Decimal)):
        return str(value)
    return "'" + str(value).replace("'", "''") + "'"


def bind_named_parameters(sql: str, parameters: Mapping[str, Any]) -> str:
    def bind(segment: str) -> str:
        return _NAMED_PARAMETER.sub(lambda match: sql_literal(parameters[match[1]]), segment)

    pieces = []
    position = 0
    for literal in _STRING_LITERAL.finditer(sql):
        pieces += [bind(sql[position : literal.start()]), literal.group()]
        position = literal.end()
    return "".join(pieces) + bind(sql[position:])


def value_literal(value: str | None, sql_type: str) -> str:
    if value is None:
        return "NULL"
    upper = sql_type.upper()
    if upper == "BOOLEAN":
        return FLAG_LITERALS[value.strip().lower()]
    if upper in {"SMALLINT", "INTEGER", "BIGINT"}:
        return str(int(value))
    if upper.startswith("DECIMAL"):
        return str(Decimal(value))
    if upper == "DATE":
        return f"CAST('{date.fromisoformat(value.strip()).isoformat()}' AS DATE)"
    if upper == "TIME":
        return f"CAST('{value.strip()}' AS TIME)"
    if upper == "TIMESTAMP":
        return f"CAST('{datetime.fromisoformat(value.strip()).isoformat(sep=' ')}' AS TIMESTAMP)"
    return sql_literal(value)


def read_csv_rows(path: str, spec: IngestSpec) -> Iterator[list[str | None]]:
    csv.field_size_limit(CSV_FIELD_LIMIT)
    quote = spec.quote or NO_QUOTE_CHARACTER
    null = spec.null_string or ""
    with open(path, newline="", encoding="utf-8") as handle:
        reader = csv.reader(
            handle,
            delimiter=spec.delimiter,
            quotechar=quote,
            escapechar=spec.escape if spec.escape and spec.escape != quote else None,
            doublequote=spec.escape == quote or not spec.escape,
            quoting=csv.QUOTE_MINIMAL if spec.quote else csv.QUOTE_NONE,
        )
        if spec.header:
            next(reader, None)
        for fields in reader:
            if not fields:
                continue
            if len(fields) != len(spec.columns):
                raise ValueError(f"{path} has a row of {len(fields)} fields where {len(spec.columns)} are expected")
            yield [None if field == null else field for field in fields]


class TrinoTPCDIHooks(DatabaseAPIHooks):
    platform = "trino"

    def open_visibility_connection(self, connection: Any) -> Any:
        return self._adapter._connect_with_params(self._adapter._get_connection_params())

    def execute(self, connection: Any, sql: str, parameters: Mapping[str, Any] | None = None) -> Rows:
        cursor = unwrap(connection).cursor()
        cursor.execute(bind_named_parameters(sql, parameters) if parameters else sql)
        return Rows(cursor.fetchall())

    def _insert(self, connection: Any, relation: str, names: Sequence[str], rows: Iterator[Sequence[str]]) -> None:
        columns = ", ".join(quoted(name) for name in names)
        while chunk := list(islice(rows, INSERT_BATCH_ROWS)):
            values = ", ".join(f"({', '.join(row)})" for row in chunk)
            self.execute(connection, f"INSERT INTO {relation} ({columns}) VALUES {values}")

    def copy_file(self, connection: Any, relation: str, spec: IngestSpec, path: str) -> None:
        names = [name.lower() for name, _ in spec.columns]
        types = [sql_type for _, sql_type in spec.columns]
        tag = [sql_literal(path)] if spec.filename else []
        rows = (
            [*(value_literal(value, sql_type) for value, sql_type in zip(fields, types, strict=True)), *tag]
            for fields in read_csv_rows(path, spec)
        )
        self._insert(connection, relation, [*names, FILENAME_COLUMN] if spec.filename else names, rows)

    def load_arrow(self, connection: Any, relation: str, table: pa.Table) -> None:
        names = [name.lower() for name in table.column_names]
        self.create_staging_table(connection, relation, [(name, self.text_type) for name in names])
        rows = (
            [sql_literal(None if value is None else str(value)) for value in row]
            for row in zip(*(column.to_pylist() for column in table.columns), strict=True)
        )
        self._insert(connection, relation, names, rows)

    def clone_table(self, connection: Any, table: str, clone: str) -> None:
        empty = " WHERE 1 = 0" if table.lower() == SHARED_APPEND_TABLE else ""
        self.drop_table(connection, clone)
        self.execute(connection, f"CREATE TABLE {clone} AS SELECT * FROM {table}{empty}")

    def publish(self, connection: Any, swaps: Mapping[str, str]) -> None:
        replaced = [table for table in swaps if table.lower() != SHARED_APPEND_TABLE]
        for table in sorted(replaced, key=lambda name: PUBLICATION_ORDER.index(name.lower())):
            self.execute(connection, f"CREATE OR REPLACE TABLE {table} AS SELECT * FROM {swaps[table]}")
        for table, clone in swaps.items():
            if table.lower() == SHARED_APPEND_TABLE:
                self.execute(connection, f"INSERT INTO {table} SELECT * FROM {clone}")
        for clone in swaps.values():
            self.drop_table(connection, clone)
