from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pyarrow as pa
import pytest

from benchbox.core.tpcdi.dataframe.common import OPEN_END
from benchbox.core.tpcdi.dataframe.family import cash_watches
from benchbox.core.tpcdi.dataframe.family.steps import PhaseInputs
from tests.unit.core.tpcdi.family_slice_fixtures import rows_table

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcdi]

DAYS = (date(2017, 7, 7), date(2017, 7, 8), date(2017, 7, 9))


@pytest.fixture(params=["polars", "datafusion"])
def ctx(request):
    pytest.importorskip(request.param)
    if request.param == "polars":
        from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

        context = PolarsDataFrameAdapter().create_context()
    else:
        from benchbox.platforms.dataframe.datafusion_df import DataFusionDataFrameAdapter

        context = DataFusionDataFrameAdapter().create_context()
    dates = rows_table("DimDate", [{"SK_DateID": n, "DateValue": day} for n, day in enumerate(DAYS, start=1)])
    context.register_table("DimDate", context.from_arrow(dates).native)
    return context


def test_cash_balance_follows_logical_account_across_versions(ctx):
    d1, d2, d3 = DAYS
    accounts = rows_table(
        "DimAccount",
        [
            {"AccountID": 17, "SK_AccountID": 21, "SK_CustomerID": 31, "EffectiveDate": d1, "EndDate": d3},
            {
                "AccountID": 17,
                "SK_AccountID": 22,
                "SK_CustomerID": 32,
                "EffectiveDate": d3,
                "EndDate": OPEN_END,
                "IsCurrent": True,
            },
        ],
    )
    historical = pa.table(
        {
            "accountid": [17, 17, 17],
            "ct_dts": [datetime(2017, 7, 8), datetime(2017, 7, 7, 13), datetime(2017, 7, 7)],
            "ct_amt": pa.array([Decimal("2"), Decimal("1"), Decimal("3")], type=pa.decimal128(12, 2)),
        }
    )
    ctx.register_table("DimAccount", ctx.from_arrow(accounts).native)
    ctx.register_table("CashTransactionRaw", ctx.from_arrow(historical).native)

    (change,) = cash_watches.cash_historical(ctx, PhaseInputs(1, d2))
    balances = ctx.to_arrow(change.append).sort_by("SK_DateID")
    assert balances["Cash"].to_pylist() == [Decimal("4.00"), Decimal("6.00")]
    ctx.register_table("FactCashBalances", ctx.from_arrow(balances).native)
    incoming = pa.table(
        {
            "accountid": [17],
            "ct_dts": [datetime(2017, 7, 9)],
            "ct_amt": pa.array([Decimal("-1.50")], type=pa.decimal128(12, 2)),
        }
    )
    ctx.register_table("CashTransactionRaw", ctx.from_arrow(incoming).native)

    (change,) = cash_watches.cash_incremental(ctx, PhaseInputs(2, d3))
    assert ctx.to_arrow(change.append).to_pylist() == [
        {"SK_CustomerID": 32, "SK_AccountID": 22, "SK_DateID": 3, "Cash": Decimal("4.50"), "BatchID": 2},
    ]


def test_watch_removal_reaches_historical_customer_version(ctx):
    d1, d2, d3 = DAYS
    customers = rows_table(
        "DimCustomer",
        [
            {"CustomerID": 17, "SK_CustomerID": 31, "EffectiveDate": d1, "EndDate": d2},
            {"CustomerID": 17, "SK_CustomerID": 32, "EffectiveDate": d2, "EndDate": OPEN_END, "IsCurrent": True},
            {"CustomerID": 18, "SK_CustomerID": 33, "EffectiveDate": d1, "EndDate": OPEN_END, "IsCurrent": True},
        ],
    )
    securities = rows_table(
        "DimSecurity",
        [
            {"Symbol": "ABC", "SK_SecurityID": 41, "EffectiveDate": d1, "EndDate": OPEN_END, "IsCurrent": True},
        ],
    )
    initial = pa.table(
        {
            "w_c_id": [17],
            "w_s_symb": ["ABC"],
            "w_dts": [datetime(2017, 7, 7)],
            "w_action": ["ACTV"],
        }
    )
    for name, table in (("DimCustomer", customers), ("DimSecurity", securities), ("WatchHistoryRaw", initial)):
        ctx.register_table(name, ctx.from_arrow(table).native)
    (change,) = cash_watches.watches_historical(ctx, PhaseInputs(1, d1))
    historical = ctx.to_arrow(change.append)
    assert historical["SK_CustomerID"].to_pylist() == [31]
    assert historical["SK_DateID_DateRemoved"].to_pylist() == [None]
    staged = pa.table(
        {
            "w_c_id": [17, 18, 18],
            "w_s_symb": ["ABC", "ABC", "ABC"],
            "w_dts": [datetime(2017, 7, 8), datetime(2017, 7, 8), datetime(2017, 7, 9)],
            "w_action": ["CNCL", "ACTV", "CNCL"],
        }
    )
    ctx.register_table("FactWatches", ctx.from_arrow(historical).native)
    ctx.register_table("WatchHistoryRaw", ctx.from_arrow(staged).native)

    (change,) = cash_watches.watches_incremental(ctx, PhaseInputs(2, d3))
    replaced, inserted = ctx.to_arrow(change.replace), ctx.to_arrow(change.append)
    assert replaced["SK_CustomerID"].to_pylist() == [31]
    assert replaced["SK_DateID_DateRemoved"].to_pylist() == [2]
    assert replaced["BatchID"].to_pylist() == [2]
    assert inserted["SK_CustomerID"].to_pylist() == [33]
    assert inserted["SK_DateID_DatePlaced"].to_pylist() == [2]
    assert inserted["SK_DateID_DateRemoved"].to_pylist() == [3]
