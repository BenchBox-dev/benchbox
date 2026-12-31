from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pyarrow as pa
import pytest

pytest.importorskip("datafusion")
duckdb = pytest.importorskip("duckdb")

from benchbox.core.tpcds.dataframe_queries import queries as tpcds_queries
from benchbox.core.tpch import dataframe_queries as tpch_queries
from benchbox.platforms.dataframe.datafusion_df import DataFusionDataFrameAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

MONEY = "CAST({} AS DECIMAL(7,2))"

TPCH_TABLES = {
    "nation": "SELECT i::BIGINT AS n_nationkey, ['GERMANY', 'FRANCE'][i + 1] AS n_name, 0::BIGINT AS n_regionkey "
    "FROM range(2) t(i)",
    "region": "SELECT 0::BIGINT AS r_regionkey, 'AMERICA' AS r_name",
    "part": "SELECT 1::BIGINT AS p_partkey, 'ECONOMY ANODIZED STEEL' AS p_type",
    "customer": "SELECT 1::BIGINT AS c_custkey, 0::BIGINT AS c_nationkey",
    "orders": "SELECT i::BIGINT AS o_orderkey, 1::BIGINT AS o_custkey, DATE '1995-06-01' + (i % 500)::INTEGER AS o_orderdate "
    "FROM range(600) t(i)",
    "supplier": "SELECT i::BIGINT AS s_suppkey, 'S' || i AS s_name, 'A' || i AS s_address, 'P' || i AS s_phone, "
    "(i % 2)::BIGINT AS s_nationkey FROM range(1, 21) t(i)",
    "lineitem": "SELECT (i % 20 + 1)::BIGINT AS l_suppkey, i::BIGINT AS l_orderkey, 1::BIGINT AS l_partkey, "
    "{money:(900.01 + (i * 7919 % 100003) / 100.0)} AS l_extendedprice, "
    "{money:(i % 11) / 100.0} AS l_discount, DATE '1995-12-01' + (i % 150)::INTEGER AS l_shipdate "
    "FROM range(600) t(i)",
    "partsupp": "SELECT (i % 90 + 1)::BIGINT AS ps_partkey, (i % 20 + 1)::BIGINT AS ps_suppkey, "
    "{money:(1.01 + (i * 6151 % 99991) / 100.0)} AS ps_supplycost, (i * 31 % 9999 + 1)::BIGINT AS ps_availqty "
    "FROM range(400) t(i)",
}


def _channel(prefix: str, customer_column: str, price_column: str, factor: int) -> str:
    def amount(seed: int, base: int) -> str:
        return "{money:" + f"({base} + ((i * {seed} * {factor}) % 9973) / 100.0)" + "}"

    return (
        f"SELECT (i % 40 + 1)::BIGINT AS {customer_column}, (i / 40 % 3 + 1)::BIGINT AS {prefix}_sold_date_sk, "
        f"((i + i / 120) % 5 + 1)::BIGINT AS {prefix}_item_sk, (i % 40 % 7 + 1)::BIGINT AS {prefix}_quantity, "
        f"{amount(37, 1000)} AS {price_column}, {amount(101, 5000)} AS {prefix}_ext_list_price, "
        f"{amount(211, 200)} AS {prefix}_ext_wholesale_cost, {amount(307, 10)} AS {prefix}_ext_discount_amt, "
        f"{amount(401, 2000)} AS {prefix}_ext_sales_price FROM range(600) t(i)"
    )


