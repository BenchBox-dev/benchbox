from __future__ import annotations

import os
import signal
from datetime import date, time
from decimal import Decimal

import pytest

pa = pytest.importorskip("pyarrow")
pytest.importorskip("polars")
pytest.importorskip("datafusion")

from benchbox.core.dataframe.window_spec import CalendarAggregate, OrderKey

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.fixture(scope="module", params=["polars", "datafusion", "pyspark"])
def ctx(request):
    if request.param == "polars":
        from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

        yield PolarsDataFrameAdapter().create_context()
    elif request.param == "datafusion":
        from benchbox.platforms.dataframe.datafusion_df import DataFusionDataFrameAdapter

        yield DataFusionDataFrameAdapter().create_context()
    else:
        pytest.importorskip("pyspark")
        if not os.environ.get("JAVA_HOME"):
            pytest.skip("JAVA_HOME must name a supported Java runtime")
        from benchbox.platforms.dataframe.pyspark_df import PySparkDataFrameAdapter

        adapter = PySparkDataFrameAdapter(master="local[1]", shuffle_partitions=1, driver_memory="1g")
        interrupt = signal.getsignal(signal.SIGINT)
        with pytest.MonkeyPatch.context() as patch:
            for name in ("JAVA_HOME", "SPARK_AUTH_SOCKET_TIMEOUT", "SPARK_BUFFER_SIZE"):
                patch.setenv(name, os.environ.get(name, ""))
            try:
                _ = adapter.spark
                yield adapter.create_context()
            finally:
                adapter.close()
                signal.signal(signal.SIGINT, interrupt)


def rows(ctx, frame, *columns):
    table = ctx.to_arrow(frame)
    return sorted(
        (tuple(row[name] for name in columns) for row in table.to_pylist()),
        key=lambda row: tuple((value is None, value) for value in row),
    )


def keyed(**columns):
    return pa.table({name: pa.array(values) for name, values in columns.items()})


def test_duplicate_timestamps_resolve_by_the_sequence_column(ctx):
    table = keyed(
        key=[1, 1, 1, 2],
        stamp=[10, 10, 10, 10],
        seq=[2, 0, 1, 0],
        value=["c", "a", "b", "z"],
    )
    order = [OrderKey("stamp"), OrderKey("seq")]
    frame = ctx.from_arrow(table).with_columns(
        ctx.ordered_row_number(order, ["key"]).alias("position"),
        ctx.ordered_lead("value", order, ["key"]).alias("following"),
    )
    assert rows(ctx, frame, "value", "position", "following") == [
        ("a", 1, "b"),
        ("b", 2, "c"),
        ("c", 3, None),
        ("z", 1, None),
    ]


@pytest.mark.parametrize(
    ("nulls_last", "expected"),
    [(True, {"x": 1, "y": 2, "n": 3}), (False, {"n": 1, "x": 2, "y": 3})],
)
def test_null_ordering_is_explicit_for_both_directions(ctx, nulls_last, expected):
    table = keyed(key=[1, 1, 1], rank=pa.array([5, 1, None], pa.int64()).to_pylist(), tag=["y", "x", "n"])
    order = [OrderKey("rank", nulls_last=nulls_last)]
    frame = ctx.from_arrow(table).with_columns(ctx.ordered_row_number(order, ["key"]).alias("position"))
    assert dict(rows(ctx, frame, "tag", "position")) == expected

    descending = [OrderKey("rank", descending=True, nulls_last=nulls_last)]
    frame = ctx.from_arrow(table).with_columns(ctx.ordered_row_number(descending, ["key"]).alias("position"))
    positions = dict(rows(ctx, frame, "tag", "position"))
    assert positions["n"] == (3 if nulls_last else 1)
    assert positions["y"] < positions["x"]


def test_the_last_non_null_value_carries_forward_in_the_given_order_only(ctx):
    table = keyed(
        key=[1, 1, 1, 1, 2],
        step=[3, 1, 2, 4, 1],
        value=pa.array([None, "a", None, "d", None], pa.string()).to_pylist(),
    )
    frame = ctx.from_arrow(table).with_columns(
        ctx.ordered_last_non_null("value", [OrderKey("step")], ["key"]).alias("filled")
    )
    assert rows(ctx, frame, "key", "step", "filled") == [
        (1, 1, "a"),
        (1, 2, "a"),
        (1, 3, "a"),
        (1, 4, "d"),
        (2, 1, None),
    ]


