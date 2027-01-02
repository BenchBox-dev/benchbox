from __future__ import annotations

import pytest

from benchbox.platforms.questdb_rewrites import rewrite_query, rewrite_with_modules

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_decimal_division_compared_with_fractional_literal_uses_decimal_literal():
    sql = "SELECT 1 FROM t WHERE CAST(a AS DECIMAL(17, 2)) / CAST(b AS DECIMAL(17, 2)) < 0.9"
    assert rewrite_query(sql) == (
        "SELECT 1 FROM t WHERE CAST(CAST(a AS DECIMAL(17, 2)) AS DECIMAL(76, 18)) / CAST(b AS DECIMAL(17, 2)) < 0.9m"
    )


def test_decimal_division_by_nullif_decimal_uses_decimal_literal():
    sql = "SELECT 1 FROM t WHERE CAST(a AS DECIMAL(17, 2)) / NULLIF(CAST(b AS DECIMAL(17, 2)), 0) < 0.9"
    assert rewrite_query(sql) == (
        "SELECT 1 FROM t WHERE CAST(CAST(a AS DECIMAL(17, 2)) AS DECIMAL(76, 18)) / NULLIF(CAST(b AS DECIMAL(17, 2)), 0) < 0.9m"
    )


def test_literal_on_the_left_and_negative_literals_are_converted():
    assert rewrite_query(
        "SELECT 1 FROM t WHERE 0.5 <= CAST(a AS DECIMAL(7, 2)) AND CAST(a AS DECIMAL(7, 2)) > -0.25"
    ) == ("SELECT 1 FROM t WHERE 0.5m <= CAST(a AS DECIMAL(7, 2)) AND CAST(a AS DECIMAL(7, 2)) > -0.25m")


def test_scaled_decimal_average_remains_an_aggregate_when_expanding_group_by_all():
    sql = "SELECT l_returnflag, AVG(l_discount) AS rate FROM lineitem GROUP BY ALL"
    assert rewrite_query(sql) == (
        "SELECT l_returnflag, AVG(CAST(l_discount AS DECIMAL(76, 18))) AS rate FROM lineitem GROUP BY 1"
    )


def test_average_and_ratio_return_more_than_the_input_scale():
    sql = "SELECT AVG(l_discount), SUM(l_extendedprice) / COUNT(*) FROM lineitem"
    assert rewrite_query(sql) == (
        "SELECT AVG(CAST(l_discount AS DECIMAL(76, 18))), CAST(SUM(l_extendedprice) AS DECIMAL(76, 18)) / COUNT(*) "
        "FROM lineitem"
    )
    assert "0.5m" in rewrite_query("SELECT 1 FROM t WHERE CAST(a AS DECIMAL(7,2)) / b < 0.5")


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        (
            "SELECT 1 FROM lineitem WHERE l_quantity IN (20, 30.5)",
            "SELECT 1 FROM lineitem WHERE (l_quantity = 20 OR l_quantity = 30.5m)",
        ),
        (
            "SELECT CORR(l_quantity, l_extendedprice), APPROX_PERCENTILE(l_tax, 0.5, 5) FROM lineitem",
            "SELECT CORR(CAST(l_quantity AS DOUBLE), CAST(l_extendedprice AS DOUBLE)), "
            "APPROX_PERCENTILE(CAST(l_tax AS DOUBLE), 0.5, 5) FROM lineitem",
        ),
        (
            "SELECT CAST(SUM(l_extendedprice) AS DOUBLE) / SUM(l_quantity) FROM lineitem",
            "SELECT CAST(SUM(l_extendedprice) AS DOUBLE) / CAST(SUM(l_quantity) AS DOUBLE) FROM lineitem",
        ),
        (
            "SELECT 1 FROM lineitem WHERE CASE WHEN l_tax > 0 THEN CAST(ABS(l_quantity - l_tax) AS DOUBLE) / l_tax "
            "ELSE NULL END > 0.1",
            "SELECT 1 FROM lineitem WHERE CASE WHEN l_tax > 0 THEN CAST(ABS(l_quantity - l_tax) AS DOUBLE) / "
            "CAST(l_tax AS DOUBLE) ELSE NULL END > 0.1",
        ),
        (
            "SELECT CASE WHEN l_tax > 0 THEN CAST(l_quantity AS DOUBLE) / l_tax ELSE 0.0 END FROM lineitem",
            "SELECT CASE WHEN l_tax > 0 THEN CAST(l_quantity AS DOUBLE) / CAST(l_tax AS DOUBLE) ELSE 0.0 END "
            "FROM lineitem",
        ),
        (
            "UPDATE update_ops_orders SET o_totalprice = o_totalprice * 1.1 WHERE o_orderkey = 1",
            "UPDATE update_ops_orders SET o_totalprice = CAST(ROUND(o_totalprice * 1.1m, 2) AS DECIMAL(15, 2)) "
            "WHERE o_orderkey = 1",
        ),
    ],
    ids=["membership", "statistics", "floating ratio", "floating comparison", "floating default", "assignment"],
)
def test_decimal_operands_get_the_type_questdb_requires(sql: str, expected: str) -> None:
    assert rewrite_query(sql) == expected