TPCDS_TABLES = {
    "customer": "SELECT i::BIGINT AS c_customer_sk, 'C' || lpad(i::VARCHAR, 3, '0') AS c_customer_id, "
    "'F' || i AS c_first_name, 'L' || (i % 9) AS c_last_name, 'Y' AS c_preferred_cust_flag, "
    "'X' AS c_birth_country, 'g' || i AS c_login, 'e' || i AS c_email_address FROM range(1, 41) t(i)",
    "date_dim": "SELECT i::BIGINT AS d_date_sk, [1999, 2001, 2002][i]::BIGINT AS d_year, 1::BIGINT AS d_moy, "
    "make_date([1999, 2001, 2002][i], 1, 1) AS d_date FROM range(1, 4) t(i)",
    "item": "SELECT i::BIGINT AS i_item_sk, 'item description ' || i AS i_item_desc FROM range(1, 6) t(i)",
    "store_sales": _channel("ss", "ss_customer_sk", "ss_sales_price", 1),
    "catalog_sales": _channel("cs", "cs_bill_customer_sk", "cs_list_price", 3),
    "web_sales": _channel("ws", "ws_bill_customer_sk", "ws_list_price", 7),
}

Q8_SQL = """
SELECT year(o_orderdate) AS o_year,
    sum(CASE WHEN n2.n_name = 'BRAZIL' THEN l_extendedprice * (1 - l_discount) ELSE 0 END)
    / sum(l_extendedprice * (1 - l_discount)) AS mkt_share
FROM part, supplier, lineitem, orders, customer, nation n1, nation n2, region
WHERE p_partkey = l_partkey AND s_suppkey = l_suppkey AND l_orderkey = o_orderkey AND o_custkey = c_custkey
    AND c_nationkey = n1.n_nationkey AND n1.n_regionkey = r_regionkey AND r_name = 'AMERICA'
    AND s_nationkey = n2.n_nationkey AND o_orderdate BETWEEN DATE '1995-01-01' AND DATE '1996-12-31'
    AND p_type = 'ECONOMY ANODIZED STEEL'
GROUP BY o_year
ORDER BY o_year
"""

Q11_SQL = """
WITH german AS (
    SELECT ps_partkey, ps_supplycost * ps_availqty AS value
    FROM partsupp, supplier, nation
    WHERE ps_suppkey = s_suppkey AND s_nationkey = n_nationkey AND n_name = 'GERMANY'
)
SELECT ps_partkey, sum(value) AS value FROM german GROUP BY ps_partkey
HAVING sum(value) > (SELECT sum(value) * 0.0001 FROM german)
ORDER BY value DESC
"""

Q15_SQL = """
WITH revenue AS (
    SELECT l_suppkey AS supplier_no, sum(l_extendedprice * (1 - l_discount)) AS total_revenue
    FROM lineitem
    WHERE l_shipdate >= DATE '1996-01-01' AND l_shipdate < DATE '1996-04-01'
    GROUP BY l_suppkey
)
SELECT s_suppkey, s_name, s_address, s_phone, total_revenue
FROM supplier, revenue
WHERE s_suppkey = supplier_no AND total_revenue = (SELECT max(total_revenue) FROM revenue)
ORDER BY s_suppkey
"""


def _year_growth_sql(channels: dict[str, tuple[str, str]], value: str, winner: str) -> str:
    totals = " UNION ALL ".join(
        f"SELECT '{channel}' AS sale_type, c_customer_id, c_first_name, c_last_name, c_preferred_cust_flag, d_year, "
        f"sum({value.format(p=prefix)}) AS year_total FROM {table}, customer, date_dim "
        f"WHERE {key} = c_customer_sk AND {prefix}_sold_date_sk = d_date_sk "
        "GROUP BY ALL"
        for channel, (table, prefix) in channels.items()
        for key in [f"{prefix}_customer_sk" if prefix == "ss" else f"{prefix}_bill_customer_sk"]
    )
    joins = ", ".join(f"t {channel}1, t {channel}2" for channel in channels)
    filters = " AND ".join(
        f"{c}1.sale_type = '{c}' AND {c}2.sale_type = '{c}' AND {c}1.d_year = 2001 AND {c}2.d_year = 2002 "
        f"AND {c}1.year_total > 0 AND {c}1.c_customer_id = s1.c_customer_id "
        f"AND {c}2.c_customer_id = s1.c_customer_id"
        for c in channels
    )
    growth = " AND ".join(
        f"{winner}2.year_total / {winner}1.year_total > {c}2.year_total / {c}1.year_total"
        for c in channels
        if c != winner
    )
    return (
        f"WITH t AS ({totals}) SELECT s2.c_customer_id, s2.c_first_name, s2.c_last_name, s2.c_preferred_cust_flag "
        f"FROM {joins} WHERE {filters} AND {growth} ORDER BY ALL LIMIT 100"
    )


