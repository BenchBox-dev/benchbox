from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from benchbox.core.tpcdi.database_hooks import DatabaseAPIHooks
from benchbox.core.tpcdi.platform_profile import SHARED_APPEND_TABLE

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

    def close(self) -> None:
        return None


def bind_named_parameters(sql: str, parameters: Mapping[str, Any], literal: Callable[[Any], str]) -> str:
    def bind(segment: str) -> str:
        return _NAMED_PARAMETER.sub(lambda match: literal(parameters[match[1]]), segment)

    pieces = []
    position = 0
    for quoted_text in _STRING_LITERAL.finditer(sql):
        pieces += [bind(sql[position : quoted_text.start()]), quoted_text.group()]
        position = quoted_text.end()
    return "".join(pieces) + bind(sql[position:])


class ShadowPublicationHooks(DatabaseAPIHooks):
    table_using = ""

    def clone_table(self, connection: Any, table: str, clone: str) -> None:
        empty = " WHERE 1 = 0" if table.lower() == SHARED_APPEND_TABLE else ""
        self.drop_table(connection, clone)
        self.execute(connection, f"CREATE TABLE {clone}{self.table_using} AS SELECT * FROM {table}{empty}")

    def swap_statement(self, table: str, clone: str) -> str:
        return f"CREATE OR REPLACE TABLE {table}{self.table_using} AS SELECT * FROM {clone}"

    def swap(self, connection: Any, table: str, clone: str) -> None:
        self.execute(connection, self.swap_statement(table, clone))

    def restore_point(self, connection: Any, table: str) -> int:
        raise NotImplementedError(f"{self.platform} cannot restore {table}")

    def restore_statement(self, table: str, point: int) -> str:
        raise NotImplementedError(f"{self.platform} cannot restore {table}")

    def publish(self, connection: Any, swaps: Mapping[str, str]) -> None:
        replaced = [table for table in swaps if table.lower() != SHARED_APPEND_TABLE]
        restorable: list[tuple[str, int]] = []
        try:
            for table in sorted(replaced, key=lambda name: PUBLICATION_ORDER.index(name.lower())):
                restorable.append((table, self.restore_point(connection, table)))
                self.swap(connection, table, swaps[table])
            for table, clone in swaps.items():
                if table.lower() == SHARED_APPEND_TABLE:
                    self.execute(connection, f"INSERT INTO {table} SELECT * FROM {clone}")
        except BaseException:
            for table, point in reversed(restorable):
                self.execute(connection, self.restore_statement(table, point))
            raise
        for clone in swaps.values():
            self.drop_table(connection, clone)
