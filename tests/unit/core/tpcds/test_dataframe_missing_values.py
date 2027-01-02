from __future__ import annotations

import importlib
from collections.abc import Iterator
from contextlib import closing
from math import isnan
from pathlib import Path

import duckdb
import pandas as pd
import pytest

from benchbox.core.equivalence.dataframe_surface import materialize_rows
from benchbox.core.tpcds.dataframe_queries import TPCDS_DATAFRAME_QUERIES, queries
from benchbox.core.tpcds.dataframe_queries.parameters import parameter_overrides

pytestmark = [pytest.mark.unit, pytest.mark.medium]

ADAPTERS = {"pandas": ("pandas_df", "PandasDataFrameAdapter"), "dask": ("dask_df", "DaskDataFrameAdapter")}


def _build_adapter(engine: str, folder: Path) -> object:
    pytest.importorskip(engine)
    module, name = ADAPTERS[engine]
    options = {"working_dir": folder / "work", "execution_engine": "threaded"} if engine == "dask" else {}
    return getattr(importlib.import_module(f"benchbox.platforms.dataframe.{module}"), name)(**options)


@pytest.fixture(params=sorted(ADAPTERS))
def adapter(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[object]:
    built = _build_adapter(request.param, tmp_path)
    yield built
    if hasattr(built, "close"):
        built.close()


def _load(adapter, folder: Path, connection, tables: dict[str, str]):
    context = adapter.create_context()
    for table, select in tables.items():
        path = folder / f"{table}.parquet"
        connection.execute(f"COPY ({select}) TO '{path}' (FORMAT parquet)")
        connection.execute(f"CREATE VIEW {table} AS FROM '{path}'")
        adapter.load_table(context, table, [path])
    return context


def _rows(adapter, folder: Path, query_id: str, tables: dict[str, str], sql: str) -> tuple[list, list]:
    with closing(duckdb.connect()) as connection:
        context = _load(adapter, folder, connection, tables)
        expected = connection.execute(sql).fetchall()
    query = next(query for query in TPCDS_DATAFRAME_QUERIES.get_all_queries() if query.query_id == query_id)
    result = query.pandas_impl(context)
    return materialize_rows(result.compute() if hasattr(result, "compute") else result), expected


@pytest.mark.parametrize("how", ["inner", "left"])
def test_shared_join_never_matches_a_missing_key(adapter, tmp_path: Path, how: str) -> None:
    tables = {
        "sales": "SELECT * FROM (VALUES (1, 10), (NULL, 20), (2, 30)) t(customer, sale)",
        "returned": "SELECT * FROM (VALUES (1, 100), (NULL, 200)) t(buyer, refund)",
    }
    with closing(duckdb.connect()) as connection:
        context = _load(adapter, tmp_path, connection, tables)
        expected = connection.execute(
            f"SELECT sale, refund FROM sales {how.upper()} JOIN returned ON customer = buyer ORDER BY sale"
        ).fetchall()

    joined = queries._sql_merge(
        context.get_table("sales"), context.get_table("returned"), left_on="customer", right_on="buyer", how=how
    )
    result = joined.compute() if hasattr(joined, "compute") else joined

    rows = result[["sale", "refund"]].sort_values("sale").astype(object)
    assert materialize_rows(rows.where(rows.notna(), None)) == expected


Q29_TABLES = {
    "date_dim": "SELECT 1::BIGINT AS d_date_sk, 1999 AS d_year, 4 AS d_moy",
    "item": "SELECT 1::BIGINT AS i_item_sk, 'I1' AS i_item_id, 'thing' AS i_item_desc",
    "store": "SELECT 1::BIGINT AS s_store_sk, 'S1' AS s_store_id, 'Main' AS s_store_name",
    "store_sales": """
        SELECT i::BIGINT AS ss_ticket_number, 1::BIGINT AS ss_item_sk, 1::BIGINT AS ss_store_sk,
               1::BIGINT AS ss_sold_date_sk, CASE i WHEN 2 THEN NULL ELSE i END::BIGINT AS ss_customer_sk,
               (10 * i)::INTEGER AS ss_quantity
        FROM range(1, 3) t(i)
    """,
    "store_returns": """
        SELECT i::BIGINT AS sr_ticket_number, 1::BIGINT AS sr_item_sk, 1::BIGINT AS sr_returned_date_sk,
               CASE i WHEN 2 THEN NULL ELSE i END::BIGINT AS sr_customer_sk, i::INTEGER AS sr_return_quantity
        FROM range(1, 3) t(i)
    """,
    "catalog_sales": """
        SELECT 1::BIGINT AS cs_item_sk, 1::BIGINT AS cs_sold_date_sk,
               CASE i WHEN 2 THEN NULL ELSE i END::BIGINT AS cs_bill_customer_sk, i::INTEGER AS cs_quantity
        FROM range(1, 3) t(i)
    """,
}
Q29_SQL = """
    SELECT i_item_id, i_item_desc, s_store_id, s_store_name, sum(ss_quantity), sum(sr_return_quantity), sum(cs_quantity)
    FROM store_sales, store_returns, catalog_sales, store, item
    WHERE ss_customer_sk = sr_customer_sk AND ss_item_sk = sr_item_sk AND ss_ticket_number = sr_ticket_number
      AND sr_customer_sk = cs_bill_customer_sk AND sr_item_sk = cs_item_sk
      AND ss_store_sk = s_store_sk AND ss_item_sk = i_item_sk
    GROUP BY ALL
"""

Q40_TABLES = {
    "warehouse": """
        SELECT i::BIGINT AS w_warehouse_sk, CASE i WHEN 2 THEN NULL ELSE 'TN' END AS w_state FROM range(1, 3) t(i)
    """,
    "item": "SELECT 1::BIGINT AS i_item_sk, 'I1' AS i_item_id, 1.25::DOUBLE AS i_current_price",
    "date_dim": "SELECT 1::BIGINT AS d_date_sk, DATE '1998-04-10' AS d_date",
    "catalog_sales": """
        SELECT i::BIGINT AS cs_order_number, 1::BIGINT AS cs_item_sk, i::BIGINT AS cs_warehouse_sk,
               1::BIGINT AS cs_sold_date_sk, CASE i WHEN 1 THEN NULL ELSE 5.0 END::DOUBLE AS cs_sales_price
        FROM range(1, 3) t(i)
    """,
    "catalog_returns": "SELECT 9::BIGINT AS cr_order_number, 1::BIGINT AS cr_item_sk, 1.0::DOUBLE AS cr_refunded_cash",
}
Q40_SQL = """
    SELECT w_state, i_item_id,
           sum(CASE WHEN d_date < DATE '1998-04-08' THEN cs_sales_price - coalesce(cr_refunded_cash, 0) ELSE 0 END),
           sum(CASE WHEN d_date >= DATE '1998-04-08' THEN cs_sales_price - coalesce(cr_refunded_cash, 0) ELSE 0 END)
    FROM catalog_sales
    LEFT JOIN catalog_returns ON cs_order_number = cr_order_number AND cs_item_sk = cr_item_sk
    JOIN warehouse ON cs_warehouse_sk = w_warehouse_sk
    JOIN item ON cs_item_sk = i_item_sk
    JOIN date_dim ON cs_sold_date_sk = d_date_sk
    GROUP BY ALL
    ORDER BY w_state NULLS LAST
"""


def test_q29_does_not_match_a_missing_customer_to_another(adapter, tmp_path: Path) -> None:
    actual, expected = _rows(adapter, tmp_path, "Q29", Q29_TABLES, Q29_SQL)

    assert expected == [("I1", "thing", "S1", "Main", 10, 1, 1)]
    assert actual == expected


def test_q40_keeps_a_missing_state_and_an_empty_total(adapter, tmp_path: Path) -> None:
    actual, expected = _rows(adapter, tmp_path, "Q40", Q40_TABLES, Q40_SQL)

    assert expected == [("TN", "I1", 0.0, None), (None, "I1", 0.0, 5.0)]
    assert actual == expected


def test_q66_sorts_missing_warehouse_names_spread_over_dask_partitions(tmp_path: Path) -> None:
    built = _build_adapter("dask", tmp_path)
    dd = importlib.import_module("dask.dataframe")
    names = ["b", None, "a", None]
    keys = list(range(1, len(names) + 1))
    ones = [1] * len(names)

    def partitioned(columns: dict[str, list]) -> object:
        frame = pd.DataFrame(columns)
        return dd.from_pandas(frame, npartitions=min(2, len(frame)))

    context = built.create_context()
    context.register_table(
        "warehouse",
        partitioned(
            {
                "w_warehouse_sk": keys,
                "w_warehouse_name": names,
                "w_warehouse_sq_ft": [10] * len(names),
                "w_city": ["c"] * len(names),
                "w_county": ["c"] * len(names),
                "w_state": ["TN"] * len(names),
                "w_country": ["US"] * len(names),
            }
        ),
    )
    context.register_table("date_dim", partitioned({"d_date_sk": [1], "d_year": [2002], "d_moy": [3]}))
    context.register_table("time_dim", partitioned({"t_time_sk": [1], "t_time": [50000]}))
    context.register_table("ship_mode", partitioned({"sm_ship_mode_sk": [1], "sm_carrier": ["DIAMOND"]}))
    for table, prefix, money in (
        ("web_sales", "ws", ("sales_price", "net_paid_inc_tax")),
        ("catalog_sales", "cs", ("sales_price", "net_paid_inc_ship_tax")),
    ):
        context.register_table(
            table,
            partitioned(
                {
                    f"{prefix}_warehouse_sk": keys,
                    f"{prefix}_sold_date_sk": ones,
                    f"{prefix}_sold_time_sk": ones,
                    f"{prefix}_ship_mode_sk": ones,
                    f"{prefix}_quantity": [2] * len(names),
                    **{f"{prefix}_{column}": [10.0] * len(names) for column in money},
                }
            ),
        )

    result = queries.q66_pandas_impl(context)
    rows = result.compute() if hasattr(result, "compute") else result

    assert materialize_rows(rows[["w_warehouse_name", "mar_sales"]]) == [("a", 40.0), ("b", 40.0), (None, 80.0)]
    if hasattr(built, "close"):
        built.close()


def test_q8_keeps_a_store_without_a_name_and_a_total_without_profits(adapter, tmp_path: Path) -> None:
    tables = {
        "customer": "SELECT i AS c_customer_sk, i AS c_current_addr_sk, 'Y' AS c_preferred_cust_flag FROM range(11) t(i)",
        "customer_address": "SELECT i AS ca_address_sk, '12345' AS ca_zip FROM range(11) t(i)",
        "date_dim": "SELECT 1 AS d_date_sk, 1998 AS d_year, 2 AS d_qoy",
        "store": "SELECT * FROM (VALUES (1, NULL, '12399'), (2, 'known', '12399')) t(s_store_sk, s_store_name, s_zip)",
        "store_sales": "SELECT * FROM (VALUES (1, 1, 7.0), (2, 1, NULL)) t(ss_store_sk, ss_sold_date_sk, ss_net_profit)",
    }
    sql = """
        SELECT s_store_name, SUM(ss_net_profit) FROM store_sales JOIN store ON ss_store_sk = s_store_sk
        GROUP BY s_store_name ORDER BY s_store_name NULLS LAST
    """

    with parameter_overrides({8: {"year": 1998, "qoy": 2, "zip_codes": ["12345"]}}):
        actual, expected = _rows(adapter, tmp_path, "Q8", tables, sql)

    assert actual == expected == [("known", None), (None, 7.0)]


def test_q16_reports_no_shipping_cost_when_every_cost_is_missing(adapter, tmp_path: Path) -> None:
    tables = {
        "catalog_sales": """
            SELECT 1 AS cs_order_number, w AS cs_warehouse_sk, 1 AS cs_ship_date_sk, 1 AS cs_ship_addr_sk,
                1 AS cs_call_center_sk, NULL::DOUBLE AS cs_ext_ship_cost, 5.0::DOUBLE AS cs_net_profit
            FROM range(1, 3) t(w)
        """,
        "catalog_returns": "SELECT 9 AS cr_order_number",
        "date_dim": "SELECT 1 AS d_date_sk, DATE '1999-02-10' AS d_date",
        "customer_address": "SELECT 1 AS ca_address_sk, 'IL' AS ca_state",
        "call_center": "SELECT 1 AS cc_call_center_sk, 'Williamson County' AS cc_county",
    }
    sql = "SELECT COUNT(DISTINCT cs_order_number), SUM(cs_ext_ship_cost), SUM(cs_net_profit) FROM catalog_sales"
    parameters = {"year": 1999, "month": 2, "state": "IL", "counties": ["Williamson County"]}

    with parameter_overrides({16: parameters}):
        actual, expected = _rows(adapter, tmp_path, "Q16", tables, sql)

    assert actual == expected == [(1, None, 10.0)]


def test_q54_never_matches_an_address_and_a_store_that_both_lack_a_county(adapter, tmp_path: Path) -> None:
    tables = {
        "item": "SELECT 1 AS i_item_sk, 'Women' AS i_category, 'maternity' AS i_class",
        "date_dim": "SELECT * FROM (VALUES (1, 1998, 12, 12), (2, 1999, 1, 13)) t(d_date_sk, d_year, d_moy, d_month_seq)",
        "catalog_sales": """
            SELECT 1 AS cs_sold_date_sk, i AS cs_bill_customer_sk, 1 AS cs_item_sk FROM range(1, 3) t(i)
        """,
        "web_sales": "SELECT 9 AS ws_sold_date_sk, 1 AS ws_bill_customer_sk, 1 AS ws_item_sk",
        "customer": "SELECT i AS c_customer_sk, i AS c_current_addr_sk FROM range(1, 3) t(i)",
        "customer_address": "SELECT * FROM (VALUES (1, 'c', 's'), (2, NULL, 's')) t(ca_address_sk, ca_county, ca_state)",
        "store": "SELECT * FROM (VALUES (1, 'c', 's'), (2, NULL, 's')) t(s_store_sk, s_county, s_state)",
        "store_sales": """
            SELECT i AS ss_customer_sk, 2 AS ss_sold_date_sk, 100.0::DOUBLE AS ss_ext_sales_price FROM range(1, 3) t(i)
        """,
    }
    sql = """
        SELECT CAST(SUM(ss_ext_sales_price) / 50 AS BIGINT), COUNT(DISTINCT ca_address_sk), 100
        FROM customer_address JOIN store ON ca_county = s_county AND ca_state = s_state
        JOIN store_sales ON ss_customer_sk = ca_address_sk
    """
    parameters = {"year": 1998, "month": 12, "category": "Women", "class": "maternity"}

    with parameter_overrides({54: parameters}):
        actual, expected = _rows(adapter, tmp_path, "Q54", tables, sql)

    assert actual == expected == [(2, 1, 100)]


def _with_nan_as_missing(rows: list[tuple]) -> list[tuple]:
    return [tuple(None if isinstance(value, float) and isnan(value) else value for value in row) for row in rows]


DEMOGRAPHICS = """
    SELECT * FROM (VALUES
        (1, 'M', 'S', 'Primary', 500, 'Good', 1, 2, 3),
        (2, 'F', 'S', 'Primary', 500, NULL, 1, 2, 3),
        (3, NULL, 'S', 'Primary', 500, 'Good', 1, NULL, 3)
    ) t(cd_demo_sk, cd_gender, cd_marital_status, cd_education_status, cd_purchase_estimate, cd_credit_rating,
        cd_dep_count, cd_dep_employed_count, cd_dep_college_count)
"""
DEMOGRAPHIC_COLUMNS = {
    "Q10": [
        "cd_gender",
        "cd_marital_status",
        "cd_education_status",
        "COUNT(*)",
        "cd_purchase_estimate",
        "COUNT(*)",
        "cd_credit_rating",
        "COUNT(*)",
        "cd_dep_count",
        "COUNT(*)",
        "cd_dep_employed_count",
        "COUNT(*)",
        "cd_dep_college_count",
        "COUNT(*)",
    ],
    "Q69": [
        "cd_gender",
        "cd_marital_status",
        "cd_education_status",
        "COUNT(*)",
        "cd_purchase_estimate",
        "COUNT(*)",
        "cd_credit_rating",
        "COUNT(*)",
    ],
    "Q35": [
        "'KY'",
        "cd_gender",
        "cd_marital_status",
        "cd_dep_count",
        "COUNT(*)",
        "MIN(cd_dep_count)",
        "MAX(cd_dep_count)",
        "SUM(cd_dep_count)",
        "cd_dep_employed_count",
        "COUNT(*)",
        "MIN(cd_dep_employed_count)",
        "MAX(cd_dep_employed_count)",
        "SUM(cd_dep_employed_count)",
        "cd_dep_college_count",
        "COUNT(*)",
        "MIN(cd_dep_college_count)",
        "MAX(cd_dep_college_count)",
        "SUM(cd_dep_college_count)",
    ],
}


@pytest.mark.parametrize(
    ("query_id", "web_customers"), [("Q10", "1, 2, 3"), ("Q35", "1, 2, 3"), ("Q69", "99")], ids=["Q10", "Q35", "Q69"]
)
def test_customer_demographics_keep_groups_with_a_missing_value(
    adapter, tmp_path: Path, query_id: str, web_customers: str
) -> None:
    tables = {
        "customer": """
            SELECT i AS c_customer_sk, 1 AS c_current_addr_sk, i AS c_current_cdemo_sk FROM range(1, 4) t(i)
        """,
        "customer_address": "SELECT 1 AS ca_address_sk, 'here' AS ca_county, 'KY' AS ca_state",
        "customer_demographics": DEMOGRAPHICS,
        "date_dim": "SELECT 1 AS d_date_sk, 2001 AS d_year, 4 AS d_moy, 2 AS d_qoy",
        "store_sales": "SELECT 1 AS ss_sold_date_sk, i AS ss_customer_sk FROM range(1, 4) t(i)",
        "web_sales": f"SELECT 1 AS ws_sold_date_sk, unnest([{web_customers}]) AS ws_bill_customer_sk",
        "catalog_sales": "SELECT 1 AS cs_sold_date_sk, 98 AS cs_ship_customer_sk",
    }
    columns = DEMOGRAPHIC_COLUMNS[query_id]
    sql = f"SELECT {', '.join(columns)} FROM customer_demographics GROUP BY ALL ORDER BY cd_gender NULLS LAST"
    parameters = {"year": 2001, "month": 4, "counties": ["here"], "states": ["KY"], "aggone": "min"}

    with parameter_overrides({int(query_id[1:]): parameters}):
        actual, expected = _rows(adapter, tmp_path, query_id, tables, sql)

    assert _with_nan_as_missing(actual) == expected
    assert [row[columns.index("cd_gender")] for row in expected] == ["F", "M", None]


def test_q13_reports_no_total_when_every_wholesale_cost_is_missing(adapter, tmp_path: Path) -> None:
    tables = {
        "store_sales": """
            SELECT 1 AS ss_store_sk, 1 AS ss_cdemo_sk, 1 AS ss_hdemo_sk, 1 AS ss_addr_sk, 1 AS ss_sold_date_sk,
                4 AS ss_quantity, 120.0::DOUBLE AS ss_sales_price, 480.0::DOUBLE AS ss_ext_sales_price,
                NULL::DOUBLE AS ss_ext_wholesale_cost, 150.0::DOUBLE AS ss_net_profit
        """,
        "store": "SELECT 1 AS s_store_sk",
        "customer_demographics": """
            SELECT 1 AS cd_demo_sk, 'D' AS cd_marital_status, '2 yr Degree' AS cd_education_status
        """,
        "household_demographics": "SELECT 1 AS hd_demo_sk, 3 AS hd_dep_count",
        "customer_address": "SELECT 1 AS ca_address_sk, 'United States' AS ca_country, 'CO' AS ca_state",
        "date_dim": "SELECT 1 AS d_date_sk, 2001 AS d_year",
    }
    sql = """
        SELECT AVG(ss_quantity), AVG(ss_ext_sales_price), AVG(ss_ext_wholesale_cost), SUM(ss_ext_wholesale_cost)
        FROM store_sales
    """
    parameters = {"year": 2001, "demo1_marital": "D", "demo1_education": "2 yr Degree", "states1": ["CO"]}

    with parameter_overrides({13: parameters}):
        actual, expected = _rows(adapter, tmp_path, "Q13", tables, sql)

    assert _with_nan_as_missing(actual) == expected == [(4.0, 480.0, None, None)]


def test_q85_keeps_returns_whose_reason_has_no_description(adapter, tmp_path: Path) -> None:
    tables = {
        "web_sales": """
            SELECT 1 AS ws_item_sk, i AS ws_order_number, 1 AS ws_web_page_sk, 1 AS ws_sold_date_sk,
                i AS ws_quantity, 120.0::DOUBLE AS ws_sales_price, 150.0::DOUBLE AS ws_net_profit
            FROM range(1, 3) t(i)
        """,
        "web_returns": """
            SELECT 1 AS wr_item_sk, i AS wr_order_number, 1 AS wr_refunded_cdemo_sk, 1 AS wr_returning_cdemo_sk,
                1 AS wr_refunded_addr_sk, i AS wr_reason_sk, 5.0::DOUBLE AS wr_refunded_cash, 2.0::DOUBLE AS wr_fee
            FROM range(1, 3) t(i)
        """,
        "web_page": "SELECT 1 AS wp_web_page_sk",
        "customer_demographics": """
            SELECT 1 AS cd_demo_sk, 'M' AS cd_marital_status, '4 yr Degree' AS cd_education_status
        """,
        "customer_address": "SELECT 1 AS ca_address_sk, 'KY' AS ca_state, 'United States' AS ca_country",
        "date_dim": "SELECT 1 AS d_date_sk, 1998 AS d_year",
        "reason": "SELECT * FROM (VALUES (1, 'known'), (2, NULL)) t(r_reason_sk, r_reason_desc)",
    }
    sql = """
        SELECT SUBSTR(r_reason_desc, 1, 20), AVG(ws_quantity), AVG(wr_refunded_cash), AVG(wr_fee)
        FROM web_sales JOIN web_returns ON ws_order_number = wr_order_number
        JOIN reason ON wr_reason_sk = r_reason_sk GROUP BY r_reason_desc ORDER BY 1 NULLS LAST
    """
    parameters = {
        "year": 1998,
        "marital_statuses": ["M", "D", "U"],
        "education_statuses": ["4 yr Degree", "Primary", "Advanced Degree"],
        "states": ["KY", "GA", "NM", "MT", "OR", "IN", "WI", "MO", "WV"],
    }

    with parameter_overrides({85: parameters}):
        actual, expected = _rows(adapter, tmp_path, "Q85", tables, sql)

    assert actual == expected == [("known", 1.0, 5.0, 2.0), (None, 2.0, 5.0, 2.0)]