DS_Q4_SQL = _year_growth_sql(
    {"s": ("store_sales", "ss"), "c": ("catalog_sales", "cs"), "w": ("web_sales", "ws")},
    "(({p}_ext_list_price - {p}_ext_wholesale_cost - {p}_ext_discount_amt) + {p}_ext_sales_price) / 2",
    "c",
)
DS_Q11_SQL = _year_growth_sql(
    {"s": ("store_sales", "ss"), "w": ("web_sales", "ws")}, "{p}_ext_list_price - {p}_ext_discount_amt", "w"
)

Q23_CTES = """
WITH frequent AS (
    SELECT DISTINCT i_item_sk FROM (
        SELECT substr(i_item_desc, 1, 30) AS itemdesc, i_item_sk, d_date
        FROM store_sales, date_dim, item
        WHERE ss_sold_date_sk = d_date_sk AND ss_item_sk = i_item_sk AND d_year BETWEEN 1999 AND 2002
        GROUP BY ALL HAVING count(*) > 4
    )
), best AS (
    SELECT c_customer_sk FROM store_sales, customer WHERE ss_customer_sk = c_customer_sk
    GROUP BY c_customer_sk
    HAVING sum(ss_quantity * ss_sales_price) > (95 / 100.0) * (
        SELECT max(total) FROM (
            SELECT sum(ss_quantity * ss_sales_price) AS total FROM store_sales, customer, date_dim
            WHERE ss_customer_sk = c_customer_sk AND ss_sold_date_sk = d_date_sk AND d_year BETWEEN 1999 AND 2002
            GROUP BY c_customer_sk
        )
    )
), sales AS (
    SELECT cs_bill_customer_sk AS customer_sk, cs_quantity * cs_list_price AS sales, 'c' AS channel
    FROM catalog_sales, date_dim
    WHERE cs_sold_date_sk = d_date_sk AND d_year = 1999 AND d_moy = 1
      AND cs_item_sk IN (SELECT i_item_sk FROM frequent) AND cs_bill_customer_sk IN (SELECT c_customer_sk FROM best)
    UNION ALL
    SELECT ws_bill_customer_sk, ws_quantity * ws_list_price, 'w'
    FROM web_sales, date_dim
    WHERE ws_sold_date_sk = d_date_sk AND d_year = 1999 AND d_moy = 1
      AND ws_item_sk IN (SELECT i_item_sk FROM frequent) AND ws_bill_customer_sk IN (SELECT c_customer_sk FROM best)
)
"""
Q23A_SQL = Q23_CTES + "SELECT sum(sales) FROM sales"
Q23B_SQL = Q23_CTES + (
    "SELECT c_last_name, c_first_name, sum(sales) AS total FROM sales, customer "
    "WHERE customer_sk = c_customer_sk GROUP BY channel, c_last_name, c_first_name "
    "ORDER BY c_last_name, c_first_name, total LIMIT 100"
)

TPCH_CASES = {
    "Q8": (tpch_queries.q8_expression_impl, Q8_SQL),
    "Q11": (tpch_queries.q11_expression_impl, Q11_SQL),
    "Q15": (tpch_queries.q15_expression_impl, Q15_SQL),
}
TPCDS_CASES = {
    "Q4": (tpcds_queries.q4_expression_impl, DS_Q4_SQL),
    "Q11": (tpcds_queries.q11_expression_impl, DS_Q11_SQL),
    "Q23a": (tpcds_queries.q23_expression_impl, Q23A_SQL),
    "Q23b": (tpcds_queries.q23b_expression_impl, Q23B_SQL),
}


