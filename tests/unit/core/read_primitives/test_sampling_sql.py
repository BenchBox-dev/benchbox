import pytest

from benchbox.core.query_catalog_base import QuerySkippedError
from benchbox.core.read_primitives.benchmark import ReadPrimitivesBenchmark
from benchbox.core.read_primitives.queries import ReadPrimitivesQueryManager
from benchbox.core.read_primitives.sampling_sql import (
    SAMPLING_QUERIES,
    SUMMARY_COLUMNS,
    translate_sampling_query,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]

CONTROLS = ("sampling_full_scan", "sampling_limit")
RANDOM = ("sampling_random_filter", "sampling_random_topn")
METHODS = ("sampling_system", "sampling_bernoulli", "sampling_system_random", "sampling_system_random_topn")
TOPN = "sampling_topn"
EVERY = {*CONTROLS, *RANDOM, *METHODS, TOPN}
PLAIN = {*CONTROLS, *RANDOM, TOPN}
SUPPORT = {
    "duckdb": EVERY,
    "postgres": EVERY,
    "bigquery": EVERY - {"sampling_bernoulli"},
    "snowflake": {*CONTROLS, TOPN, "sampling_random_topn", "sampling_system", "sampling_bernoulli"},
    "sqlite": PLAIN,
    "clickhouse": PLAIN | {"sampling_key"},
    "redshift": PLAIN,
    "spark": PLAIN | {"sampling_bernoulli"},
    "databricks": PLAIN | {"sampling_bernoulli"},
}


def test_catalog_exposes_sampling_category_in_order():
    manager = ReadPrimitivesQueryManager()
    assert list(manager.get_queries_by_category("sampling")) == list(SAMPLING_QUERIES)
    assert list(SAMPLING_QUERIES) == [
        "sampling_full_scan",
        "sampling_limit",
        "sampling_random_filter",
        "sampling_system",
        "sampling_bernoulli",
        "sampling_system_random",
        "sampling_random_topn",
        "sampling_system_random_topn",
        "sampling_topn",
        "sampling_key",
    ]


@pytest.mark.parametrize("dialect", SUPPORT)
def test_each_dialect_runs_exactly_its_supported_methods(dialect):
    supported = {}
    for query_id in SAMPLING_QUERIES:
        try:
            supported[query_id] = translate_sampling_query(query_id, dialect)
        except QuerySkippedError:
            continue
    assert set(supported) == SUPPORT[dialect]
    assert all(column in sql for sql in supported.values() for column in SUMMARY_COLUMNS)


@pytest.mark.parametrize("dialect", ["spark", "databricks"])
def test_spark_percent_sampling_is_a_row_sample_not_a_block_sample(dialect):
    assert "TABLESAMPLE (1 PERCENT)" in translate_sampling_query("sampling_bernoulli", dialect)
    with pytest.raises(QuerySkippedError, match="changed sampling semantics"):
        translate_sampling_query("sampling_system", dialect)


@pytest.mark.parametrize(
    "order",
    ["", " ORDER BY l_linenumber, l_orderkey", " ORDER BY l_orderkey DESC, l_linenumber", " ORDER BY l_orderkey"],
)
def test_ordered_topn_refuses_a_changed_sort(monkeypatch, order):
    sql = SAMPLING_QUERIES[TOPN]
    kept = " ORDER BY l_orderkey, l_linenumber"
    assert kept in sql
    monkeypatch.setattr(
        "benchbox.utils.dialect_utils.translate_sql_query", lambda *args, **kwargs: sql.replace(kept, order)
    )
    with pytest.raises(QuerySkippedError, match="changed sampling semantics"):
        translate_sampling_query(TOPN, "duckdb")


def test_method_parameters_survive_translation():
    assert "SYSTEM (10 PERCENT)" in translate_sampling_query("sampling_system", "duckdb")
    assert "BERNOULLI (1 PERCENT)" in translate_sampling_query("sampling_bernoulli", "duckdb")
    sql = translate_sampling_query("sampling_system_random_topn", "postgres")
    assert "SYSTEM (10)" in sql and "< 0.1" in sql and "LIMIT 100" in sql and "ORDER BY RANDOM()" in sql


