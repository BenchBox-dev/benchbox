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


@pytest.mark.parametrize("dialect", ["sqlite", "firebolt", "cedardb", "pg_duckdb", "pg_mooncake"])
def test_decimal_arithmetic_refuses_unsupported_dialects(dialect, tmp_path):
    benchmark = ReadPrimitives(output_dir=tmp_path)

    with pytest.raises(QuerySkippedError, match="no exact DECIMAL"):
        benchmark.translate_query("decimal_arithmetic", dialect)
    queries = benchmark.get_queries(dialect=dialect)
    assert "decimal_arithmetic" not in queries
    assert "count_star" in queries


@pytest.mark.parametrize("platform_name", ["Firebolt (Core)", "Firebolt (Cloud)"])
def test_firebolt_platform_gate_refuses_unsupported_queries(platform_name):
    benchmark = ReadPrimitives(scale_factor=0.01)
    queries = benchmark.get_queries(dialect="postgres")
    tablesample = {query_id for query_id, sql in queries.items() if "TABLESAMPLE" in sql.upper()}

    assert tablesample
    skipped = set(benchmark.get_platform_skip_queries(platform_name))
    assert tablesample <= skipped
    assert "decimal_arithmetic" in skipped


@pytest.mark.parametrize("platform", ["CedarDB", "pg_duckdb", "pg_mooncake"])
def test_postgres_dialect_does_not_bypass_exact_decimal_platform_gate(platform, tmp_path):
    benchmark = ReadPrimitives(output_dir=tmp_path)

    assert "decimal_arithmetic" in benchmark.get_queries(dialect="postgres")
    assert "decimal_arithmetic" in benchmark.get_platform_skip_queries(platform)
    assert "decimal_arithmetic" not in benchmark.get_platform_skip_queries("PostgreSQL")


@pytest.mark.parametrize(
    ("adapter_class", "denied"),
    [(PostgreSQLAdapter, False), (CedarDBAdapter, True), (PgDuckDBAdapter, True), (PgMooncakeAdapter, True)],
)
@pytest.mark.parametrize("stream", [False, True])
def test_read_primitives_exact_decimal_direct_dispatch(adapter_class, denied, stream, monkeypatch, tmp_path):
    cursor = MagicMock()
    cursor.fetchone.return_value = ("1",)
    cursor.fetchall.return_value = []
    connection = type("Connection", (SimpleNamespace,), {"__module__": "psycopg"})(
        cursor=Mock(return_value=cursor), execute=Mock(return_value=cursor), commit=Mock(), rollback=Mock()
    )
    psycopg = Mock(__version__="3.1.0")
    psycopg.connect.return_value = connection
    monkeypatch.setattr(postgresql_module, "psycopg", psycopg)
    adapter = adapter_class()
    with (
        patch.object(adapter, "handle_existing_database"),
        patch.object(adapter, "check_server_database_exists", return_value=True),
    ):
        direct = adapter.new_stream_connection(None) if stream else adapter.create_connection()
    connection.cursor.reset_mock()

    benchmark = ReadPrimitives(output_dir=tmp_path)
    query_id = "decimal_arithmetic"
    if denied:
        reason = f"dialect '{adapter.platform_name}': no exact DECIMAL"
        with pytest.raises(QuerySkippedError, match=reason):
            benchmark.execute_query(query_id, direct)
        report = benchmark.run_benchmark(direct, [query_id])["queries"][query_id]
        assert report["sql_text"] is None
        assert not report["iterations"][0]["success"]
        assert reason in report["iterations"][0]["error"]
        connection.execute.assert_not_called()
        connection.cursor.assert_not_called()
    else:
        expected_sql = benchmark.translate_query(query_id, "postgres")
        benchmark.execute_query(query_id, direct)
        connection.execute.assert_called_once_with(expected_sql)
        connection.execute.reset_mock()
        report = benchmark.run_benchmark(direct, [query_id])["queries"][query_id]
        assert report["iterations"][0]["success"], report["iterations"]
        assert report["sql_text"] == expected_sql
        connection.execute.assert_called_once_with(expected_sql)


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