def _write_tables(directory: Path, tables: dict[str, str], layout: str) -> None:
    order = " ORDER BY ALL" if layout == "sorted" else ""
    with duckdb.connect() as connection:
        for table, template in tables.items():
            parts = template.split("{money:")
            sql = parts[0]
            for part in parts[1:]:
                expression, rest = part.split("}", 1)
                sql += MONEY.format(expression) + rest
            connection.execute(f"COPY ({sql}{order}) TO '{directory / table}.parquet' (FORMAT parquet)")


def _assert_matches_duckdb(
    directory: Path, tables: dict[str, str], implementation, reference_sql: str, adapter=None
) -> None:
    adapter = adapter or DataFusionDataFrameAdapter()
    context = adapter.create_context()
    connection = duckdb.connect()
    for table in tables:
        path = directory / f"{table}.parquet"
        adapter.load_table(context, table, [path])
        connection.execute(f"CREATE VIEW {table} AS SELECT * FROM '{path}'")
    expected = connection.execute(reference_sql).fetchall()
    result = implementation(context).collect()
    result = result.toArrow() if hasattr(result, "toArrow") else result
    actual = list(zip(*(result.column(index).to_pylist() for index in range(result.num_columns))))

    assert expected
    assert len(actual) == len(expected)
    for actual_row, expected_row in zip(actual, expected, strict=True):
        for value, reference in zip(actual_row, expected_row, strict=True):
            if isinstance(reference, Decimal):
                assert isinstance(value, Decimal)
            if isinstance(reference, float):
                assert value == pytest.approx(reference, rel=1e-12)
            else:
                assert value == reference


@pytest.mark.parametrize("layout", ["all_decimal", "sorted"])
@pytest.mark.parametrize("query_id", TPCH_CASES)
def test_tpch_decimal_parquet_matches_duckdb(tmp_path: Path, query_id: str, layout: str) -> None:
    _write_tables(tmp_path, TPCH_TABLES, layout)
    _assert_matches_duckdb(tmp_path, TPCH_TABLES, *TPCH_CASES[query_id])


@pytest.fixture(scope="module")
def pyspark_adapter(pyspark_test_environment):
    from benchbox.platforms.dataframe.pyspark_df import PySparkDataFrameAdapter

    adapter = PySparkDataFrameAdapter(master="local[1]", shuffle_partitions=1)
    adapter.create_context()
    yield adapter
    adapter.close()


@pytest.mark.usefixtures("spark_runtime_environment")
@pytest.mark.parametrize("query_id", TPCH_CASES)
def test_tpch_decimal_parquet_matches_duckdb_on_pyspark(tmp_path: Path, query_id: str, pyspark_adapter) -> None:
    _write_tables(tmp_path, TPCH_TABLES, "sorted")
    _assert_matches_duckdb(tmp_path, TPCH_TABLES, *TPCH_CASES[query_id], adapter=pyspark_adapter)


@pytest.mark.parametrize("layout", ["all_decimal", "sorted"])
@pytest.mark.parametrize("query_id", TPCDS_CASES)
def test_tpcds_decimal_parquet_matches_duckdb(tmp_path: Path, query_id: str, layout: str) -> None:
    _write_tables(tmp_path, TPCDS_TABLES, layout)
    _assert_matches_duckdb(tmp_path, TPCDS_TABLES, *TPCDS_CASES[query_id])


def test_tpcds_q11_compares_decimal_growth_ratios_like_duckdb(tmp_path: Path) -> None:
    tables = {
        "customer": TPCDS_TABLES["customer"],
        "date_dim": TPCDS_TABLES["date_dim"],
        "store_sales": "SELECT 1::BIGINT AS ss_customer_sk, i::BIGINT AS ss_sold_date_sk, "
        "{money:30000.00 + (i - 2) / 100.0} AS ss_ext_list_price, {money:0} AS ss_ext_discount_amt FROM range(2, 4) t(i)",
        "web_sales": "SELECT 1::BIGINT AS ws_bill_customer_sk, i::BIGINT AS ws_sold_date_sk, "
        "{money:20000.00 + (i - 2) / 100.0} AS ws_ext_list_price, {money:0} AS ws_ext_discount_amt FROM range(2, 4) t(i)",
    }
    _write_tables(tmp_path, tables, "all_decimal")
    _assert_matches_duckdb(tmp_path, tables, *TPCDS_CASES["Q11"])


