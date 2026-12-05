from __future__ import annotations

from dataclasses import dataclass

from benchbox.core.results.corpus_rule import TPCDI_TENTHS_PER_SECOND, tpcdi_reported_tenths, tpcdi_throughputs


def reported_seconds(elapsed: float) -> float:
    return tpcdi_reported_tenths(elapsed) / TPCDI_TENTHS_PER_SECOND


@dataclass(frozen=True)
class TpcdiMetric:
    th: float
    ti1: float
    ti2: float
    tpc_di_rps: int
    reported: tuple[float, float, float]


def compute_metric(row_counts: tuple[int, int, int], eh: float, ei1: float, ei2: float) -> TpcdiMetric:
    tenths = tuple(tpcdi_reported_tenths(elapsed) for elapsed in (eh, ei1, ei2))
    th, ti1, ti2, rps = tpcdi_throughputs(row_counts, tenths)
    return TpcdiMetric(
        th=float(th),
        ti1=float(ti1),
        ti2=float(ti2),
        tpc_di_rps=rps,
        reported=(
            tenths[0] / TPCDI_TENTHS_PER_SECOND,
            tenths[1] / TPCDI_TENTHS_PER_SECOND,
            tenths[2] / TPCDI_TENTHS_PER_SECOND,
        ),
    )