def test_latest_change_selection_keeps_the_highest_sequence_and_the_first_file_row_on_ties(ctx):
    table = keyed(
        account=[1, 1, 1, 2, 2],
        dsn=[5, 9, 9, 1, 1],
        seq=[0, 1, 2, 3, 4],
        desc=["old", "first nine", "second nine", "one", "also one"],
    )
    frame = (
        ctx.from_arrow(table)
        .with_columns(
            ctx.ordered_row_number([OrderKey("dsn", descending=True), OrderKey("seq")], ["account"]).alias("rank")
        )
        .filter(ctx.col("rank") == ctx.lit(1))
    )
    assert rows(ctx, frame, "account", "desc") == [(1, "first nine"), (2, "one")]


def test_signed_integer_floor_division_matches_the_floor_convention(ctx):
    table = keyed(value=[7, -7, 0, 12345, 2**63 - 3, None], divisor=[2, 2, 5, -7, 2, 2])
    frame = ctx.from_arrow(table).select(
        ctx.col("value"), ctx.col("divisor"), ctx.col("value").floordiv(ctx.col("divisor")).alias("quotient")
    )
    assert rows(ctx, frame, "value", "divisor", "quotient") == [
        (-7, 2, -4),
        (0, 5, 0),
        (7, 2, 3),
        (12345, -7, -1764),
        (2**63 - 3, 2, 2**62 - 2),
        (None, 2, None),
    ]


def test_the_calendar_window_spans_one_year_back_across_a_leap_day(ctx):
    days = [date(2020, 1, 1), date(2020, 2, 29), date(2021, 2, 28), date(2021, 3, 1), date(2021, 3, 2)]
    table = pa.table({"symbol": ["a"] * 5, "day": pa.array(days, pa.date32()), "value": [0, 2, 4, 5, 6]})
    frame = ctx.from_arrow(table).with_calendar_window(
        partition_by=["symbol"],
        order_by="day",
        months=12,
        aggregates={"low": CalendarAggregate("min", "value"), "high": CalendarAggregate("max", "value")},
    )
    assert rows(ctx, frame, "day", "low", "high") == [
        (date(2020, 1, 1), 0, 0),
        (date(2020, 2, 29), 0, 2),
        (date(2021, 2, 28), 2, 4),
        (date(2021, 3, 1), 4, 5),
        (date(2021, 3, 2), 4, 6),
    ]


def test_the_calendar_window_includes_peers_on_the_same_date_and_keeps_partitions_apart(ctx):
    table = pa.table(
        {
            "symbol": ["a", "a", "b"],
            "day": pa.array([date(2020, 5, 1)] * 3, pa.date32()),
            "value": [3, 9, 100],
        }
    )
    frame = ctx.from_arrow(table).with_calendar_window(
        partition_by=["symbol"], order_by="day", months=12, aggregates={"high": CalendarAggregate("max", "value")}
    )
    assert rows(ctx, frame, "symbol", "value", "high") == [("a", 3, 9), ("a", 9, 9), ("b", 100, 100)]


def test_a_typed_empty_table_keeps_its_schema_through_every_operation(ctx):
    schema = pa.schema([("key", pa.int64()), ("stamp", pa.int64()), ("price", pa.decimal128(8, 2))])
    frame = ctx.from_arrow(schema.empty_table()).with_columns(
        ctx.ordered_row_number([OrderKey("stamp")], ["key"]).alias("position"),
        ctx.ordered_lead("stamp", [OrderKey("stamp")], ["key"]).alias("following"),
        ctx.ordered_last_non_null("price", [OrderKey("stamp")], ["key"]).alias("filled"),
    )
    result = ctx.to_arrow(frame)
    assert result.num_rows == 0
    assert result.schema.field("price").type == pa.decimal128(8, 2)
    assert result.schema.field("filled").type == pa.decimal128(8, 2)
    assert result.schema.field("stamp").type == pa.int64()