def _quarters(prefix: str, address: str, base: str) -> str:
    return (
        f"SELECT i::BIGINT AS {prefix}_sold_date_sk, 1::BIGINT AS {address}, "
        f"{{money:{base} + (i - 1) / 100.0}} AS {prefix}_ext_sales_price FROM range(1, 4) t(i)"
    )


def _years(prefix: str, customer: str, base: str) -> str:
    return (
        f"SELECT 1::BIGINT AS {customer}, i::BIGINT AS {prefix}_sold_date_sk, "
        f"{{money:{base} + (i - 2) / 100.0}} AS {prefix}_net_paid FROM range(2, 4) t(i)"
    )


Q31_TABLES = {
    "customer_address": "SELECT 1::BIGINT AS ca_address_sk, 'County' AS ca_county",
    "date_dim": "SELECT i::BIGINT AS d_date_sk, i::BIGINT AS d_qoy, 2000::BIGINT AS d_year FROM range(1, 4) t(i)",
    "store_sales": _quarters("ss", "ss_addr_sk", "30000.00"),
    "web_sales": _quarters("ws", "ws_bill_addr_sk", "20000.00"),
}

Q31_SQL = """
WITH ss AS (
    SELECT ca_county, d_qoy, d_year, sum(ss_ext_sales_price) AS total FROM store_sales, date_dim, customer_address
    WHERE ss_sold_date_sk = d_date_sk AND ss_addr_sk = ca_address_sk GROUP BY ALL
), ws AS (
    SELECT ca_county, d_qoy, d_year, sum(ws_ext_sales_price) AS total FROM web_sales, date_dim, customer_address
    WHERE ws_sold_date_sk = d_date_sk AND ws_bill_addr_sk = ca_address_sk GROUP BY ALL
)
SELECT ss1.ca_county, ss1.d_year, ws2.total / ws1.total, ss2.total / ss1.total,
    ws3.total / ws2.total, ss3.total / ss2.total
FROM ss ss1, ss ss2, ss ss3, ws ws1, ws ws2, ws ws3
WHERE ss1.d_qoy = 1 AND ss2.d_qoy = 2 AND ss3.d_qoy = 3 AND ws1.d_qoy = 1 AND ws2.d_qoy = 2 AND ws3.d_qoy = 3
    AND ss1.ca_county = ss2.ca_county AND ss2.ca_county = ss3.ca_county AND ss1.ca_county = ws1.ca_county
    AND ws1.ca_county = ws2.ca_county AND ws1.ca_county = ws3.ca_county
    AND ws2.total / ws1.total > ss2.total / ss1.total AND ws3.total / ws2.total > ss3.total / ss2.total
"""

Q74_TABLES = {
    "customer": "SELECT 1::BIGINT AS c_customer_sk, 'C001' AS c_customer_id, 'F' AS c_first_name, 'L' AS c_last_name",
    "date_dim": "SELECT i::BIGINT AS d_date_sk, (1999 + i)::BIGINT AS d_year FROM range(2, 4) t(i)",
    "store_sales": _years("ss", "ss_customer_sk", "30000.00"),
    "web_sales": _years("ws", "ws_bill_customer_sk", "20000.00"),
}

