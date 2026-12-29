from __future__ import annotations

import pytest

from benchbox.platforms.questdb_rewrites import rewrite_query

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_decimal_division_compared_with_fractional_literal_uses_decimal_literal():
    sql = "SELECT 1 FROM t WHERE CAST(a AS DECIMAL(17, 2)) / CAST(b AS DECIMAL(17, 2)) < 0.9"
    assert rewrite_query(sql) == (
        "SELECT 1 FROM t WHERE ((CAST(a AS DECIMAL(17, 2))) * 1.000000000000000000m) / CAST(b AS DECIMAL(17, 2)) < 0.9m"
    )


def test_decimal_division_by_nullif_decimal_uses_decimal_literal():
    sql = "SELECT 1 FROM t WHERE CAST(a AS DECIMAL(17, 2)) / NULLIF(CAST(b AS DECIMAL(17, 2)), 0) < 0.9"
    assert rewrite_query(sql) == (
        "SELECT 1 FROM t WHERE ((CAST(a AS DECIMAL(17, 2))) * 1.000000000000000000m) / NULLIF(CAST(b AS DECIMAL(17, 2)), 0) < 0.9m"
    )


def test_literal_on_the_left_and_negative_literals_are_converted():
    assert rewrite_query(
        "SELECT 1 FROM t WHERE 0.5 <= CAST(a AS DECIMAL(7, 2)) AND CAST(a AS DECIMAL(7, 2)) > -0.25"
    ) == ("SELECT 1 FROM t WHERE 0.5m <= CAST(a AS DECIMAL(7, 2)) AND CAST(a AS DECIMAL(7, 2)) > -0.25m")


def test_scaled_decimal_average_remains_an_aggregate_when_expanding_group_by_all():
    sql = "SELECT l_returnflag, AVG(l_discount) AS rate FROM lineitem GROUP BY ALL"
    assert rewrite_query(sql) == "SELECT l_returnflag, AVG(l_discount, 18) AS rate FROM lineitem GROUP BY 1"


def test_average_and_ratio_return_more_than_the_input_scale():
    sql = "SELECT AVG(l_discount), SUM(l_extendedprice) / COUNT(*) FROM lineitem"
    assert rewrite_query(sql) == (
        "SELECT AVG(l_discount, 18), ((SUM(l_extendedprice)) * 1.000000000000000000m) / COUNT(*) FROM lineitem"
    )
    assert "0.5m" in rewrite_query("SELECT 1 FROM t WHERE CAST(a AS DECIMAL(7,2)) / b < 0.5")


def test_non_decimal_comparisons_are_left_unchanged():
    for sql in (
        "SELECT 1 FROM t WHERE c < 0.5",
        "SELECT 1 FROM t WHERE CAST(a AS DECIMAL(7, 2)) < 5",
        "SELECT 1 FROM t WHERE CAST(a AS DOUBLE) < 0.5",
        "SELECT AVG(temperature), SUM(x) / COUNT(*) FROM t",
    ):
        assert rewrite_query(sql) == sql
