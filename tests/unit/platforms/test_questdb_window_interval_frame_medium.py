from __future__ import annotations

import pytest

from benchbox.platforms.questdb_rewrites import rewrite_query

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def test_window_moving_frame_questdb_variant_orders_outside_the_range_window():
    from benchbox.core.read_primitives.benchmark import ReadPrimitivesBenchmark

    sql = ReadPrimitivesBenchmark(scale_factor=0.01).get_queries(dialect="questdb")["window_moving_frame"]
    rewritten = rewrite_query(sql)

    assert "RANGE BETWEEN '30' day PRECEDING AND CURRENT ROW" in rewritten
    assert rewritten.index("LIMIT 9223372036854775807") < rewritten.rindex("ORDER BY o_orderdate")
