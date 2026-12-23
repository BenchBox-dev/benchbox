from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

pl = pytest.importorskip("polars")

from benchbox.core.tpcdi.dataframe.common import Warehouse
from benchbox.core.tpcdi.dataframe.ingest import phone
from benchbox.core.tpcdi.dataframe.polars_support import (
    PolarsWarehouse,
    cents_to_decimal,
    empty_table,
    half_away_quotient,
)
from benchbox.core.tpcdi.dataframe.shared import fifty_two_week_window

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]


@pytest.mark.parametrize(
    ("numerator", "denominator", "expected"),
    [(5, 2, 3), (-5, 2, -3), (5, -2, -3), (7, 2, 4), (1, 3, 0), (-1, 3, 0), (2, 3, 1)],
)
def test_quotients_round_half_away_from_zero(numerator, denominator, expected):
    frame = pl.DataFrame({"n": [numerator], "d": [denominator]})
    assert frame.select(half_away_quotient(pl.col("n"), pl.col("d")))[0, 0] == expected


def test_cents_convert_to_exact_decimals():
    assert pl.DataFrame({"c": [12345]}).select(cents_to_decimal(pl.col("c"), 10))[0, 0] == Decimal("123.45")


def test_the_window_takes_the_earliest_date_among_equal_extremes_and_excludes_the_day_a_year_back():
    market = pl.DataFrame(
        {
            "dm_date": [date(2015, 3, 1), date(2015, 6, 1), date(2015, 9, 1), date(2016, 3, 1)],
            "dm_s_symb": ["A"] * 4,
            "dm_close": [Decimal("1.00")] * 4,
            "dm_high": [Decimal("9.00"), Decimal("5.00"), Decimal("5.00"), Decimal("1.00")],
            "dm_low": [Decimal("1.00"), Decimal("2.00"), Decimal("2.00"), Decimal("3.00")],
            "dm_vol": [1, 1, 1, 1],
        }
    )
    last = fifty_two_week_window(market).sort("dm_date").row(3, named=True)
    assert last["fiftytwoweekhigh"] == Decimal("5.00")
    assert last["fiftytwoweekhighdate"] == date(2015, 6, 1)
    assert last["fiftytwoweeklow"] == Decimal("2.00")
    assert last["fiftytwoweeklowdate"] == date(2015, 6, 1)


def test_phone_formats_follow_the_available_parts():
    frame = pl.DataFrame(
        {
            "phone1_ctry": ["1", None, "1"],
            "phone1_area": ["726", "726", None],
            "phone1_local": ["555", "555", None],
            "phone1_ext": [None, "9", None],
        }
    )
    assert frame.select(phone("phone1"))["phone1"].to_list() == ["+1 (726) 555", "(726) 5559", None]


def test_appends_after_a_replace_stay_a_full_overwrite_and_plain_appends_stay_incremental():
    shell = Warehouse(
        sink=lambda _: None,
        tables={
            "FactHoldings": empty_table("FactHoldings").to_arrow(),
            "StatusType": empty_table("StatusType").to_arrow(),
        },
    )
    wh = PolarsWarehouse(shell)
    row = pl.DataFrame({"ST_ID": ["ACTV"], "ST_NAME": ["Active"]})
    wh.replace("StatusType", row)
    wh.append("StatusType", row)
    wh.append("FactHoldings", empty_table("FactHoldings"))
    pending = shell.take_pending()
    assert pending["StatusType"] is None
    assert pending["FactHoldings"].num_rows == 0
    assert wh.tables["StatusType"].height == 2
    assert shell.take_pending() == {}
