from __future__ import annotations

import sqlite3
from datetime import date, datetime
from decimal import Decimal

import pytest

from benchbox.core.qualification.execution import (
    column_types,
    cursor_executor,
    lookup_executor,
    prepared_submission,
    submit_unchanged,
)
from benchbox.core.qualification.receipt import sha256_text

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _ExecuteReturnsNone:
    description = (("n", None), ("s", None))

    def execute(self, sql):
        self.sql = sql

    def fetchall(self):
        return [[1, "a"], [2, "b"]]


class _ExecuteReturnsResult:
    def __init__(self):
        self.closed = False

    def cursor(self):
        return self

    def execute(self, sql):
        return _ExecuteReturnsNone()

    def close(self):
        self.closed = True


def test_declared_driver_types_are_kept_and_unknown_codes_are_inferred():
    description = (("a", "NUMERIC(15, 2)"), ("b", 1043), ("c", "varchar"))
    rows = [(Decimal("1.50"), "x", "y")]

    assert column_types(description, rows) == [("a", "NUMERIC(15, 2)"), ("b", "VARCHAR"), ("c", "varchar")]


def test_types_are_inferred_without_a_description():
    rows = [(None, 1, 1.5, Decimal("2"), date(2020, 1, 1), datetime(2020, 1, 1), True, "s", b"x")]

    assert [name for _, name in column_types(None, rows)] == [
        "VARCHAR",
        "BIGINT",
        "DOUBLE",
        "DECIMAL(38,18)",
        "DATE",
        "TIMESTAMP",
        "BOOLEAN",
        "VARCHAR",
        "VARCHAR",
    ]
    assert column_types(None, rows)[0][0] == "column_1"
    assert column_types(None, []) == []


def test_inference_skips_leading_nulls():
    assert column_types(None, [(None,), (7,)]) == [("column_1", "BIGINT")]


def test_cursor_executor_runs_on_a_generic_dbapi_connection():
    connection = sqlite3.connect(":memory:")
    connection.execute("create table t (id integer, name text)")
    connection.executemany("insert into t values (?, ?)", [(1, "a"), (2, "b")])

    columns, rows = cursor_executor(connection)("select id, name from t order by id")

    assert rows == [(1, "a"), (2, "b")]
    assert columns == [("id", "BIGINT"), ("name", "VARCHAR")]


def test_cursor_executor_uses_the_returned_result_and_closes_its_cursor():
    connection = _ExecuteReturnsResult()

    columns, rows = cursor_executor(connection)("select 1")

    assert rows == [(1, "a"), (2, "b")]
    assert columns == [("n", "BIGINT"), ("s", "VARCHAR")]
    assert connection.closed


def test_cursor_executor_infers_types_for_a_result_without_a_description():
    from benchbox.platforms.clickhouse.client import _ResultProxy

    class LocalClient:
        def execute(self, sql):
            return _ResultProxy([(1, "a"), (2, "b")])

    columns, rows = cursor_executor(LocalClient())("select 1")

    assert rows == [(1, "a"), (2, "b")]
    assert columns == [("column_1", "BIGINT"), ("column_2", "VARCHAR")]


def test_prepared_submission_hashes_the_text_it_returns():
    sql = "select 41 as answer"

    assert prepared_submission(sql, lambda text: text.replace("41", "42")) == (
        "select 42 as answer",
        sha256_text("select 42 as answer"),
    )
    assert prepared_submission(sql, submit_unchanged) == (sql, sha256_text(sql))
    assert prepared_submission(sql, None) == (sql, None)


def test_clickhouse_prepares_tpch_q6_with_exact_discount_bounds():
    from benchbox.core.tpch.benchmark import TPCHBenchmark
    from benchbox.platforms.clickhouse.workload import ClickHouseWorkloadMixin

    q6 = TPCHBenchmark(scale_factor=1.0).get_query(6, dialect="clickhouse")
    prepared = ClickHouseWorkloadMixin.prepare_sql_for_execution(object(), q6)

    assert "0.06 - 0.01" in q6
    assert "BETWEEN 0.05 AND 0.07" in prepared


@pytest.mark.parametrize("return_code", [None, 2])
def test_cursor_executor_fetches_from_cursors_without_a_returned_result(return_code):
    class Cursor(_ExecuteReturnsNone):
        def execute(self, sql):
            super().execute(sql)
            return return_code

    cursor = Cursor()

    columns, rows = cursor_executor(cursor)("select 1")

    assert cursor.sql == "select 1"
    assert rows == [(1, "a"), (2, "b")]
    assert columns == [("n", "BIGINT"), ("s", "VARCHAR")]


def test_lookup_executor_returns_rows_for_a_known_statement_only():
    execute = lookup_executor({"select 1": lambda: [(1,)]})

    assert execute("select 1") == ([("column_1", "BIGINT")], [(1,)])
    with pytest.raises(KeyError):
        execute("select 2")
