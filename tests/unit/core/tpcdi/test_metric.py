from __future__ import annotations

import pytest

from benchbox.core.tpcdi.metric import compute_metric

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]


@pytest.mark.parametrize(
    ("rows", "elapsed", "reported", "throughputs", "rps"),
    [
        (
            (4_539_962, 19_900, 19_855),
            (61.23, 4.07, 3.91),
            (61.3, 4.1, 4.0),
            (4_539_962 / 61.3, 19_900 / 1800, 19_855 / 1800),
            903,
        ),
        (
            (1_000_000, 50_000, 60_000),
            (100.04, 1200.0, 2400.01),
            (100.1, 1200.0, 2400.1),
            (1_000_000 / 100.1, 50_000 / 1800, 60_000 / 2400.1),
            499,
        ),
        (
            (2_000_000, 3_600_000, 3_600_000),
            (500.0, 3600.0, 3599.99),
            (500.0, 3600.0, 3600.0),
            (4000.0, 1000.0, 1000.0),
            2000,
        ),
    ],
)
def test_throughput_rounds_times_up_then_floors_updates(rows, elapsed, reported, throughputs, rps):
    metric = compute_metric(rows, *elapsed)

    assert metric.reported == reported
    assert (metric.th, metric.ti1, metric.ti2) == pytest.approx(throughputs)
    assert metric.tpc_di_rps == rps


def test_metric_truncation_does_not_round_up_to_a_perfect_square():
    root = 100_000_000
    metric = compute_metric((root * root - 1, 1800, 1800), 1.0, 1.0, 1.0)

    assert metric.tpc_di_rps == root - 1
