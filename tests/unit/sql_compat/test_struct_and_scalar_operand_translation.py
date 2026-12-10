import re

import pytest

from benchbox.core.query_catalog import _benchmark_instance
from benchbox.platforms.questdb_rewrites import rewrite_query
from benchbox.utils.dialect_utils import translate_sql_query

pytestmark = [pytest.mark.unit, pytest.mark.fast]

TPCDS_Q44_SHAPE = (
    "SELECT v.item_sk FROM (SELECT ss_item_sk AS item_sk, AVG(ss_net_profit) AS rank_col "
    "FROM store_sales AS ss1 WHERE ss_store_sk = 1 GROUP BY ss_item_sk "
    "HAVING AVG(ss_net_profit) > 0.9 * (SELECT AVG(ss_net_profit) AS rank_col FROM store_sales "
    "WHERE ss_store_sk = 1 AND ss_promo_sk IS NULL GROUP BY ss_store_sk)) AS v"
)
TPCDS_Q23_SHAPE = (
    "WITH max_store_sales AS (SELECT MAX(csales) AS tpcds_cmax FROM (SELECT c_customer_sk, "
    "SUM(ss_quantity * ss_sales_price) AS csales FROM store_sales, customer "
    "WHERE ss_customer_sk = c_customer_sk GROUP BY c_customer_sk)) "
    "SELECT c_customer_sk FROM store_sales, customer WHERE ss_customer_sk = c_customer_sk "
    "GROUP BY c_customer_sk HAVING SUM(ss_quantity * ss_sales_price) > (95/100.0) * "
    "(SELECT * FROM max_store_sales)"
)


def test_datafusion_struct_access_keeps_field_names():
    sql = _benchmark_instance("read_primitives").get_queries(dialect="datafusion")["struct_access"]
    assert "NAMED_STRUCT('name', c_name, 'phone', c_phone, 'balance', c_acctbal)" in sql
    assert "ROW(" not in sql


@pytest.mark.parametrize("query", [TPCDS_Q44_SHAPE, TPCDS_Q23_SHAPE])
def test_questdb_scalar_subquery_is_not_an_arithmetic_operand(query):
    sql = rewrite_query(translate_sql_query(query, "questdb", source_dialect="netezza", strict=True))
    assert re.search(r"[*+/-]\s*\(\s*SELECT", sql, re.IGNORECASE) is None
    assert re.search(r"MAX\(\w+\.\w+\)", sql) is not None


def test_questdb_scalar_subquery_that_may_return_several_rows_stays_a_scalar():
    query = (
        "SELECT ss_item_sk FROM store_sales GROUP BY ss_item_sk "
        "HAVING AVG(ss_net_profit) > 0.9 * (SELECT AVG(ss_net_profit) FROM store_sales GROUP BY ss_store_sk)"
    )
    sql = rewrite_query(translate_sql_query(query, "questdb", source_dialect="netezza", strict=True))
    assert re.search(r"\*\s*\(\s*SELECT", sql, re.IGNORECASE) is not None
