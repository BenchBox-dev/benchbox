from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from decimal import Decimal
from itertools import islice
from threading import RLock
from typing import TYPE_CHECKING, Any

from benchbox.core.tpcdi.database_hooks import DatabaseAPIHooks
from benchbox.core.tpcdi.platform_profile import SHARED_APPEND_TABLE

if TYPE_CHECKING:
    import pyarrow as pa

INSERT_BATCH_ROWS = 500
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
_SHARED_APPEND_INSERT = re.compile(rf"\bINSERT\s+INTO\s+{SHARED_APPEND_TABLE}\b", re.IGNORECASE)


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


def chunked(items: Iterator[Any], size: int) -> Iterator[list[Any]]:
    iterator = iter(items)
    while chunk := list(islice(iterator, size)):
        yield chunk


def sql_literal(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, Decimal)):
        return str(value)
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


def bind_named_parameters(sql: str, parameters: Mapping[str, Any]) -> str:
    pieces = []
    position = 0
    for literal in _STRING_LITERAL.finditer(sql):
        pieces.append(_bind_segment(sql[position : literal.start()], parameters))
        pieces.append(literal.group())
        position = literal.end()
    pieces.append(_bind_segment(sql[position:], parameters))
    return "".join(pieces)


def _bind_segment(segment: str, parameters: Mapping[str, Any]) -> str:
    return _NAMED_PARAMETER.sub(lambda match: sql_literal(parameters[match[1]]), segment)


class SparkSQLTPCDIHooks(DatabaseAPIHooks):
    quote = "`"
    text_type = "STRING"
    table_using = " USING delta"
    column_types: Mapping[str, str] = {"VARCHAR": "STRING", "TIME": "STRING"}

    def __init__(self, adapter: Any) -> None:
        super().__init__(adapter)
        self._shared_append_lock = RLock()

    def staging_suffix(self) -> str:
        return self.table_using

    def execute(self, connection: Any, sql: str, parameters: Mapping[str, Any] | None = None) -> Any:
        if _SHARED_APPEND_INSERT.search(sql):
            with self._shared_append_lock:
                return super().execute(connection, sql, parameters)
        return super().execute(connection, sql, parameters)

    def run(self, raw: Any, sql: str, parameters: Mapping[str, Any] | None = None) -> Rows:
        if parameters:
            sql = bind_named_parameters(sql, parameters)
        return Rows(raw.sql(sql).collect())

    def load_arrow(self, connection: Any, relation: str, table: pa.Table) -> None:
        names = [name.lower() for name in table.column_names]
        self.create_staging_table(connection, relation, [(name, self.text_type) for name in names])
        columns = ", ".join(self.quoted(name) for name in names)
        rows = zip(*(column.to_pylist() for column in table.columns), strict=True)
        for chunk in chunked(rows, INSERT_BATCH_ROWS):
            values = ", ".join(
                "(" + ", ".join("NULL" if value is None else sql_literal(str(value)) for value in row) + ")"
                for row in chunk
            )
            self.execute(connection, f"INSERT INTO {relation} ({columns}) VALUES {values}")

    def clone_table(self, connection: Any, table: str, clone: str) -> None:
        empty = " WHERE 1 = 0" if table.lower() == SHARED_APPEND_TABLE else ""
        self.drop_table(connection, clone)
        self.execute(connection, f"CREATE TABLE {clone}{self.table_using} AS SELECT * FROM {table}{empty}")

    def swap_statement(self, table: str, clone: str) -> str:
        return f"CREATE OR REPLACE TABLE {table}{self.table_using} AS SELECT * FROM {clone}"

    def publish(self, connection: Any, swaps: Mapping[str, str]) -> None:
        with self._shared_append_lock:
            replaced = [table for table in swaps if table.lower() != SHARED_APPEND_TABLE]
            for table in sorted(replaced, key=lambda name: PUBLICATION_ORDER.index(name.lower())):
                self.execute(connection, self.swap_statement(table, swaps[table]))
            for table, clone in swaps.items():
                if table.lower() == SHARED_APPEND_TABLE:
                    self.execute(connection, f"INSERT INTO {table} SELECT * FROM {clone}")
            for clone in swaps.values():
                self.drop_table(connection, clone)
