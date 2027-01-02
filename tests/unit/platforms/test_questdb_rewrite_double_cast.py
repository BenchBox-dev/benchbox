from __future__ import annotations

import pytest

from benchbox.platforms.questdb_rewrites import double_precision_cast, rewrite_query

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_cast_to_double_precision_inside_case_is_emitted_as_double():
    sql = "SELECT CASE WHEN a > 0 THEN CAST(b AS DOUBLE PRECISION) / a END FROM t"
    assert rewrite_query(sql) == "SELECT CASE WHEN a > 0 THEN CAST(b AS DOUBLE) / a END FROM t"


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT CAST(b AS DOUBLE PRECISION) FROM t",
        "SELECT CAST(b AS DOUBLE PRECISION) / l_quantity FROM lineitem",
        "SELECT CAST(SUM(l_extendedprice) AS DECIMAL(15, 2)) / CAST(b AS DOUBLE) FROM lineitem",
    ],
    ids=["only change", "with other rewrites", "cast added by another rewrite"],
)
def test_double_cast_pass_runs_once_per_rewritten_query(monkeypatch: pytest.MonkeyPatch, sql: str) -> None:
    calls = []
    original = double_precision_cast.transform

    def counting(expression):
        calls.append(expression)
        return original(expression)

    monkeypatch.setattr(double_precision_cast, "transform", counting)
    monkeypatch.setattr(double_precision_cast, "finalize", counting)
    assert "DOUBLE PRECISION" not in rewrite_query(sql)
    assert len(calls) == 1


def test_plain_double_cast_is_emitted_as_double():
    assert rewrite_query("SELECT CAST(b AS DOUBLE) FROM t") == "SELECT CAST(b AS DOUBLE) FROM t"


def test_query_without_double_precision_is_left_alone():
    sql = "SELECT CAST(b AS FLOAT), CAST(c AS DOUBLE) FROM t"
    assert rewrite_query(sql) == sql


def test_decimal_cast_keeps_its_type_next_to_a_rewritten_cast():
    sql = "SELECT CAST(b AS DECIMAL(10, 2)), CAST(c AS DOUBLE PRECISION) FROM t"
    assert rewrite_query(sql) == "SELECT CAST(b AS DECIMAL(10, 2)), CAST(c AS DOUBLE) FROM t"
