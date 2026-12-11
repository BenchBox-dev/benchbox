from __future__ import annotations

from types import SimpleNamespace

import pandas as pd
import pytest

from benchbox.core.tpcds.dataframe_queries import queries

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcds]


def _context():
    tables = {
        "date_dim": pd.DataFrame({"d_date_sk": [1], "d_quarter_name": ["1998Q1"]}),
        "item": pd.DataFrame({"i_item_sk": [1], "i_item_id": ["I1"], "i_item_desc": ["desc"]}),
        "store": pd.DataFrame({"s_store_sk": [1], "s_state": ["TN"]}),
        "store_sales": pd.DataFrame(
            {
                "ss_sold_date_sk": [1],
                "ss_item_sk": [1],
                "ss_store_sk": [1],
                "ss_customer_sk": [None],
                "ss_ticket_number": [7],
                "ss_quantity": [3],
            }
        ),
        "store_returns": pd.DataFrame(
            {
                "sr_returned_date_sk": [1],
                "sr_item_sk": [1],
                "sr_customer_sk": [None],
                "sr_ticket_number": [7],
                "sr_return_quantity": [1],
            }
        ),
        "catalog_sales": pd.DataFrame(
            {
                "cs_sold_date_sk": [1],
                "cs_item_sk": [1],
                "cs_bill_customer_sk": [None],
                "cs_quantity": [2],
            }
        ),
    }
    return SimpleNamespace(get_table=tables.__getitem__)


def test_q17_pandas_does_not_join_rows_on_null_customer_keys(monkeypatch):
    monkeypatch.setattr(queries, "get_parameters", lambda _query: {"year": 1998, "quarter": 1})

    assert len(queries.q17_pandas_impl(_context())) == 0
