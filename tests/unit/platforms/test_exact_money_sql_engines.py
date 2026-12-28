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


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("SELECT SUM(price / quantity) FROM sales", (Decimal("0.01"),)),
        ("SELECT SUM(price * 2 / quantity) FROM sales", (Decimal("0.02"),)),
        ("SELECT SUM(share) FROM (SELECT price / quantity AS share FROM sales) AS shares", (Decimal("0.01"),)),
        (
            "WITH shares AS (SELECT price / quantity AS share FROM sales) SELECT SUM(share) FROM shares",
            (Decimal("0.01"),),
        ),
        ("SELECT SUM(price / quantity), SUM(price) / SUM(quantity) FROM sales", (Decimal("0.01"), Decimal("0.006"))),
    ],
)
def test_datafusion_keeps_cents_when_a_total_adds_divided_amounts(tmp_path, query, expected):
    adapter, context = _datafusion(tmp_path)
    context.sql(
        "CREATE TABLE sales AS SELECT CAST(p AS DECIMAL(15, 2)) AS price, CAST(q AS DECIMAL(15, 2)) AS quantity "
        "FROM (VALUES ('0.03', '3.00'), ('9999999999999.99', '1.00'), ('-9999999999999.99', '1.00')) AS t(p, q)"
    ).collect()

    result = adapter.execute_query(context, query, "sales", benchmark_type="tpcds", validate_row_count=False)

    assert result["status"] == "SUCCESS", result["error"]
    assert result["first_row"] == expected
    assert all(isinstance(value, Decimal) for value in result["first_row"])
