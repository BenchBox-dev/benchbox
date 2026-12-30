from __future__ import annotations

import inspect

import duckdb
import pytest

from benchbox.core.benchmark_registry import get_benchmark_class, list_benchmark_ids
from benchbox.core.nyctaxi.benchmark import TaxiType
from benchbox.utils.duckdb_lambda import duckdb_query_text
from tests.utilities.money_plan import uses_float_before_the_last_division

pytestmark = [pytest.mark.unit, pytest.mark.medium]

_TPCDS = {"1", "4", "6", "30", "32", "44", "47", "53", "57", "58", "63", "65", "66", "81", "89", "92"}
NAMED_EXCEPTIONS = {
    "tpch": {"22"},
    "tpch_skew": {"22"},
    "datavault": {"22"},
    "tpcds": _TPCDS | {"14", "23", "24"},
    "tpcds_obt": _TPCDS | {"14a", "14b", "23a", "23b", "24a", "24b"},
    "tpchavoc": {"11_v1", "11_v2", *(f"22_v{variant}" for variant in range(1, 11))},
    "nyctaxi": {
        "cross-fare-comparison",
        "hvfhv-base-dispatch-patterns",
        "hvfhv-driver-pay-analysis",
        "passenger-count-analysis",
        "revenue-by-payment-type",
        "tip-analysis",
    },
    "read_primitives": {"statistical_correlation", "statistical_variance_stddev", "timeseries_trend_analysis"},
}
NOT_READABLE = {
    "metadata_primitives": {"query_explain_aggregate", "query_explain_join", "query_explain_simple"},
    "vector_search": {"Q5"},
}
OPERATIONS_ONLY = {"transaction_primitives", "write_primitives"}


def _queries(benchmark):
    dialect = {"dialect": "duckdb"} if "dialect" in inspect.signature(benchmark.get_queries).parameters else {}
    for key, query in benchmark.get_queries(**dialect).items():
        yield str(key), duckdb_query_text(query["sql"] if isinstance(query, dict) else query)


@pytest.mark.parametrize("name", sorted(set(list_benchmark_ids()) - OPERATIONS_ONLY))
def test_only_named_queries_use_floating_point_money_early(name, tmp_path):
    options = {"taxi_types": list(TaxiType)} if name == "nyctaxi" else {}
    benchmark = get_benchmark_class(name)(output_dir=tmp_path, **options)
    early, unreadable = set(), set()
    with duckdb.connect(config={"enable_external_access": False}) as connection:
        for statement in filter(str.strip, benchmark.get_create_tables_sql().split(";")):
            connection.execute(statement)
        for key, sql in _queries(benchmark):
            try:
                if uses_float_before_the_last_division(connection, sql):
                    early.add(key)
            except (duckdb.Error, ValueError):
                unreadable.add(key)
    assert early == NAMED_EXCEPTIONS.get(name, set())
    assert unreadable == NOT_READABLE.get(name, set())


@pytest.mark.parametrize(
    ("sql", "early"),
    [
        ("SELECT sum(price) FROM t", False),
        ("SELECT sum(price * (1 - price)) / count(*) FROM t", False),
        ("SELECT avg(price) FROM t", False),
        ("SELECT 100.0 * sum(price) / sum(price) FROM t", False),
        ("SELECT sum(price) / count(*) FROM t", False),
        ("SELECT sum(price)::DOUBLE / count(*) FROM t", False),
        ("SELECT sum(price::DOUBLE) / count(*) FROM t", True),
        ("SELECT sum(price::DOUBLE / 7) FROM t", True),
        ("SELECT (price::DOUBLE / 7) + 1 FROM t", True),
        ("SELECT sum(price) / avg(price) FROM t", True),
        ("SELECT sum(price) / ((sum(price) + sum(price)) / 2) FROM t", True),
        ("SELECT sum(price) / count(*) / 2 FROM t", False),
        ("SELECT sum(price) / (sum(price) / count(*) / 2) FROM t", True),
        ("SELECT quantile_cont(price, 0.5) FROM t", False),
        ("SELECT * FROM t WHERE price > (SELECT sum(price) / count(*) FROM t)", True),
        ("SELECT sum(price) FROM t HAVING sum(price) / sum(price) > 0.5", False),
        ("SELECT avg(weight) * 2 FROM t", False),
        ("SELECT sum(price / 7) FROM t", True),
        ("SELECT sum(price::DOUBLE) FROM t", True),
        ("SELECT avg(price) * 1.2 FROM t", True),
        ("SELECT sum(price) - avg(price) FROM t", True),
        ("SELECT * FROM t WHERE price > (SELECT 1.2 * avg(price) FROM t)", True),
        ("WITH a AS (SELECT price / 3 AS part FROM t) SELECT sum(part) FROM a", True),
        ("SELECT stddev_samp(price) FROM t", True),
        ("SELECT price::DOUBLE FROM t", True),
        ("SELECT sum(price * weight) FROM t", True),
        ("SELECT count(*) FROM t WHERE price::DOUBLE > 1.5", True),
        ("SELECT count(*) FROM t WHERE price > (SELECT avg(price) FROM t)", True),
        ("SELECT count(*) FROM t WHERE price > 1.5", False),
    ],
)
def test_the_plan_reader_separates_a_final_division_from_an_early_one(sql, early):
    with duckdb.connect() as connection:
        connection.execute("CREATE TABLE t (price DECIMAL(15, 2), weight DOUBLE)")
        assert uses_float_before_the_last_division(connection, sql) is early


def test_casting_an_exact_total_before_its_only_division_changes_no_average():
    with duckdb.connect() as connection:
        differing = connection.execute(
            "SELECT count(*) FROM (SELECT sum(price) / count(*) AS plain, sum(price)::DOUBLE / count(*) AS cast_first "
            "FROM (SELECT (i * 7919 % 10000019 / 100)::DECIMAL(15, 2) AS price, i % 997 AS k FROM range(100000) r(i)) "
            "GROUP BY k) WHERE plain <> cast_first"
        ).fetchone()
    assert differing == (0,)