Q74_SQL = """
WITH totals AS (
    SELECT 's' AS channel, c_customer_id, c_first_name, c_last_name, d_year, max(ss_net_paid) AS total
    FROM customer, store_sales, date_dim WHERE c_customer_sk = ss_customer_sk AND ss_sold_date_sk = d_date_sk
    GROUP BY ALL
    UNION ALL
    SELECT 'w', c_customer_id, c_first_name, c_last_name, d_year, max(ws_net_paid)
    FROM customer, web_sales, date_dim WHERE c_customer_sk = ws_bill_customer_sk AND ws_sold_date_sk = d_date_sk
    GROUP BY ALL
)
SELECT s2.c_customer_id, s2.c_first_name, s2.c_last_name
FROM totals s1, totals s2, totals w1, totals w2
WHERE s1.channel = 's' AND s2.channel = 's' AND w1.channel = 'w' AND w2.channel = 'w'
    AND s1.d_year = 2001 AND s2.d_year = 2002 AND w1.d_year = 2001 AND w2.d_year = 2002
    AND s1.c_customer_id = s2.c_customer_id AND s1.c_customer_id = w1.c_customer_id
    AND s1.c_customer_id = w2.c_customer_id AND w2.total / w1.total > s2.total / s1.total
"""

Q24_TABLES = {
    "store": "SELECT 1::BIGINT AS s_store_sk, 'S' AS s_store_name, 'TN' AS s_state, 'z' AS s_zip, "
    "7::BIGINT AS s_market_id",
    "customer": "SELECT i::BIGINT AS c_customer_sk, 'F' || i AS c_first_name, 'L' || i AS c_last_name, "
    "1::BIGINT AS c_current_addr_sk, 'FRANCE' AS c_birth_country FROM range(1, 5) t(i)",
    "customer_address": "SELECT 1::BIGINT AS ca_address_sk, 'TN' AS ca_state, 'Peru' AS ca_country, 'z' AS ca_zip",
    "item": "SELECT i::BIGINT AS i_item_sk, ['orchid', 'chiffon'][(i % 2) + 1] AS i_color, "
    "{money:1.00} AS i_current_price, 1::BIGINT AS i_manager_id, 'u' AS i_units, 's' AS i_size "
    "FROM range(1, 9) t(i)",
    "store_sales": "SELECT i::BIGINT AS ss_ticket_number, i::BIGINT AS ss_item_sk, "
    "((i - 1) // 2 + 1)::BIGINT AS ss_customer_sk, 1::BIGINT AS ss_store_sk, "
    "{money:[1.00, 1.00, 500.00, 500.00, 900.00, 2.00, 3.00, 700.00][i]} AS ss_sales_price FROM range(1, 9) t(i)",
    "store_returns": "SELECT i::BIGINT AS sr_ticket_number, i::BIGINT AS sr_item_sk FROM range(1, 9) t(i)",
}


@pytest.mark.parametrize("family", ["datafusion", "polars", "pandas"])
@pytest.mark.parametrize(
    ("amounts", "expected"),
    [
        pytest.param("0.07, 0.07, 0.08, 0.08, 0.06, 0.06, 5.39, 5.39", [(2, "0.08"), (4, "5.39")], id="tie"),
        pytest.param("-0.07, -0.07, -0.08, -0.08, NULL, NULL, -4.35, -4.35", [(1, "-0.07")], id="negative-fraction"),
        pytest.param(
            "99999.99, 99999.99, 0.01, 0.01, -99999.99, -99999.99, -0.01, -0.01",
            [(1, "99999.99"), (2, "0.01")],
            id="cancellation",
        ),
        pytest.param(", ".join(["NULL"] * 8), [], id="null-threshold"),
    ],
)
def test_tpcds_q24_exact_threshold(tmp_path: Path, family: str, amounts: str, expected: list[tuple[int, str]]) -> None:
    import pandas as pd

    from benchbox.core.equivalence.dataframe_surface import materialize_rows
    from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter
    from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

    tables = Q24_TABLES | {
        "store_sales": Q24_TABLES["store_sales"].replace(
            "1.00, 1.00, 500.00, 500.00, 900.00, 2.00, 3.00, 700.00",
            amounts,
        ),
    }
    _write_tables(tmp_path, tables, "all_decimal")
    adapter = {
        "datafusion": DataFusionDataFrameAdapter,
        "polars": PolarsDataFrameAdapter,
        "pandas": PandasDataFrameAdapter,
    }[family]()
    context = adapter.create_context()
    for table in tables:
        path = tmp_path / f"{table}.parquet"
        if family == "pandas":
            context.register_table(table, pd.read_parquet(path, dtype_backend="pyarrow"))
        else:
            adapter.load_table(context, table, [path])
    variants = (
        (tpcds_queries.q24_pandas_impl, tpcds_queries.q24b_pandas_impl)
        if family == "pandas"
        else (tpcds_queries.q24_expression_impl, tpcds_queries.q24b_expression_impl)
    )
    for implementation in variants:
        assert materialize_rows(implementation(context)) == [
            (f"L{i}", f"F{i}", "S", Decimal(paid)) for i, paid in expected
        ]


