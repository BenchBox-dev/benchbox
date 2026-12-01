from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from fractions import Fraction
from math import isqrt

INCREMENTAL_TARGET_SECONDS = 1800
_TENTHS_PER_SECOND = 10


def _reported_tenths(elapsed: float) -> int:
    return int((Decimal(str(elapsed)) * _TENTHS_PER_SECOND).to_integral_value(rounding=ROUND_CEILING))


def reported_seconds(elapsed: float) -> float:
    return _reported_tenths(elapsed) / _TENTHS_PER_SECOND


@dataclass(frozen=True)
class TpcdiMetric:
    th: float
    ti1: float
    ti2: float
    tpc_di_rps: int
    reported: tuple[float, float, float]


def compute_metric(row_counts: tuple[int, int, int], eh: float, ei1: float, ei2: float) -> TpcdiMetric:
    historical, update_1, update_2 = row_counts
    eh_tenths, ei1_tenths, ei2_tenths = (_reported_tenths(elapsed) for elapsed in (eh, ei1, ei2))
    floor_tenths = INCREMENTAL_TARGET_SECONDS * _TENTHS_PER_SECOND
    th = Fraction(historical * _TENTHS_PER_SECOND, eh_tenths)
    ti1 = Fraction(update_1 * _TENTHS_PER_SECOND, max(ei1_tenths, floor_tenths))
    ti2 = Fraction(update_2 * _TENTHS_PER_SECOND, max(ei2_tenths, floor_tenths))
    product = th * min(ti1, ti2)
    return TpcdiMetric(
        th=float(th),
        ti1=float(ti1),
        ti2=float(ti2),
        tpc_di_rps=isqrt(product.numerator // product.denominator),
        reported=(eh_tenths / _TENTHS_PER_SECOND, ei1_tenths / _TENTHS_PER_SECOND, ei2_tenths / _TENTHS_PER_SECOND),
    )