@pytest.mark.parametrize(
    ("ratio", "expected"),
    [
        ("CAST(b AS DOUBLE PRECISION) / l_quantity", "CAST(b AS DOUBLE) / CAST(l_quantity AS DOUBLE)"),
        ("l_quantity / CAST(b AS DOUBLE PRECISION)", "CAST(l_quantity AS DOUBLE) / CAST(b AS DOUBLE)"),
    ],
)
def test_double_precision_operands_make_a_floating_ratio(ratio: str, expected: str) -> None:
    assert rewrite_query(f"SELECT 1 FROM lineitem WHERE {ratio} > 0.1") == (
        f"SELECT 1 FROM lineitem WHERE {expected} > 0.1"
    )


@pytest.mark.parametrize(
    ("ratio", "expected"),
    [
        (
            "SUM(CAST(l_extendedprice AS DOUBLE PRECISION)) / SUM(l_quantity)",
            "SUM(CAST(l_extendedprice AS DOUBLE)) / CAST(SUM(l_quantity) AS DOUBLE)",
        ),
        (
            "ROUND(MAX(CAST(l_extendedprice AS DOUBLE PRECISION)) OVER (), 2) / l_quantity",
            "ROUND(MAX(CAST(l_extendedprice AS DOUBLE)) OVER (), 2) / CAST(l_quantity AS DOUBLE)",
        ),
    ],
    ids=["aggregate", "window"],
)
def test_wrapped_double_operands_keep_the_comparison_literal_floating(ratio: str, expected: str) -> None:
    assert rewrite_query(f"SELECT 1 FROM lineitem WHERE {ratio} > 0.1") == (
        f"SELECT 1 FROM lineitem WHERE {expected} > 0.1"
    )


@pytest.mark.parametrize(
    ("ratio", "expected"),
    [
        (
            "(SELECT AVG(CAST(l_tax AS DOUBLE PRECISION)) FROM lineitem) / l_quantity",
            "CAST((SELECT AVG(CAST(l_tax AS DOUBLE)) FROM lineitem) AS DECIMAL(76, 18)) / l_quantity",
        ),
        (
            "SUM(CAST(l_tax AS DOUBLE PRECISION)) FILTER (WHERE l_tax > 0) / l_quantity",
            "CAST(SUM(CAST(l_tax AS DOUBLE)) FILTER(WHERE l_tax > 0) AS DECIMAL(76, 18)) / l_quantity",
        ),
    ],
    ids=["subquery", "filter"],
)
def test_operands_the_division_rewrite_treats_as_decimal_keep_a_decimal_literal(ratio: str, expected: str) -> None:
    sql = f"SELECT 1 FROM lineitem WHERE {ratio} > 0.1"
    assert rewrite_with_modules(sql, "decimal_comparison", "double_precision_cast") == (
        f"SELECT 1 FROM lineitem WHERE {expected} > 0.1m"
    )


def test_update_with_integer_operand_rounds_to_the_column_scale():
    sql = "UPDATE update_ops_orders SET o_totalprice = o_totalprice * 2 WHERE o_orderkey = 1"
    assert rewrite_query(sql) == (
        "UPDATE update_ops_orders SET o_totalprice = CAST(ROUND(o_totalprice * 2, 2) AS DECIMAL(15, 2)) "
        "WHERE o_orderkey = 1"
    )


def test_non_decimal_comparisons_are_left_unchanged():
    for sql in (
        "SELECT 1 FROM t WHERE c < 0.5",
        "SELECT 1 FROM t WHERE CAST(a AS DECIMAL(7, 2)) < 5",
        "SELECT 1 FROM t WHERE CAST(a AS DOUBLE) < 0.5",
        "SELECT AVG(temperature), SUM(x) / COUNT(*) FROM t",
        "SELECT CORR(x, y) FROM t WHERE x IN (1, 2.5)",
    ):
        assert rewrite_query(sql) == sql
