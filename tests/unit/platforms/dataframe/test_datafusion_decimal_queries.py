from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

pytest.importorskip("datafusion")
duckdb = pytest.importorskip("duckdb")

from benchbox.core.tpcds.dataframe_queries import queries as tpcds_queries
from benchbox.core.tpch import dataframe_queries as tpch_queries
from benchbox.platforms.dataframe.datafusion_df import DataFusionDataFrameAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

MONEY = "CAST({} AS {})"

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


def _money_type(layout: str, table: str) -> str:
    return "DECIMAL(7,2)" if layout == "all_decimal" or table in {"store_sales", "lineitem"} else "DOUBLE"


def _write_tables(directory: Path, tables: dict[str, str], layout: str) -> None:
    connection = duckdb.connect()
    for table, template in tables.items():
        parts = template.split("{money:")
        sql = parts[0]
        for part in parts[1:]:
            expression, rest = part.split("}", 1)
            sql += MONEY.format(expression, _money_type(layout, table)) + rest
        connection.execute(f"COPY ({sql}) TO '{directory / table}.parquet' (FORMAT parquet)")


def _normalize(value: object) -> object:
    if isinstance(value, (float, Decimal)):
        return pytest.approx(float(value), rel=1e-12)
    return value


def _assert_matches_duckdb(directory: Path, tables: dict[str, str], implementation, reference_sql: str) -> None:
    adapter = DataFusionDataFrameAdapter()
    context = adapter.create_context()
    connection = duckdb.connect()
    for table in tables:
        path = directory / f"{table}.parquet"
        adapter.load_table(context, table, [path])
        connection.execute(f"CREATE VIEW {table} AS SELECT * FROM '{path}'")
    expected = connection.execute(reference_sql).fetchall()
    result = implementation(context).collect()
    actual = list(zip(*(result.column(index).to_pylist() for index in range(result.num_columns))))

    assert expected
    assert len(actual) == len(expected)
    for actual_row, expected_row in zip(actual, expected):
        assert [float(v) if isinstance(v, Decimal) else v for v in actual_row] == [_normalize(v) for v in expected_row]


@pytest.mark.parametrize("layout", ["all_decimal", "sorted"])
@pytest.mark.parametrize("query_id", TPCH_CASES)
def test_tpch_decimal_parquet_matches_duckdb(tmp_path: Path, query_id: str, layout: str) -> None:
    _write_tables(tmp_path, TPCH_TABLES, layout)
    _assert_matches_duckdb(tmp_path, TPCH_TABLES, *TPCH_CASES[query_id])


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
