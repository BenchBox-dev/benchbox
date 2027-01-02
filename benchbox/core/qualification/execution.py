from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from benchbox.core.qualification.receipt import sha256_text

Rows = list[tuple[Any, ...]]
Columns = list[tuple[str, str]]
Executor = Callable[[str], tuple[Columns, Rows]]
Prepare = Callable[[str], str]

_DECLARED_TYPE = re.compile(r"[A-Za-z][A-Za-z0-9_, ()]*")
_INFERRED_TYPES: tuple[tuple[type, str], ...] = (
    (bool, "BOOLEAN"),
    (int, "BIGINT"),
    (Decimal, "DECIMAL(38,18)"),
    (float, "DOUBLE"),
    (datetime, "TIMESTAMP"),
    (date, "DATE"),
    (str, "VARCHAR"),
)


def _declared_type(type_code: Any) -> str | None:
    text = str(type_code).strip()
    return text if type_code is not None and _DECLARED_TYPE.fullmatch(text) else None


def infer_result_type(values: Iterable[Any]) -> str:
    sample = next((value for value in values if value is not None), None)
    return next((name for kind, name in _INFERRED_TYPES if isinstance(sample, kind)), "VARCHAR")


def column_types(description: Sequence[Sequence[Any]] | None, rows: Rows) -> Columns:
    width = len(description) if description is not None else len(rows[0]) if rows else 0
    return [
        (
            str(description[position][0]) if description is not None else f"column_{position + 1}",
            (_declared_type(description[position][1]) if description is not None else None)
            or infer_result_type(row[position] for row in rows),
        )
        for position in range(width)
    ]


def submit_unchanged(sql: str) -> str:
    return sql


def prepared_submission(sql: str, prepare: Prepare | None) -> tuple[str, str | None]:
    if prepare is None:
        return sql, None
    submitted = prepare(sql)
    return submitted, sha256_text(submitted)


def cursor_executor(connection: Any) -> Executor:
    def execute(sql: str) -> tuple[Columns, Rows]:
        owned = callable(getattr(connection, "cursor", None))
        cursor = connection.cursor() if owned else connection
        try:
            executed = cursor.execute(sql)
            source = executed if callable(getattr(executed, "fetchall", None)) else cursor
            rows = [tuple(row) for row in source.fetchall()]
            return column_types(getattr(source, "description", None), rows), rows
        finally:
            if owned and callable(getattr(cursor, "close", None)):
                cursor.close()

    return execute


def lookup_executor(runners: Mapping[str, Callable[[], Rows]]) -> Executor:
    def execute(sql: str) -> tuple[Columns, Rows]:
        rows = runners[sql]()
        return column_types(None, rows), rows

    return execute
