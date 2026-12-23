from __future__ import annotations

import math
import re
from collections.abc import Iterator
from datetime import datetime, time
from decimal import Decimal
from typing import Any

from benchbox.core.tpcds.qualification.row_evidence import Rows
from benchbox.utils.dialect_utils import split_ranking_clauses

_TOLERANCE = 1e-10
_COMMENTS = r"(?:\s|--[^\n]*(?:\n|$))*"
_TRAILING_SEMICOLON = re.compile(rf";{_COMMENTS}$")
_TRAILING_LIMIT = re.compile(rf"\blimit\s+\d+(?:\s+offset\s+(\d+))?{_COMMENTS}$", re.IGNORECASE)


def _value(value: Any, strip_strings: bool, treat_nan_as_null: bool) -> Any:
    if treat_nan_as_null and isinstance(value, float) and math.isnan(value):
        return None
    if isinstance(value, str):
        return value.strip() if strip_strings else value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime) and value.time() == time():
        return value.date()
    return value


def _comparable(rows: Rows, strip_strings: bool, treat_nan_as_null: bool) -> Rows:
    return [tuple(_value(value, strip_strings, treat_nan_as_null) for value in row) for row in rows]


def _same_cell(left: Any, right: Any, tolerance: float = _TOLERANCE) -> bool:
    if type(left) is int and type(right) is int:
        return left == right
    if type(left) in (int, float) and type(right) in (int, float):
        tiny = max(abs(left), abs(right)) < _TOLERANCE
        return math.isclose(left, right, rel_tol=tolerance, abs_tol=tolerance if tiny else 0.0)
    return type(left) is type(right) and left == right


def _same_row(left: tuple[Any, ...], right: tuple[Any, ...], tolerance: float = _TOLERANCE) -> bool:
    return len(left) == len(right) and all(_same_cell(a, b, tolerance) for a, b in zip(left, right))


def _sort_key(row: tuple[Any, ...]) -> tuple[tuple[str, Any], ...]:
    return tuple(("number", value) if type(value) in (int, float) else (type(value).__name__, value) for value in row)


def _exact_pairs(rows: Rows, pool: Rows, tolerance: float) -> dict[int, int]:
    waiting: dict[Any, list[int]] = {}
    owner: dict[int, int] = {}
    try:
        for row, value in enumerate(rows):
            waiting.setdefault(_sort_key(value), []).append(row)
        for target, value in enumerate(pool):
            queue = waiting.get(_sort_key(value))
            if queue and _same_row(rows[queue[-1]], value, tolerance):
                owner[target] = queue.pop()
    except TypeError:
        return {}
    return owner


def _contained(rows: Rows, pool: Rows, tolerance: float) -> bool:
    if len(rows) > len(pool):
        return False
    if len(rows) == len(pool):
        rows, pool = sorted(rows, key=_sort_key), sorted(pool, key=_sort_key)
        if all(_same_row(row, value, tolerance) for row, value in zip(rows, pool)):
            return True
    owner = _exact_pairs(rows, pool, tolerance)
    paired = set(owner.values())
    for row in range(len(rows)):
        if row in paired:
            continue
        pending = [row]
        previous: dict[int, int] = {}
        reached: dict[int, int] = {}
        for source in pending:
            for target, value in enumerate(pool):
                if target in previous or not _same_row(rows[source], value, tolerance):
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
            query += f" QUALIFY rank() OVER (ORDER BY {ordering}) <= {2 * (limit + trailing_offset(sql))}"
        query += f" ORDER BY {ordering}"
    return query


def trailing_offset(sql: str) -> int:
    found = _TRAILING_LIMIT.search(_TRAILING_SEMICOLON.sub("", sql))
    return int(found[1] or 0) if found else 0


class Reference:
    def __init__(
        self,
        rows: Rows,
        ranked: Rows,
        width: int,
        *,
        offset: int = 0,
        strip_strings: bool = True,
        treat_nan_as_null: bool = False,
        tolerance: float = _TOLERANCE,
    ) -> None:
        self._tolerance = tolerance
        self._offset = offset
        self._strip_strings = strip_strings
        self._treat_nan_as_null = treat_nan_as_null
        self._reference = self._normalized(rows)
        self._groups: list[Rows] = []
        previous: tuple[Any, ...] | None = None
        first: tuple[Any, ...] = ()
        for row in self._normalized(ranked):
            key = row[width:]
            if previous is None or not (_same_row(previous, key) or _same_row(first, key, tolerance)):
                self._groups.append([])
                first = key
            previous = key
            self._groups[-1].append(row[:width])
        if not self.matches(rows):
            raise ValueError("Pinned ORDER BY terms do not reproduce the reference order")

    def _normalized(self, rows: Rows) -> Rows:
        return _comparable(rows, self._strip_strings, self._treat_nan_as_null)

    def _slots(self, size: int) -> Iterator[tuple[Rows, int, int]]:
        position = -self._offset
        for pool in self._groups:
            start, position = max(position, 0), position + len(pool)
            if start >= size:
                return
            if position > 0:
                yield pool, start, min(position, size)

    def matches(self, candidate: Rows) -> bool:
        rows = self._normalized(candidate)
        if len(rows) != len(self._reference):
            return False
        covered = 0
        for pool, start, end in self._slots(len(rows)):
            if not _contained(rows[start:end], pool, self._tolerance):
                return False
            covered = end
        return covered == len(rows)

    def locate(self, actual: Rows, columns: list[tuple[str, str]]) -> dict[str, Any]:
        rows = self._normalized(actual)
        if len(rows) != len(self._reference):
            return {"kind": "row_count", "row": min(len(rows), len(self._reference))}
        for pool, start, end in self._slots(len(rows)):
            for position, row in enumerate(rows[start:end], start):
                if not any(_same_row(row, other, self._tolerance) for other in pool):
                    expected = self._reference[position]
                    cells = enumerate(zip(expected, row))
                    column = next((i for i, (a, b) in cells if not _same_cell(a, b, self._tolerance)), None)
                    if column is None:
                        return {"kind": "column_count", "row": position}
                    return {"kind": "value", "row": position, "column": column, "column_name": columns[column][0]}
        return {"kind": "multiplicity"}