@pytest.mark.parametrize("engine", ["pandas-df", "dask-df"])
def test_tpcds_q25_computes_sample_deviations_from_loaded_money(tmp_path: Path, engine: str) -> None:
    from benchbox.core.equivalence.dataframe_surface import materialize_rows
    from benchbox.core.tpcds.dataframe_queries.parameters import parameter_overrides
    from benchbox.platforms import get_dataframe_adapter

    tables = {
        "store_sales": "SELECT 1::BIGINT ss_customer_sk, 1::BIGINT ss_item_sk, i::BIGINT ss_ticket_number, "
        "1::BIGINT ss_sold_date_sk, 1::BIGINT ss_store_sk, CAST(10.00 + 0.01 * i AS DECIMAL(17,2)) ss_net_profit "
        "FROM range(3) t(i)",
        "store_returns": "SELECT 1::BIGINT sr_customer_sk, 1::BIGINT sr_item_sk, i::BIGINT sr_ticket_number, "
        "2::BIGINT sr_returned_date_sk, {money:CASE WHEN i < 2 THEN 20 + 4 * i END} sr_net_loss FROM range(3) t(i)",
        "catalog_sales": "SELECT 1::BIGINT cs_bill_customer_sk, 1::BIGINT cs_item_sk, 2::BIGINT cs_sold_date_sk, "
        "{money:NULL} cs_net_profit",
        "date_dim": "SELECT i::BIGINT d_date_sk, 1999::BIGINT d_year, (i + 3)::BIGINT d_moy FROM range(1, 3) t(i)",
        "store": "SELECT 1::BIGINT s_store_sk, 'S' s_store_id, 'Store' s_store_name",
        "item": "SELECT 1::BIGINT i_item_sk, 'I' i_item_id, 'Item' i_item_desc",
    }
    _write_tables(tmp_path, tables, "all_decimal")
    options = {"execution_engine": "threaded", "working_dir": tmp_path / "work"} if engine == "dask-df" else {}
    adapter = get_dataframe_adapter(engine, **options)
    try:
        context = adapter.create_context()
        for table in tables:
            adapter.load_table(context, table, [tmp_path / f"{table}.parquet"])
        with parameter_overrides({25: {"year": 1999, "agg": "stddev_samp"}}):
            rows = materialize_rows(tpcds_queries.q25_pandas_impl(context))
    finally:
        if engine == "dask-df":
            adapter.close()
    assert [row[:4] for row in rows] == [("I", "Item", "S", "Store")]
    assert rows[0][4:6] == pytest.approx((0.01, 8**0.5), rel=1e-15)
    assert rows[0][6] is None


def _q24_sql(color: str) -> str:
    return f"""
    WITH ssales AS (
        SELECT c_last_name, c_first_name, s_store_name, ca_state, s_state, i_color, i_current_price, i_manager_id,
            i_units, i_size, sum(ss_sales_price) AS netpaid
        FROM store_sales, store_returns, store, item, customer, customer_address
        WHERE ss_ticket_number = sr_ticket_number AND ss_item_sk = sr_item_sk AND ss_customer_sk = c_customer_sk
            AND ss_item_sk = i_item_sk AND ss_store_sk = s_store_sk AND c_current_addr_sk = ca_address_sk
            AND c_birth_country <> upper(ca_country) AND s_zip = ca_zip AND s_market_id = 7
        GROUP BY ALL
    )
    SELECT c_last_name, c_first_name, s_store_name, sum(netpaid) AS paid FROM ssales WHERE i_color = '{color}'
    GROUP BY ALL HAVING sum(netpaid) > (SELECT 0.05 * avg(netpaid) FROM ssales)
    ORDER BY c_last_name, c_first_name, s_store_name
    """


