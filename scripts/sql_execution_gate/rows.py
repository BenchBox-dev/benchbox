from __future__ import annotations

import contextlib
import datetime
import math
import re
from collections import deque
from collections.abc import Sequence
from decimal import Decimal
from fractions import Fraction

_TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\d(?:[ T]\d\d:\d\d:\d\d(?:\.\d{1,6})?)?")
_NUMBER = (int, float, Decimal)
_LAST_EXACT_FLOAT_INTEGER = 2**53
LOOSE = {"rel_tol": 1e-12, "abs_tol": 1e-6}
STRICT = {"rel_tol": 1e-12, "abs_tol": 1e-9}


def _cell(value, strict: bool, untyped: bool):
    if isinstance(value, Decimal) and not value.is_finite():
        return float(value)
    if isinstance(value, (bytes, bytearray)):
        value = bytes(value).decode("utf-8", "replace")
    if strict:
        return value
    if untyped:
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, str) and _TIMESTAMP.fullmatch(value):
            with contextlib.suppress(ValueError):
                value = datetime.datetime.fromisoformat(value)
    if isinstance(value, datetime.datetime) and value.tzinfo is None and value.time() == datetime.time():
        return value.date()
    return value.rstrip(" ") if isinstance(value, str) else value


def _cell_sort_key(cell) -> tuple:
    if cell is None:
        return (0,)
    if isinstance(cell, bool):
        return (1, cell)
    if isinstance(cell, _NUMBER):
        number = float(cell)
        return (2, 1, 0.0) if math.isnan(number) else (2, 0, number)
    return (3, type(cell).__name__, str(cell))


def _sort_key(row: tuple) -> tuple:
    return tuple(map(_cell_sort_key, row))


def _normalised(rows, strict: bool, untyped: bool) -> list[tuple]:
    return [tuple(_cell(cell, strict, untyped) for cell in row) for row in rows]


def _same_cell(left, right, tolerance: dict[str, float]) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if not (isinstance(left, _NUMBER) and isinstance(right, _NUMBER)):
        return left == right
    if isinstance(left, float) or isinstance(right, float):
        inexact = any(isinstance(cell, int) and abs(cell) > _LAST_EXACT_FLOAT_INTEGER for cell in (left, right))
        left, right = float(left), float(right)
        if inexact:
            return left == right
        return (math.isnan(left) and math.isnan(right)) or math.isclose(left, right, **tolerance)
    return left == right or abs(Fraction(left) - Fraction(right)) <= tolerance["abs_tol"]


def _same_row(left: tuple, right: tuple, tolerance: dict[str, float]) -> bool:
    return len(left) == len(right) and all(_same_cell(a, b, tolerance) for a, b in zip(left, right, strict=True))


def _first_unpaired(left: list[tuple], right: list[tuple], tolerance: dict[str, float]) -> tuple[int, int] | None:
    owners = {index: index for index, pair in enumerate(zip(left, right, strict=True)) if _same_row(*pair, tolerance)}
    partners = dict(owners)
    for start in range(len(left)):
        if start in partners:
            continue
        reached: dict[int, int] = {}
        queue = deque([start])
        free = None
        while queue and free is None:
            row = queue.popleft()
            for candidate in range(len(right)):
                if candidate in reached or not _same_row(left[row], right[candidate], tolerance):
                    continue
                reached[candidate] = row
                if candidate not in owners:
                    free = candidate
                    break
                queue.append(owners[candidate])
        if free is None:
            return start, start if start not in owners else next(i for i in range(len(right)) if i not in owners)
        while free is not None:
            row = reached[free]
            previous = partners.get(row)
            owners[free], partners[row] = row, free
            free = previous
    return None


def first_difference(
    left, right, strict: bool = False, *, order_by: Sequence[int] = (), untyped: bool = False
) -> str | None:
    tolerance = STRICT if strict else LOOSE
    left_rows, right_rows = _normalised(left, strict, untyped), _normalised(right, strict, untyped)
    if len(left_rows) != len(right_rows):
        return f"row count {len(left_rows)} != {len(right_rows)}"
    left_sorted, right_sorted = sorted(left_rows, key=_sort_key), sorted(right_rows, key=_sort_key)
    unpaired = _first_unpaired(left_sorted, right_sorted, tolerance)
    if unpaired is not None:
        return f"sorted row {unpaired[0]}: {left_sorted[unpaired[0]]!r} != {right_sorted[unpaired[1]]!r}"
    for index, pair in enumerate(zip(left_rows, right_rows, strict=True)):
        left_key, right_key = (tuple(row[column] for column in order_by) for row in pair)
        if not _same_row(left_key, right_key, tolerance):
            return f"ordered row {index}: ORDER BY key {left_key!r} != {right_key!r}"
    return None


def _cell_is_vacuous(value) -> bool:
    if value is None:
        return True
    return isinstance(value, (bool, int, float, Decimal)) and value == 0


def is_vacuous(rows) -> bool:
    return all(_cell_is_vacuous(cell) for row in rows for cell in row)


def vacuity_detail(rows) -> str:
    if not rows:
        return "no rows"
    return f"{len(rows)} rows, every cell NULL or 0"