def test_text_parses_into_exact_typed_columns(ctx):
    table = pa.table(
        {
            "day": ["2020-02-29", None],
            "stamp": ["2012-05-05T09:00:01", None],
            "price": ["12.34", None],
            "count": ["-12", None],
        }
    )
    frame = ctx.from_arrow(table).select(
        ctx.parse_text(ctx.col("day"), pa.date32()).alias("day"),
        ctx.parse_text(ctx.col("stamp"), pa.timestamp("us")).alias("stamp"),
        ctx.parse_text(ctx.col("price"), pa.decimal128(8, 2)).alias("price"),
        ctx.parse_text(ctx.col("count"), pa.int16()).alias("count"),
    )
    result = ctx.to_arrow(frame)
    assert result.schema.types == [pa.date32(), pa.timestamp("us"), pa.decimal128(8, 2), pa.int16()]
    assert result.to_pylist()[0]["price"] == Decimal("12.34")
    assert result.to_pylist()[1] == {"day": None, "stamp": None, "price": None, "count": None}


def test_canonical_time_and_boolean_text_matches_arrow_input(ctx):
    clock_type = pa.time64("ns")
    table = pa.table(
        {
            "clock": pa.array([time(0, 0), time(23, 59, 59), None], clock_type),
            "clock_text": ["00:00:00", "23:59:59", None],
            "flag": ["true", "false", None],
        }
    )
    frame = ctx.from_arrow(table).with_columns(
        ctx.parse_text(ctx.col("clock_text"), clock_type).alias("parsed_clock"),
        ctx.parse_text(ctx.col("flag"), pa.bool_()).alias("parsed_flag"),
    )
    result = ctx.to_arrow(frame)
    assert result["clock"].type == result["parsed_clock"].type
    if pa.types.is_time(result["clock"].type):
        expected = [time(0, 0), time(23, 59, 59), None]
    else:
        expected = ["00:00:00", "23:59:59", None]
    assert result["clock"].to_pylist() == result["parsed_clock"].to_pylist() == expected
    assert result["parsed_flag"].to_pylist() == [True, False, None]


def test_string_operations_use_character_positions_and_preserve_nulls(ctx):
    table = keyed(text=["  é🙂a  ", "none", None, "x-x", "a\n"])
    text = ctx.col("text").str
    frame = ctx.from_arrow(table).with_columns(
        text.trim().alias("trimmed"),
        text.rtrim("ax- ").alias("trailing"),
        text.position("a").alias("position"),
        text.regex_find("[a]").alias("match"),
    )
    assert rows(ctx, frame, "text", "trimmed", "trailing", "position", "match") == [
        ("  é🙂a  ", "é🙂a", "  é🙂", 5, 4),
        ("a\n", "a\n", "a\n", 1, 0),
        ("none", "none", "none", 0, None),
        ("x-x", "x-x", "", 0, None),
        (None, None, None, None, None),
    ]


def test_date_offsets_cross_leap_days_with_negative_and_null_offsets(ctx):
    table = keyed(day=[date(2020, 2, 29), date(2020, 3, 1), date(2020, 2, 28), None], offset=[-1, 1, None, 1])
    day = ctx.col("day").dt
    frame = ctx.from_arrow(table).with_columns(
        day.offset_days(ctx.col("offset")).alias("shifted"),
        day.offset_years(1).alias("next_year"),
        day.offset_years(-1).alias("last_year"),
    )
    assert rows(ctx, frame, "day", "shifted", "next_year", "last_year") == [
        (date(2020, 2, 28), None, date(2021, 2, 28), date(2019, 2, 28)),
        (date(2020, 2, 29), date(2020, 2, 28), date(2021, 2, 28), date(2019, 2, 28)),
        (date(2020, 3, 1), date(2020, 3, 2), date(2021, 3, 1), date(2019, 3, 1)),
        (None, None, None, None),
    ]


def test_null_safe_comparison_and_horizontal_extrema(ctx):
    table = keyed(a=[3, 2, 1, None, None], b=[3, 5, None, 8, None])
    a, b = ctx.col("a"), ctx.col("b")
    frame = ctx.from_arrow(table).with_columns(
        a.eq_null_safe(b).alias("same"),
        a.eq_null_safe(None).alias("missing"),
        ctx.least(a, b).alias("low"),
        ctx.greatest(a, b).alias("high"),
    )
    assert rows(ctx, frame, "a", "b", "same", "missing", "low", "high") == [
        (1, None, False, False, 1, 1),
        (2, 5, False, False, 2, 5),
        (3, 3, True, False, 3, 3),
        (None, 8, False, True, 8, 8),
        (None, None, True, True, None, None),
    ]
