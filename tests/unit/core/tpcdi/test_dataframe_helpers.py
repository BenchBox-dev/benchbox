from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pyarrow as pa
import pytest

pytest.importorskip("polars")

from benchbox.core.tpcdi.dataframe.common import EPOCH_1800, Warehouse, empty_table
from benchbox.core.tpcdi.dataframe.family.staging import _phones
from benchbox.core.tpcdi.dataframe.family.steps import _cents_to_decimal, fifty_two_week_window
from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]


@pytest.fixture
def ctx():
    return PolarsDataFrameAdapter().create_context()


def test_cents_convert_to_exact_decimals(ctx):
    rows = ctx.from_arrow(pa.table({"c": [12345]}))
    value = _cents_to_decimal(ctx, ctx.col("c"), "FactCashBalances", "Cash")
    assert ctx.to_arrow(rows.select(value))["Cash"].to_pylist() == [Decimal("123.45")]


def test_the_window_takes_the_earliest_date_among_equal_extremes_and_excludes_the_day_a_year_back(ctx):
    market = pa.table(
        {
            "dm_date": [date(2015, 3, 1), date(2015, 6, 1), date(2015, 9, 1), date(2016, 3, 1)],
            "dm_s_symb": ["A"] * 4,
            "dm_high": [Decimal("9.00"), Decimal("5.00"), Decimal("5.00"), Decimal("1.00")],
            "dm_low": [Decimal("1.00"), Decimal("2.00"), Decimal("2.00"), Decimal("3.00")],
        }
    )
    window = fifty_two_week_window(ctx, ctx.from_arrow(market)).filter(ctx.col("dm_date") == ctx.lit(date(2016, 3, 1)))
    (last,) = ctx.to_arrow(window).to_pylist()
    assert last["fiftytwoweekhigh"] == Decimal("5.00")
    assert EPOCH_1800 + timedelta(days=last["high_days"]) == date(2015, 6, 1)
    assert last["fiftytwoweeklow"] == Decimal("2.00")
    assert EPOCH_1800 + timedelta(days=last["low_days"]) == date(2015, 6, 1)


def test_phone_formats_follow_the_available_parts(ctx):
    frame = pa.table(
        {
            "phone1_ctry": ["1", None, "1"],
            "phone1_area": ["726", "726", None],
            "phone1_local": ["555", "555", None],
            "phone1_ext": [None, "9", None],
        }
    )
    phones = ctx.from_arrow(frame).select(_phones(ctx)[0])
    assert ctx.to_arrow(phones)["src_phone1"].to_pylist() == ["+1 (726) 555", "(726) 5559", None]


def test_appends_after_a_replace_stay_a_full_overwrite_and_plain_appends_stay_incremental():
    wh = Warehouse(sink=lambda _: None, tables={name: empty_table(name) for name in ("StatusType", "TradeType")})
    active = pa.table({"ST_ID": ["ACTV"], "ST_NAME": ["Active"]})
    inactive = pa.table({"ST_ID": ["INAC"], "ST_NAME": ["Inactive"]})
    trade_type = pa.table({"TT_ID": ["TMB"], "TT_NAME": ["Market Buy"], "TT_IS_SELL": [False], "TT_IS_MRKT": [True]})
    wh.replace("StatusType", active)
    wh.append("StatusType", inactive)
    wh.append("TradeType", trade_type)

    pending = wh.take_pending()
    assert pending["StatusType"] is None
    assert pending["TradeType"]["TT_ID"].to_pylist() == ["TMB"]
    assert wh.tables["StatusType"]["ST_ID"].to_pylist() == ["ACTV", "INAC"]
    assert wh.take_pending() == {}
