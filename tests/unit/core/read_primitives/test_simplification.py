import pytest

from benchbox._vendor import sqlglot
from benchbox._vendor.sqlglot import exp
from benchbox.core.read_primitives.benchmark import ReadPrimitivesBenchmark
from benchbox.core.read_primitives.simplification import PROBES

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _predicate_nodes(sql: str, dialect: str) -> list[str]:
    predicate = sqlglot.parse_one(sql, read=dialect).args["where"].this
    return [node.key for node in predicate.walk(bfs=False) if not isinstance(node, (exp.Paren, exp.Identifier))]


@pytest.mark.parametrize(
    "target,reader",
    [
        ("duckdb", "duckdb"),
        ("sqlite", "sqlite"),
        ("postgres", "postgres"),
        ("clickhouse", "clickhouse"),
        ("datafusion", "duckdb"),
    ],
)
def test_translated_predicates_retain_optimization_opportunity(target, reader):
    benchmark = ReadPrimitivesBenchmark()
    for probe in PROBES:
        sql = benchmark.translate_query_text(benchmark.get_query(probe.query_id), target)
        assert _predicate_nodes(sql, reader) == _predicate_nodes(probe.sql, reader), (probe.query_id, sql)


def test_boundary_and_null_controls_select_distinct_rows():
    import sqlite3
    from contextlib import closing

    queries = ReadPrimitivesBenchmark().get_queries_by_category("optimizer")
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE lineitem(l_quantity INTEGER, l_discount REAL, l_tax REAL)")
        db.execute("INSERT INTO lineitem(l_quantity) VALUES (NULL), (24), (25), (26)")
        for case, expected in {
            "singleton": 1,
            "exclusive_boundary": 0,
            "inclusive": 1,
            "excluded_middle": 3,
            "null_not_in": 0,
            "nested": 1,
        }.items():
            assert db.execute(queries[f"optimizer_simplify_{case}"]).fetchone() == (expected,)
