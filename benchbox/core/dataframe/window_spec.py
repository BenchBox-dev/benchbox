from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, NamedTuple


@dataclass(frozen=True)
class OrderKey:
    column: str
    descending: bool = False
    nulls_last: bool = True


class CalendarAggregate(NamedTuple):
    kind: Literal["max", "min"]
    column: str
