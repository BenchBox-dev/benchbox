from __future__ import annotations

import pytest

from benchbox.core.query_catalog import _benchmark_instance

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.fixture(scope="module")
def tpchavoc():
    return _benchmark_instance("tpchavoc")


@pytest.mark.parametrize("dialect", ["postgres", "datafusion"])
def test_tpchavoc_1_v7_count_uses_cardinality(tpchavoc, dialect):
    sql = tpchavoc.get_queries(dialect=dialect)["1_v7"]
    assert sql.endswith("CARDINALITY(quantities) AS count_order FROM aggregated ORDER BY l_returnflag, l_linestatus")
    assert "ARRAY_LENGTH" not in sql
    assert "GROUP BY l_returnflag, l_linestatus" in sql
