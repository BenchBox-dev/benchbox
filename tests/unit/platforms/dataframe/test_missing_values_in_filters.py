from __future__ import annotations

import importlib
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import duckdb
import pandas as pd
import pytest

from benchbox._vendor import sqlglot
from benchbox.core.equivalence.dataframe_surface import materialize_rows
from benchbox.core.joinorder.dataframe_queries import _filter_pandas, _qualified
from benchbox.core.tpcds.dataframe_queries import TPCDS_DATAFRAME_QUERIES
from benchbox.core.tpcds.dataframe_queries.parameters import get_parameters

pytestmark = [pytest.mark.unit, pytest.mark.medium]

ADAPTERS = {"pandas": ("pandas_df", "PandasDataFrameAdapter"), "dask": ("dask_df", "DaskDataFrameAdapter")}

Q39_TABLES = {
    "warehouse": "SELECT 1::BIGINT AS w_warehouse_sk, 'North' AS w_warehouse_name",
    "item": "SELECT i::BIGINT AS i_item_sk FROM range(1, 5) t(i)",
    "date_dim": "SELECT m::BIGINT AS d_date_sk, 2001 AS d_year, m::INTEGER AS d_moy FROM range(1, 3) t(m)",
    "inventory": """
        SELECT item::BIGINT AS inv_item_sk, 1::BIGINT AS inv_warehouse_sk, month::BIGINT AS inv_date_sk,
               CASE item WHEN 1 THEN CASE WHEN n = 0 THEN 100 ELSE 0 END
                         WHEN 2 THEN NULL
                         WHEN 3 THEN 0
                         ELSE CASE WHEN n = 0 THEN NULL WHEN n = 1 THEN 90 ELSE 0 END END::INTEGER
                   AS inv_quantity_on_hand
        FROM range(1, 5) i(item), range(1, 3) m(month), range(5) r(n)
    """,
}
Q39_SQL = """
    WITH inv AS (
        SELECT inv_warehouse_sk AS w, inv_item_sk AS i, d_moy, avg(inv_quantity_on_hand) AS mean,
               stddev_samp(inv_quantity_on_hand) AS stdev
        FROM inventory JOIN date_dim ON inv_date_sk = d_date_sk WHERE d_year = 2001 GROUP BY ALL
    ), cov AS (
        SELECT w, i, d_moy, mean, CASE mean WHEN 0 THEN NULL ELSE stdev / mean END AS cov FROM inv
        WHERE CASE mean WHEN 0 THEN 0 ELSE stdev / mean END > 1
    )
    SELECT a.*, b.* FROM cov a JOIN cov b USING (w, i) WHERE a.d_moy = 1 AND b.d_moy = 2 AND a.cov > {minimum}
    ORDER BY a.w, a.i
"""
Q91_TABLES = {
    "call_center": "SELECT 1::BIGINT AS cc_call_center_sk, 'C1' AS cc_call_center_id, 'Main' AS cc_name, 'Ann' AS cc_manager",
    "date_dim": "SELECT 1::BIGINT AS d_date_sk, 1999 AS d_year, 11 AS d_moy",
    "catalog_returns": """
        SELECT 1::BIGINT AS cr_call_center_sk, 1::BIGINT AS cr_returned_date_sk,
               i::BIGINT AS cr_returning_customer_sk, (i * 1.25)::DECIMAL(7, 2) AS cr_net_loss
        FROM range(1, 5) t(i)
    """,
    "customer": """
        SELECT i::BIGINT AS c_customer_sk, 1::BIGINT AS c_current_cdemo_sk, i::BIGINT AS c_current_hdemo_sk,
               i::BIGINT AS c_current_addr_sk FROM range(1, 5) t(i)
    """,
    "customer_demographics": "SELECT 1::BIGINT AS cd_demo_sk, 'M' AS cd_marital_status, 'Unknown' AS cd_education_status",
    "household_demographics": """
        SELECT i::BIGINT AS hd_demo_sk, CASE i WHEN 3 THEN NULL ELSE '0-500' END AS hd_buy_potential
        FROM range(1, 5) t(i)
    """,
    "customer_address": """
        SELECT i::BIGINT AS ca_address_sk, CASE i WHEN 2 THEN NULL WHEN 4 THEN -5 ELSE -7 END::DECIMAL(5, 2)
                   AS ca_gmt_offset FROM range(1, 5) t(i)
    """,
}
Q91_SQL = """
    SELECT cc_call_center_id, cc_name, cc_manager, sum(cr_net_loss)
    FROM call_center, catalog_returns, date_dim, customer, customer_demographics, household_demographics,
         customer_address
    WHERE cr_call_center_sk = cc_call_center_sk AND cr_returned_date_sk = d_date_sk
      AND cr_returning_customer_sk = c_customer_sk AND cd_demo_sk = c_current_cdemo_sk
      AND hd_demo_sk = c_current_hdemo_sk AND ca_address_sk = c_current_addr_sk AND d_year = 1999 AND d_moy = 11
      AND cd_marital_status = 'M' AND cd_education_status = 'Unknown'
      AND hd_buy_potential LIKE '0-500%' AND ca_gmt_offset = -7
    GROUP BY ALL
"""