@pytest.mark.parametrize(
    ("tables", "implementation", "reference_sql"),
    [
        pytest.param(Q24_TABLES, tpcds_queries.q24_expression_impl, _q24_sql("orchid"), id="Q24a"),
        pytest.param(Q24_TABLES, tpcds_queries.q24b_expression_impl, _q24_sql("chiffon"), id="Q24b"),
        pytest.param(Q31_TABLES, tpcds_queries.q31_expression_impl, Q31_SQL, id="Q31"),
        pytest.param(Q74_TABLES, tpcds_queries.q74_expression_impl, Q74_SQL, id="Q74"),
    ],
)
def test_tpcds_scalar_and_ratio_queries_match_duckdb(
    tmp_path: Path, tables: dict[str, str], implementation, reference_sql: str
) -> None:
    _write_tables(tmp_path, tables, "all_decimal")
    _assert_matches_duckdb(tmp_path, tables, implementation, reference_sql)


def test_decimal_averages_are_double_like_duckdb() -> None:
    adapter = DataFusionDataFrameAdapter()
    context = adapter.create_context()
    values = pa.array([Decimal("1.00"), Decimal("1.00"), Decimal("2.00")], type=pa.decimal128(7, 2))
    context.register_table("t", adapter.session_ctx.from_arrow(pa.table({"k": [1, 1, 1], "v": values})))
    table = context.get_table("t")

    grouped = table.group_by("k").agg(
        context.col("v").mean().alias("method"),
        context.mean("v").alias("context"),
        context.col("v").filter(context.col("v") > context.lit(0)).mean().alias("filtered"),
    )
    windowed = table.with_columns(context.window_avg("v", partition_by=["k"]).alias("window"))
    frame = table.select("v").mean()

    expected = duckdb.sql("SELECT avg(v) FROM (VALUES (1.00), (1.00), (2.00)) t(v)").fetchall()[0][0]
    assert grouped.collect().to_pylist() == [{"k": 1, "method": expected, "context": expected, "filtered": expected}]
    assert windowed.collect().column("window").to_pylist() == [expected] * 3
    assert frame.collect().column("v").to_pylist() == [expected]

    empty = table.filter(context.col("v") > context.lit(9))
    assert empty.select(context.mean("v").alias("m")).scalar(0, 0) is None


def _channel_years(prefix: str, customer: str, base: str) -> str:
    return (
        f"SELECT 1::BIGINT AS {customer}, i::BIGINT AS {prefix}_sold_date_sk, "
        f"{{money:{base} + (i - 2) / 100.0}} AS {prefix}_ext_list_price, {{money:0}} AS {prefix}_ext_discount_amt, "
        f"{{money:0}} AS {prefix}_ext_wholesale_cost, {{money:0}} AS {prefix}_ext_sales_price FROM range(2, 4) t(i)"
    )


def test_tpcds_q4_compares_decimal_growth_ratios_like_duckdb(tmp_path: Path) -> None:
    tables = {
        "customer": TPCDS_TABLES["customer"],
        "date_dim": TPCDS_TABLES["date_dim"],
        "store_sales": _channel_years("ss", "ss_customer_sk", "30000.00"),
        "catalog_sales": _channel_years("cs", "cs_bill_customer_sk", "20000.00"),
        "web_sales": _channel_years("ws", "ws_bill_customer_sk", "30000.00"),
    }
    _write_tables(tmp_path, tables, "all_decimal")
    _assert_matches_duckdb(tmp_path, tables, *TPCDS_CASES["Q4"])
