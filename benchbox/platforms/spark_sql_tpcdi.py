from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from decimal import Decimal
from itertools import islice
from threading import RLock
from typing import TYPE_CHECKING, Any

from benchbox.core.tpcdi.platform_profile import SHARED_APPEND_TABLE
from benchbox.platforms.shadow_publication_tpcdi import Rows, ShadowPublicationHooks, bind_named_parameters

if TYPE_CHECKING:
    import pyarrow as pa

INSERT_BATCH_ROWS = 500
_SHARED_APPEND_INSERT = re.compile(rf"\bINSERT\s+INTO\s+{SHARED_APPEND_TABLE}\b", re.IGNORECASE)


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


class SparkSQLTPCDIHooks(ShadowPublicationHooks):
    quote = "`"
    text_type = "STRING"
    table_using = " USING delta"
    column_types: Mapping[str, str] = {"VARCHAR": "STRING", "TIME": "STRING"}

    def __init__(self, adapter: Any) -> None:
        super().__init__(adapter)
        self._shared_append_lock = RLock()

    def staging_suffix(self, columns: Sequence[str]) -> str:
        return self.table_using

    def execute(self, connection: Any, sql: str, parameters: Mapping[str, Any] | None = None) -> Any:
        if _SHARED_APPEND_INSERT.search(sql):
            with self._shared_append_lock:
                return super().execute(connection, sql, parameters)
        return super().execute(connection, sql, parameters)

    def run(self, raw: Any, sql: str, parameters: Mapping[str, Any] | None = None) -> Rows:
        if parameters:
            sql = bind_named_parameters(sql, parameters, sql_literal)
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

    def restore_point(self, connection: Any, table: str) -> int:
        return self.execute(connection, f"DESCRIBE HISTORY {table} LIMIT 1").fetchone()[0]

    def restore_statement(self, table: str, point: int) -> str:
        return f"RESTORE TABLE {table} TO VERSION AS OF {point}"

    def publish(self, connection: Any, swaps: Mapping[str, str]) -> None:
        with self._shared_append_lock:
            super().publish(connection, swaps)
