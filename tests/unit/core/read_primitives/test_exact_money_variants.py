from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

import benchbox.platforms.postgresql as postgresql_module
from benchbox import ReadPrimitives
from benchbox.core.query_catalog_base import QuerySkippedError
from benchbox.core.read_primitives.benchmark import ReadPrimitivesBenchmark
from benchbox.platforms.cedardb import CedarDBAdapter
from benchbox.platforms.clickhouse.query_rewrites import rewrite_query_for_clickhouse
from benchbox.platforms.pg_duckdb import PgDuckDBAdapter
from benchbox.platforms.pg_mooncake import PgMooncakeAdapter
from benchbox.platforms.postgresql import PostgreSQLAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.mark.parametrize("platform_name", ["Firebolt (Core)", "Firebolt (Cloud)"])
def test_firebolt_platform_gate_refuses_unsupported_queries(platform_name):
    benchmark = ReadPrimitives(scale_factor=0.01)
    queries = benchmark.get_queries(dialect="postgres")
    tablesample = {query_id for query_id, sql in queries.items() if "TABLESAMPLE" in sql.upper()}

    assert tablesample
    skipped = set(benchmark.get_platform_skip_queries(platform_name))
    assert skipped == tablesample


@pytest.mark.parametrize("platform", ["CedarDB", "Firebolt (Core)", "pg_duckdb", "pg_mooncake", "PostgreSQL", "SQLite"])
def test_the_unit_price_query_runs_on_every_platform(platform, tmp_path):
    benchmark = ReadPrimitives(output_dir=tmp_path)

    assert "decimal_arithmetic" in benchmark.get_queries(dialect="sqlite" if platform == "SQLite" else "postgres")
    assert "decimal_arithmetic" not in benchmark.get_platform_skip_queries(platform)


def _variant(tmp_path, query_id, dialect):
    benchmark = ReadPrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)
    return benchmark.get_query(query_id) if dialect is None else benchmark.query_manager.get_query(query_id, dialect)


def test_questdb_unpivot_values_stay_decimal(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    connection = duckdb.connect()
    connection.execute("CREATE TABLE part (p_partkey INTEGER, p_size INTEGER, p_retailprice DECIMAL(15,2))")
    connection.execute("INSERT INTO part VALUES (1, 7, 9999999999999.99)")

    relation = connection.sql(_variant(tmp_path, "unpivot_basic", "questdb"))

    assert str(relation.types[2]) == "DECIMAL(15,2)"
    assert [row[2] for row in relation.fetchall()] == [Decimal("9999999999999.99"), Decimal("7.00")]


ORDERS = (
    "('1995-01-05', 9999999999999.99), ('1995-01-06', 9999999999999.99), ('1995-01-07', 0.01), "
    "('1995-02-01', 9999999999999.99), ('1995-02-02', 9999999999999.99), ('1995-02-03', 0.02)"
)


def test_clickhouse_monthly_revenue_matches_duckdb_exactly(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    session_module = pytest.importorskip("chdb.session")
    reference = duckdb.connect()
    reference.execute("CREATE TABLE orders (o_orderdate DATE, o_totalprice DECIMAL(15,2))")
    reference.execute(f"INSERT INTO orders VALUES {ORDERS}")
    expected = reference.execute(
        f"SELECT monthly_revenue, mom_growth_pct FROM ({_variant(tmp_path, 'timeseries_trend_analysis', None).rstrip().rstrip(';')}) "
        "ORDER BY order_month"
    ).fetchall()
    session = session_module.Session(str(tmp_path / "chdb"))
    session.query("CREATE TABLE orders (o_orderdate Date, o_totalprice Decimal(15,2)) ENGINE = Memory")
    session.query(f"INSERT INTO orders VALUES {ORDERS}")
    query = rewrite_query_for_clickhouse(_variant(tmp_path, "timeseries_trend_analysis", "clickhouse"))
    body = query.rsplit("SETTINGS", 1)[0].strip().rstrip(";")

    result = session.query(
        "SELECT toTypeName(monthly_revenue), toString(monthly_revenue), mom_growth_pct "
        f"FROM ({body}) ORDER BY order_month",
        "TabSeparated",
    )
    rows = [line.split("\t") for line in str(result).strip().split("\n")]
    session.close()

    assert [row[0] for row in rows] == ["Decimal(38, 2)", "Decimal(38, 2)"]
    assert [Decimal(row[1]) for row in rows] == [revenue for revenue, _ in expected]
    assert float(rows[1][2]) == expected[1][1]
