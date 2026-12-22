from __future__ import annotations

import math
import re
from datetime import datetime, time
from decimal import Decimal
from typing import Any

from benchbox._vendor import sqlglot
from benchbox._vendor.sqlglot import exp
from benchbox.core.tpcds.qualification.row_evidence import Rows

_TOLERANCE = 1e-10
_COMMENTS = r"(?:\s|--[^\n]*(?:\n|$))*"
_TRAILING_SEMICOLON = re.compile(rf";{_COMMENTS}$")
_TRAILING_LIMIT = re.compile(rf"\blimit\s+\d+{_COMMENTS}$", re.IGNORECASE)


def _value(value: Any) -> Any:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime) and value.time() == time():
        return value.date()
    return value


def _comparable(rows: Rows) -> Rows:
    return [tuple(map(_value, row)) for row in rows]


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


def _order_term(node: Any, names: list[str], projections: list[Any]) -> Any:
    if isinstance(node, exp.Literal) and node.is_int:
        return exp.column(f"c{int(node.name) - 1}")
    if not any(projection.is_star for projection in projections):
        for index, projection in enumerate(projections):
            if node == projection.unalias():
                return exp.column(f"c{index}")
    return node.transform(
        lambda part: exp.column(f"c{names.index(part.name.lower())}") if isinstance(part, exp.Column) else part
    )


def ranking_query(sql: str, columns: list[tuple[str, str]]) -> str:
    body = _TRAILING_SEMICOLON.sub("", sql)
    tree = sqlglot.parse_one(body, read="duckdb")
    limit = tree.args.get("limit")
    if isinstance(tree, exp.Subquery) or any(inner is not limit for inner in tree.find_all(exp.Limit)):
        raise ValueError("Unsupported pinned statement shape")
    if limit is not None:
        body, found = _TRAILING_LIMIT.subn("", body)
        if found != 1:
            raise ValueError("Cannot remove the final LIMIT of the pinned statement")
    names = [name.lower() for name, _ in columns]
    order = tree.args.get("order")
    keys: list[str] = []
    terms: list[str] = []
    for ordered in order.expressions if order is not None else ():
        term = ordered.copy()
        term.set("this", _order_term(ordered.this.copy(), names, tree.selects))
        keys.append(f"{term.this.sql('duckdb')} AS k{len(keys)}")
        terms.append(term.sql("duckdb"))
    aliases = ", ".join(f"c{index}" for index in range(len(columns)))
    query = f"SELECT {', '.join(['*', *keys])} FROM (\n{body}\n) AS pinned({aliases})"
    if terms:
        ordering = ", ".join(terms)
        if limit is not None:
            query += f" QUALIFY rank() OVER (ORDER BY {ordering}) <= {2 * int(limit.expression.name)}"
        query += f" ORDER BY {ordering}"
    return query


class Reference:
    def __init__(self, rows: Rows, ranked: Rows, width: int) -> None:
        self._reference = _comparable(rows)
        self._groups: list[Rows] = []
        previous: tuple[Any, ...] | None = None
        for row in _comparable(ranked):
            key = row[width:]
            if previous is None or not _same_row(previous, key):
                self._groups.append([])
            previous = key
            self._groups[-1].append(row[:width])
        if not self.matches(rows):
            raise ValueError("Pinned ORDER BY terms do not reproduce the reference order")

    def matches(self, candidate: Rows) -> bool:
        rows = _comparable(candidate)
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
        rows = _comparable(actual)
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
