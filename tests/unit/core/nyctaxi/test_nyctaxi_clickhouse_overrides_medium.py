from __future__ import annotations

import pytest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


def _bench():
    from benchbox.core.nyctaxi.benchmark import NYCTaxiBenchmark

    return NYCTaxiBenchmark()


def test_trips_by_dow_clickhouse_uses_todayofweek():
    q = _bench().get_queries(dialect="clickhouse")["trips-by-day-of-week"]
    assert "toDayOfWeek(" in q, f"Expected toDayOfWeek(), got:\n{q}"
    assert "EXTRACT" not in q.upper(), f"Must not use EXTRACT for ClickHouse, got:\n{q}"
