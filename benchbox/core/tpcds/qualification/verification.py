from __future__ import annotations

import math
import re
from datetime import datetime, time
from decimal import Decimal
from typing import Any

from benchbox.core.tpcds.qualification.row_evidence import Rows
from benchbox.utils.dialect_utils import split_ranking_clauses

_TOLERANCE = 1e-10
_COMMENTS = r"(?:\s|--[^\n]*(?:\n|$))*"
_TRAILING_SEMICOLON = re.compile(rf";{_COMMENTS}$")
_TRAILING_LIMIT = re.compile(rf"\blimit\s+\d+{_COMMENTS}$", re.IGNORECASE)


def _value(value: Any, strip_strings: bool) -> Any:
    if isinstance(value, str):
        return value.strip() if strip_strings else value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime) and value.time() == time():
        return value.date()
    return value


def _comparable(rows: Rows, strip_strings: bool) -> Rows:
    return [tuple(_value(value, strip_strings) for value in row) for row in rows]


def _same_cell(left: Any, right: Any) -> bool:
    if type(left) is int and type(right) is int:
        return left == right
    if type(left) in (int, float) and type(right) in (int, float):
        tiny = max(abs(left), abs(right)) < _TOLERANCE
        return math.isclose(left, right, rel_tol=_TOLERANCE, abs_tol=_TOLERANCE if tiny else 0.0)
    return type(left) is type(right) and left == right


def _same_row(left: tuple[Any, ...], right: tuple[Any, ...]) -> bool:
    return len(left) == len(right) and all(map(_same_cell, left, right))


def _sort_key(row: tuple[Any, ...]) -> tuple[tuple[str, Any], ...]:
    return tuple(("number", value) if type(value) in (int, float) else (type(value).__name__, value) for value in row)


def _contained(rows: Rows, pool: Rows) -> bool:
    if len(rows) > len(pool):
        return False
    if len(rows) == len(pool):
        rows, pool = sorted(rows, key=_sort_key), sorted(pool, key=_sort_key)
        if all(map(_same_row, rows, pool)):
            return True
    owner: dict[int, int] = {}
    for row in range(len(rows)):
        pending = [row]
        previous: dict[int, int] = {}
        reached: dict[int, int] = {}
        for source in pending:
            for target, value in enumerate(pool):
                if target in previous or not _same_row(rows[source], value):
                    continue
                previous[target] = source
                if target not in owner:
                    while True:
                        source = previous[target]
                        owner[target] = source
                        if source == row:
                            break
                        target = reached[source]
                    break
                partner = owner[target]
                reached[partner] = target
                pending.append(partner)
            else:
                continue
            break
        else:
            return False
    return True


def ranking_query(sql: str, columns: list[tuple[str, str]]) -> str:
    body = _TRAILING_SEMICOLON.sub("", sql)
    limit, keys, terms = split_ranking_clauses(body, [name.lower() for name, _ in columns])
    if limit is not None:
        body, found = _TRAILING_LIMIT.subn("", body)
        if found != 1:
            raise ValueError("Cannot remove the final LIMIT of the pinned statement")
    selected = ", ".join(["*", *(f"{key} AS k{index}" for index, key in enumerate(keys))])
    aliases = ", ".join(f"c{index}" for index in range(len(columns)))
    query = f"SELECT {selected} FROM (\n{body}\n) AS pinned({aliases})"
    if terms:
        ordering = ", ".join(terms)
        if limit is not None:
            query += f" QUALIFY rank() OVER (ORDER BY {ordering}) <= {2 * limit}"
        query += f" ORDER BY {ordering}"
    return query


class Reference:
    def __init__(self, rows: Rows, ranked: Rows, width: int, *, strip_strings: bool = True) -> None:
        self._strip_strings = strip_strings
        self._reference = _comparable(rows, strip_strings)
        self._groups: list[Rows] = []
        previous: tuple[Any, ...] | None = None
        for row in _comparable(ranked, strip_strings):
            key = row[width:]
            if previous is None or not _same_row(previous, key):
                self._groups.append([])
            previous = key
            self._groups[-1].append(row[:width])
        if not self.matches(rows):
            raise ValueError("Pinned ORDER BY terms do not reproduce the reference order")

    def matches(self, candidate: Rows) -> bool:
        rows = _comparable(candidate, self._strip_strings)
        if len(rows) != len(self._reference):
            return False
        start = 0
        for pool in self._groups:
            if start >= len(rows):
                break
            end = min(start + len(pool), len(rows))
            if not _contained(rows[start:end], pool):
                return False
            start = end
        return start == len(rows)

    def locate(self, actual: Rows, columns: list[tuple[str, str]]) -> dict[str, Any]:
        rows = _comparable(actual, self._strip_strings)
        if len(rows) != len(self._reference):
            return {"kind": "row_count", "row": min(len(rows), len(self._reference))}
        position = 0
        for pool in self._groups:
            for row in rows[position : position + len(pool)]:
                if not any(_same_row(row, other) for other in pool):
                    expected = self._reference[position]
                    column = next((i for i, (a, b) in enumerate(zip(expected, row)) if not _same_cell(a, b)), None)
                    if column is None:
                        return {"kind": "column_count", "row": position}
                    return {"kind": "value", "row": position, "column": column, "column_name": columns[column][0]}
                position += 1
        return {"kind": "multiplicity"}
