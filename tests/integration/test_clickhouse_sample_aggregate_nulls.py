from __future__ import annotations

import math

import pytest

from benchbox.platforms.clickhouse import ClickHouseLocalClient
from benchbox.platforms.clickhouse.query_rewrites import rewrite_query_for_clickhouse
from tests.utilities.optional_engines import require_chdb

pytestmark = [pytest.mark.integration, pytest.mark.medium]

chdb = require_chdb()

DATA = (
    "WITH t AS (SELECT 1 AS g, CAST(2.0 AS Nullable(Float64)) AS x "
    "UNION ALL SELECT 2, 2.0 UNION ALL SELECT 2, 4.0 "
    "UNION ALL SELECT 3, NULL UNION ALL SELECT 3, NULL "
    "UNION ALL SELECT 4, 5.0 UNION ALL SELECT 4, NULL) "
)


def _rows(sql: str) -> dict[int, tuple]:
    client = ClickHouseLocalClient()
    return {int(row[0]): tuple(row[1:]) for row in client.execute(rewrite_query_for_clickhouse(sql))}


@pytest.mark.parametrize("aggregate", ["STDDEV_SAMP", "VAR_SAMP", "STDDEV", "VARIANCE"])
def test_groups_below_two_non_null_rows_return_null(aggregate: str):
    rows = _rows(f"{DATA}SELECT g, {aggregate}(x) FROM t GROUP BY g")
    assert rows[1] == (None,)
    assert rows[3] == (None,)
    assert rows[4] == (None,)
    assert rows[2][0] is not None and not math.isnan(rows[2][0])


@pytest.mark.parametrize("aggregate", ["STDDEV_SAMP", "VAR_SAMP"])
def test_unrewritten_clickhouse_returns_nan_for_a_one_row_group(aggregate: str):
    plain = ClickHouseLocalClient().execute(f"{DATA}SELECT {aggregate}(x) FROM t WHERE g = 1")
    assert math.isnan(next(iter(plain))[0])


def test_two_row_group_keeps_the_sample_values():
    rows = _rows(f"{DATA}SELECT g, STDDEV_SAMP(x), VAR_SAMP(x) FROM t GROUP BY g")
    assert rows[2] == pytest.approx((math.sqrt(2.0), 2.0))


def test_population_aggregates_are_unchanged():
    rows = _rows(f"{DATA}SELECT g, STDDEV_POP(x) FROM t GROUP BY g")
    assert rows[1] == (0.0,)
