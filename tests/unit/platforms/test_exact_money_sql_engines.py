from __future__ import annotations

from decimal import Decimal

import pytest

from benchbox import TPCH
from benchbox.platforms.clickhouse.query_rewrites import rewrite_query_for_clickhouse
from benchbox.platforms.datafusion import DataFusionAdapter
from benchbox.platforms.datafusion_tpch_rewrites import rewrite_datafusion_tpch_query

duckdb = pytest.importorskip("duckdb")
benchbox_datagen = pytest.importorskip("benchbox_datagen")

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.fixture(scope="module")
def tpch(tmp_path_factory):
    directory = tmp_path_factory.mktemp("tpch")
    benchbox_datagen.write_tables("tpch", 0.01, directory, format="parquet")
    connection = duckdb.connect()
    for path in directory.glob("*.parquet"):
        connection.execute(f"CREATE VIEW {path.stem} AS SELECT * FROM '{path}'")
    benchmark = TPCH(scale_factor=0.01)
    decimals = {}
    for query_id, query in benchmark.get_queries(dialect="duckdb").items():
        relation = connection.sql(query.strip().rstrip(";"))
        decimals[query_id] = [index for index, kind in enumerate(relation.types) if kind.id == "decimal"]
    return directory, benchmark, decimals


def _datafusion(tmp_path):
    pytest.importorskip("datafusion")
    adapter = DataFusionAdapter(working_dir=str(tmp_path / "datafusion"))
    return adapter, adapter.create_connection()


def _float_money_columns(decimals, types):
    return {
        query_id: [index for index in columns if "decimal" not in types[query_id][index].lower()]
        for query_id, columns in decimals.items()
        if any("decimal" not in types[query_id][index].lower() for index in columns)
    }


def test_datafusion_returns_every_tpch_money_column_as_decimal(tpch, tmp_path):
    directory, benchmark, decimals = tpch
    _, context = _datafusion(tmp_path)
    for path in directory.glob("*.parquet"):
        context.register_parquet(path.stem, str(path))

    types = {}
    for query_id, query in benchmark.get_queries(dialect="datafusion").items():
        frame = context.sql(rewrite_datafusion_tpch_query(query, query_id).strip().rstrip(";"))
        types[query_id] = [str(field.type) for field in frame.schema()]
        frame.collect()

    assert set(types) == set(decimals)
    assert _float_money_columns(decimals, types) == {}


def test_clickhouse_returns_every_tpch_money_column_as_decimal(tpch, tmp_path):
    session_module = pytest.importorskip("chdb.session")
    directory, benchmark, decimals = tpch
    session = session_module.Session(str(tmp_path / "chdb"))
    for path in directory.glob("*.parquet"):
        session.query(f"CREATE TABLE {path.stem} ENGINE = Memory AS SELECT * FROM file('{path}', Parquet)")

    types = {}
    for query_id, query in benchmark.get_queries(dialect="clickhouse").items():
        body = rewrite_query_for_clickhouse(query).rsplit("SETTINGS", 1)[0].strip().rstrip(";")
        described = str(session.query(f"DESCRIBE ({body}) SETTINGS joined_subquery_requires_alias = 0", "TSV"))
        types[query_id] = [line.split("\t")[1] for line in described.strip().split("\n")]
        session.query(f"SELECT * FROM ({body}) SETTINGS joined_subquery_requires_alias = 0", "Null")
    session.close()

    assert set(types) == set(decimals)
    assert _float_money_columns(decimals, types) == {}


@pytest.mark.parametrize(
    "query",
    [
        "SELECT SUM(amount) * 0.0001 AS value FROM sales",
        "SELECT SUM(amount * 1.1) AS value FROM sales",
    ],
)
def test_datafusion_keeps_fractional_literal_arithmetic_exact(tmp_path, query):
    ddl = "CREATE TABLE sales AS SELECT CAST(v AS DECIMAL(18, 2)) AS amount FROM (VALUES {}) AS t(v)"
    values = "('90071992547409.93'), ('2.30'), ('0.10'), ('0.20')"
    reference = duckdb.connect()
    reference.execute(ddl.format(values))
    _, context = _datafusion(tmp_path)
    context.sql(ddl.format(values)).collect()

    value = context.sql(query).to_arrow_table()["value"][0].as_py()

    assert isinstance(value, Decimal)
    assert value == reference.execute(query).fetchone()[0]


def test_datafusion_divides_a_literal_quotient_once_as_duckdb_does(tmp_path):
    adapter, context = _datafusion(tmp_path)
    context.sql("CREATE TABLE flights AS SELECT * FROM (VALUES (1), (1), (0)) AS t(ontime)").collect()
    query = "SELECT 100.0 * SUM(ontime) / COUNT(*) AS pct FROM flights"

    result = adapter.execute_query(context, query, "pct", benchmark_type="flightdata", validate_row_count=False)

    assert result["first_row"] == (duckdb.connect().execute("SELECT 100.0 * 2 / 3").fetchone()[0],)


def test_datafusion_compares_a_rounded_quotient_with_an_amount(tmp_path):
    adapter, context = _datafusion(tmp_path)
    context.sql(
        "CREATE TABLE shares (profit DECIMAL(15, 2), quantity DECIMAL(12, 0), listed DECIMAL(10, 2)) "
        "AS VALUES (10.00, 3, 3.33), (20.00, 7, 2.90)"
    ).collect()
    query = "SELECT COUNT(*) FROM shares WHERE ROUND(profit / quantity, 2) < listed"

    result = adapter.execute_query(context, query, "shares", benchmark_type="tpcds", validate_row_count=False)

    assert result["first_row"] == (1,)
