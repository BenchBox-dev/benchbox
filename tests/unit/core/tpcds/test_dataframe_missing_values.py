from __future__ import annotations

import importlib
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import duckdb
import pandas as pd
import pytest

from benchbox.core.equivalence.dataframe_surface import materialize_rows
from benchbox.core.tpcds.dataframe_queries import TPCDS_DATAFRAME_QUERIES, queries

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