@pytest.mark.parametrize("query_id", CONTROLS + RANDOM)
@pytest.mark.parametrize("dialect", ["sqlite", "clickhouse"])
def test_sqlite_and_clickhouse_support_controls_and_random(query_id, dialect):
    sql = translate_sampling_query(query_id, dialect)
    random = "randCanonical()" if dialect == "clickhouse" else "RANDOM() & 9007199254740991"
    assert (random in sql) == (query_id in RANDOM)
    assert ("LIMIT 100" in sql) == (query_id in {"sampling_limit", "sampling_random_topn"})
    assert ("ORDER BY" in sql) == (query_id == "sampling_random_topn")
    assert ("< 0.01" in sql) == (query_id == "sampling_random_filter")


def test_bigquery_system_recipe_and_unsupported_bernoulli():
    sql = translate_sampling_query("sampling_system_random_topn", "bigquery")
    assert "TABLESAMPLE SYSTEM (10 PERCENT)" in sql
    assert "RAND() < 0.1" in sql and "ORDER BY RAND()" in sql and "LIMIT 100" in sql
    with pytest.raises(QuerySkippedError):
        translate_sampling_query("sampling_bernoulli", "bigquery")


@pytest.mark.parametrize("query_id", ("sampling_system", "sampling_bernoulli"))
def test_snowflake_methods(query_id):
    assert "TABLESAMPLE" in translate_sampling_query(query_id, "snowflake")


def test_snowflake_integer_random_filter_fails_closed_but_topn_works():
    assert "ORDER BY RANDOM() LIMIT 100" in translate_sampling_query("sampling_random_topn", "snowflake")
    for query_id in ("sampling_random_filter", "sampling_system_random"):
        with pytest.raises(QuerySkippedError):
            translate_sampling_query(query_id, "snowflake")


@pytest.mark.parametrize("replacement", ["SELECT 1", "SELECT (", "SELECT 1; SELECT 2"])
def test_corrupt_translation_cannot_replace_a_sample(monkeypatch, replacement):
    monkeypatch.setattr("benchbox.utils.dialect_utils.translate_sql_query", lambda *args, **kwargs: replacement)
    with pytest.raises(QuerySkippedError):
        translate_sampling_query("sampling_system", "duckdb")


def test_sampling_key_is_clickhouse_only():
    assert "SAMPLE 1 / 10" in translate_sampling_query("sampling_key", "clickhouse")
    for dialect in ("duckdb", "postgres", "sqlite"):
        with pytest.raises(QuerySkippedError):
            translate_sampling_query("sampling_key", dialect)


@pytest.mark.parametrize(
    "module",
    ["benchbox.platforms.clickhouse.client", "chdb.session", "clickhouse_connect.driver.httpclient"],
)
def test_sampling_query_runs_on_a_clickhouse_connection(module):
    executed = []

    def execute(self, sql):
        executed.append(sql)
        return self

    connection = type("Connection", (), {"__module__": module, "execute": execute, "fetchall": lambda self: [(1,)]})()

    assert ReadPrimitivesBenchmark(scale_factor=0.01).execute_query("sampling_key", connection) == [(1,)]
    assert executed == [translate_sampling_query("sampling_key", "clickhouse")]


def test_unknown_dialect_is_skipped():
    with pytest.raises(QuerySkippedError):
        translate_sampling_query("sampling_limit", "no_such_dialect")


def test_manager_translates_with_dialect_and_skips_unsupported():
    manager = ReadPrimitivesQueryManager()
    assert "SYSTEM (10 PERCENT)" in manager.get_query("sampling_system", dialect="duckdb")
    with pytest.raises(QuerySkippedError):
        manager.get_query("sampling_system", dialect="sqlite")