@pytest.fixture(params=ADAPTERS)
def adapter(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[object]:
    pytest.importorskip(request.param)
    module, name = ADAPTERS[request.param]
    options = {"working_dir": tmp_path / "work", "execution_engine": "threaded"} if request.param == "dask" else {}
    built = getattr(importlib.import_module(f"benchbox.platforms.dataframe.{module}"), name)(**options)
    yield built
    if hasattr(built, "close"):
        built.close()


def _rows(adapter, folder: Path, query_id: str, tables: dict[str, str], sql: str) -> tuple[list, list]:
    context = adapter.create_context()
    with closing(duckdb.connect()) as connection:
        for table, select in tables.items():
            path = folder / f"{table}.parquet"
            connection.execute(f"COPY ({select}) TO '{path}' (FORMAT parquet)")
            connection.execute(f"CREATE VIEW {table} AS FROM '{path}'")
            adapter.load_table(context, table, [path])
        expected = connection.execute(sql).fetchall()
    query = next(query for query in TPCDS_DATAFRAME_QUERIES.get_all_queries() if query.query_id == query_id)
    result = query.pandas_impl(context)
    return materialize_rows(result.compute() if hasattr(result, "compute") else result), expected


@pytest.mark.parametrize(("query_id", "minimum"), [("Q39", 0), ("Q39b", 1.5)])
def test_q39_skips_groups_without_a_quantity(adapter, tmp_path: Path, query_id: str, minimum: float) -> None:
    assert get_parameters(39).get("months") == [1, 2]

    actual, expected = _rows(adapter, tmp_path, query_id, Q39_TABLES, Q39_SQL.format(minimum=minimum))

    assert expected
    assert [row[1] for row in actual] == [row[1] for row in expected]
    assert [row[3:5] for row in actual] == [pytest.approx(row[3:5]) for row in expected]


def test_q91_skips_customers_without_a_buying_group_or_time_zone(adapter, tmp_path: Path) -> None:
    actual, expected = _rows(adapter, tmp_path, "Q91", Q91_TABLES, Q91_SQL)

    assert len(expected) == 1
    assert actual == expected


@pytest.mark.parametrize(
    ("predicate", "expected"),
    [
        ("t.title LIKE '%a%' AND t.year BETWEEN 2000 AND 2010", [1]),
        ("t.title LIKE '%a%' OR t.year BETWEEN 2000 AND 2010", [1, 2, 3, 5]),
        ("t.title NOT LIKE '%a%' AND t.year BETWEEN 2000 AND 2010", [3]),
        ("NOT (t.year BETWEEN 2002 AND 2010)", [1]),
        ("t.title LIKE '%a%' AND NOT (t.year BETWEEN 2002 AND 2010)", [1]),
        ("t.year BETWEEN 2000 AND 2010 AND t.title LIKE '%a%'", [1]),
    ],
)
def test_join_order_filters_treat_a_missing_value_as_sql_does(predicate: str, expected: list[int]) -> None:
    rows = {"id": [1, 2, 3, 4, 5], "title": ["a", "a", "b", None, None], "year": [2001, None, 2002, None, 2003]}
    types = {"id": "int64[pyarrow]", "title": "string", "year": "int64[pyarrow]"}
    frame = pd.DataFrame({_qualified("t", name): pd.Series(values, dtype=types[name]) for name, values in rows.items()})
    condition = sqlglot.parse_one(f"SELECT * FROM t WHERE {predicate}").args["where"].this

    assert _filter_pandas(frame, condition)[_qualified("t", "id")].tolist() == expected
    with closing(duckdb.connect()) as connection:
        t = pd.DataFrame(rows)
        assert connection.execute(f"SELECT id FROM t WHERE {predicate} ORDER BY id").fetchall() == [
            (value,) for value in expected
        ], t.shape


Q50_TABLES = {
    "store": """
        SELECT 1::BIGINT AS s_store_sk, 'Main' AS s_store_name, 1 AS s_company_id, '5' AS s_street_number,
               'Oak' AS s_street_name, 'Ave' AS s_street_type, 'A' AS s_suite_number, 'Ada' AS s_city,
               'Kent' AS s_county, 'MI' AS s_state, '49301' AS s_zip
    """,
    "date_dim": "SELECT d::BIGINT AS d_date_sk, 2000 AS d_year, CASE WHEN d > 5 THEN 9 ELSE 8 END AS d_moy FROM range(1, 9) t(d)",
    "store_sales": """
        SELECT i::BIGINT AS ss_ticket_number, 1::BIGINT AS ss_item_sk, 1::BIGINT AS ss_store_sk, 1::BIGINT AS ss_sold_date_sk,
               CASE i WHEN 2 THEN NULL ELSE i END::BIGINT AS ss_customer_sk FROM range(1, 4) t(i)
    """,
    "store_returns": """
        SELECT i::BIGINT AS sr_ticket_number, 1::BIGINT AS sr_item_sk, 7::BIGINT AS sr_returned_date_sk,
               CASE i WHEN 2 THEN NULL ELSE i END::BIGINT AS sr_customer_sk FROM range(1, 4) t(i)
    """,
}
Q50_SQL = """
    SELECT s_store_name, count(*) FROM store_sales, store_returns, store, date_dim
    WHERE ss_ticket_number = sr_ticket_number AND ss_item_sk = sr_item_sk AND ss_customer_sk = sr_customer_sk
      AND ss_store_sk = s_store_sk AND sr_returned_date_sk = d_date_sk AND d_year = 2000 AND d_moy = 9
    GROUP BY ALL
"""
Q83_TABLES = {
    "item": "SELECT i::BIGINT AS i_item_sk, 'I' || i AS i_item_id FROM range(1, 4) t(i)",
    "date_dim": "SELECT 1::BIGINT AS d_date_sk, DATE '1998-01-02' AS d_date, 1 AS d_week_seq",
    **{
        table: f"""
            SELECT i::BIGINT AS {prefix}_item_sk, 1::BIGINT AS {prefix}_returned_date_sk,
                   CASE WHEN i = {missing} OR n = 1 AND i = 3 THEN NULL ELSE i + n END::INTEGER AS {quantity}
            FROM range(1, 4) t(i), range(2) r(n)
        """
        for table, prefix, quantity, missing in (
            ("store_returns", "sr", "sr_return_quantity", 1),
            ("catalog_returns", "cr", "cr_return_quantity", 2),
            ("web_returns", "wr", "wr_return_quantity", 0),
        )
    },
}
Q83_SQL = """
    WITH sr AS (SELECT i_item_id, sum(sr_return_quantity) AS s FROM store_returns JOIN item ON sr_item_sk = i_item_sk GROUP BY 1),
         cr AS (SELECT i_item_id, sum(cr_return_quantity) AS c FROM catalog_returns JOIN item ON cr_item_sk = i_item_sk GROUP BY 1),
         wr AS (SELECT i_item_id, sum(wr_return_quantity) AS w FROM web_returns JOIN item ON wr_item_sk = i_item_sk GROUP BY 1)
    SELECT i_item_id, s, s / (s + c + w) / 3.0 * 100, c, c / (s + c + w) / 3.0 * 100, w, w / (s + c + w) / 3.0 * 100,
           (s + c + w) / 3.0
    FROM sr JOIN cr USING (i_item_id) JOIN wr USING (i_item_id) ORDER BY 1
"""


def test_q50_does_not_match_a_missing_customer_to_another(adapter, tmp_path: Path) -> None:
    actual, expected = _rows(adapter, tmp_path, "Q50", Q50_TABLES, Q50_SQL)

    assert expected == [("Main", 2)]
    assert [(row[0], sum(row[10:])) for row in actual] == expected


def test_q83_leaves_a_total_empty_when_every_quantity_is_missing(adapter, tmp_path: Path) -> None:
    actual, expected = _rows(adapter, tmp_path, "Q83", Q83_TABLES, Q83_SQL)

    assert [sum(value is None for value in row) for row in expected] == [5, 5, 0]
    assert [
        tuple(None if value is None else pytest.approx(value) if not isinstance(value, str) else value for value in row)
        for row in expected
    ] == actual
