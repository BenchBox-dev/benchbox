from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pyarrow as pa
import pytest

from benchbox.core.dataframe.window_spec import CalendarAggregate, OrderKey
from benchbox.platforms.dataframe.pandas_family_etl import DaskEngine, PandasEngine, PandasEtlContext

pytest.importorskip("dask")

pytestmark = [pytest.mark.unit, pytest.mark.medium]

ENGINES = {"pandas": PandasEngine, "dask": lambda: DaskEngine(3)}


@pytest.fixture(params=sorted(ENGINES))
def ctx(request) -> PandasEtlContext:
    return PandasEtlContext(ENGINES[request.param]())


def rows(ctx: PandasEtlContext, frame, *names: str) -> list[tuple]:
    table = ctx.to_arrow(frame)
    return sorted(zip(*(table[name].to_pylist() for name in names), strict=True), key=repr)


def partition_counts(ctx: PandasEtlContext, frame, column: str, value) -> list[int]:
    native = frame.native
    if ctx._engine.name == "pandas":
        return [int((native[column] == value).sum())]
    counts = native.map_partitions(
        lambda part: part[[column]].assign(hit=(part[column] == value).astype("int64"))[["hit"]].sum().to_frame().T,
        meta={"hit": "int64"},
    )
    return counts["hit"].compute().tolist()


def test_a_key_spread_over_every_dask_partition_gets_one_ordered_window(ctx):
    table = pa.table(
        {
            "k": pa.array([1, 2, 1, 2, 1, 2, 1, 2, 1], pa.int64()),
            "t": pa.array([5, 4, 3, 2, 1, 9, 8, 7, 6], pa.int64()),
            "v": pa.array(["e", None, "c", "b", None, "i", "h", None, "f"]),
        }
    )
    frame = ctx.from_arrow(table)
    if ctx._engine.name == "dask":
        assert [count > 0 for count in partition_counts(ctx, frame, "k", 1)].count(True) >= 2
    order = [OrderKey("t")]
    result = frame.with_columns(
        ctx.ordered_row_number(order, ["k"]).alias("rn"),
        ctx.ordered_lead("t", order, ["k"]).alias("next_t"),
        ctx.ordered_last_non_null("v", order, ["k"]).alias("filled"),
    )
    assert rows(ctx, result, "k", "t", "rn", "next_t", "filled") == sorted(
        [
            (1, 1, 1, 3, None),
            (1, 3, 2, 5, "c"),
            (1, 5, 3, 6, "e"),
            (1, 6, 4, 8, "f"),
            (1, 8, 5, None, "h"),
            (2, 2, 1, 4, "b"),
            (2, 4, 2, 7, "b"),
            (2, 7, 3, 9, "b"),
            (2, 9, 4, None, "i"),
        ],
        key=repr,
    )


def test_descending_keys_and_null_placement_order_each_key_independently(ctx):
    table = pa.table(
        {
            "k": pa.array([1, 1, 1, 1], pa.int64()),
            "a": pa.array([2, None, 2, 1], pa.int64()),
            "b": pa.array([1, 2, 3, 4]),
        }
    )
    order = [OrderKey("a", descending=True, nulls_last=False), OrderKey("b", descending=True)]
    result = ctx.from_arrow(table).with_columns(ctx.ordered_row_number(order, ["k"]).alias("rn"))
    assert rows(ctx, result, "b", "rn") == [(1, 3), (2, 1), (3, 2), (4, 4)]


def test_a_global_window_numbers_every_row_once(ctx):
    table = pa.table({"t": pa.array([3, 1, 2, 5, 4, 6], pa.int64())})
    result = ctx.from_arrow(table).with_columns(ctx.ordered_row_number([OrderKey("t")]).alias("rn"))
    assert rows(ctx, result, "t", "rn") == [(1, 1), (2, 2), (3, 3), (4, 4), (5, 5), (6, 6)]


def test_calendar_windows_use_months_and_ignore_nulls_across_partitions(ctx):
    start = date(2019, 1, 1)
    days = [start + timedelta(days=offset) for offset in range(0, 900, 7)]
    prices = [None if index % 11 == 0 else Decimal(f"{(index * 37) % 101}.25") for index in range(len(days))]
    table = pa.table(
        {
            "s": pa.array(["a" if index % 2 else "b" for index in range(len(days))]),
            "d": pa.array(days, pa.date32()),
            "p": pa.array(prices, pa.decimal128(8, 2)),
        }
    )
    frame = ctx.from_arrow(table).with_calendar_window(
        partition_by=["s"],
        order_by="d",
        months=12,
        aggregates={"hi": CalendarAggregate("max", "p"), "lo": CalendarAggregate("min", "p")},
    )
    produced = {(s, d): (hi, lo) for s, d, hi, lo in rows(ctx, frame, "s", "d", "hi", "lo")}
    source = list(zip(table["s"].to_pylist(), days, prices, strict=True))
    for symbol, day, _ in source:
        floor = (
            date(day.year - 1, day.month, min(day.day, 28))
            if day.month == 2 and day.day == 29
            else date(day.year - 1, day.month, day.day)
        )
        window = [price for s, d, price in source if s == symbol and floor < d <= day and price is not None]
        expected = (max(window), min(window)) if window else (None, None)
        assert produced[(symbol, day)] == expected


def test_a_row_sharing_its_date_sees_every_row_of_that_date(ctx):
    table = pa.table(
        {
            "s": pa.array(["x", "x", "x"]),
            "d": pa.array([date(2020, 1, 1), date(2020, 1, 1), date(2020, 6, 1)], pa.date32()),
            "p": pa.array([1, 9, 5], pa.int64()),
        }
    )
    frame = ctx.from_arrow(table).with_calendar_window(
        partition_by=["s"], order_by="d", months=12, aggregates={"hi": CalendarAggregate("max", "p")}
    )
    assert rows(ctx, frame, "d", "p", "hi") == [
        (date(2020, 1, 1), 1, 9),
        (date(2020, 1, 1), 9, 9),
        (date(2020, 6, 1), 5, 9),
    ]


def test_null_keys_never_match_in_any_join_shape(ctx):
    left = ctx.from_arrow(pa.table({"a": pa.array([1, None, 2, 2], pa.int64()), "x": pa.array(["p", "q", "r", "s"])}))
    right = ctx.from_arrow(pa.table({"b": pa.array([2, None, 3], pa.int64()), "y": pa.array(["u", "v", "w"])}))
    assert rows(ctx, left.join(right, left_on="a", right_on="b"), "a", "x", "y") == [(2, "r", "u"), (2, "s", "u")]
    assert rows(ctx, left.join(right, left_on="a", right_on="b", how="left"), "a", "x", "y") == sorted(
        [(1, "p", None), (None, "q", None), (2, "r", "u"), (2, "s", "u")], key=repr
    )
    assert rows(ctx, left.join(right, left_on="a", right_on="b", how="semi"), "a", "x") == [(2, "r"), (2, "s")]
    assert rows(ctx, left.join(right, left_on="a", right_on="b", how="anti"), "a", "x") == sorted(
        [(1, "p"), (None, "q")], key=repr
    )


def test_integer_keys_of_different_widths_join_and_cross_join_pairs_every_row(ctx):
    left = ctx.from_arrow(pa.table({"a": pa.array([1, 2, 3], pa.int32())}))
    right = ctx.from_arrow(pa.table({"b": pa.array([2, 3, 4], pa.int64()), "y": pa.array([20, 30, 40])}))
    assert rows(ctx, left.join(right, left_on="a", right_on="b"), "a", "y") == [(2, 20), (3, 30)]
    other = ctx.from_arrow(pa.table({"z": pa.array(["m", "n"])}))
    assert len(rows(ctx, left.join(other, how="cross"), "a", "z")) == 6


def test_group_sums_follow_sql_null_semantics_and_keep_null_keys_together(ctx):
    table = pa.table(
        {
            "k": pa.array([1, 1, None, None, 2], pa.int64()),
            "v": pa.array([Decimal("1.50"), Decimal("2.25"), Decimal("3.00"), None, None], pa.decimal128(8, 2)),
        }
    )
    frame = ctx.from_arrow(table).group_by("k").agg(ctx.col("v").sum().alias("total"), ctx.col("v").max().alias("top"))
    assert rows(ctx, frame, "k", "total", "top") == sorted(
        [(1, Decimal("3.75"), Decimal("2.25")), (None, Decimal("3.00"), Decimal("3.00")), (2, None, None)], key=repr
    )


def test_floor_division_by_zero_is_null_and_rounds_toward_negative_infinity(ctx):
    table = pa.table({"n": pa.array([7, -7, 7, None], pa.int64()), "d": pa.array([2, 2, 0, 2], pa.int64())})
    frame = ctx.from_arrow(table).select(
        ctx.col("n").floordiv(ctx.col("d")).alias("q"), ctx.col("n").floordiv(0).alias("z")
    )
    assert rows(ctx, frame, "q", "z") == sorted([(3, None), (-4, None), (None, None), (None, None)], key=repr)


def test_when_then_otherwise_unifies_widths_and_treats_null_conditions_as_false(ctx):
    table = pa.table(
        {
            "c": pa.array([True, None, False]),
            "a": pa.array([1, 2, 3], pa.int32()),
            "b": pa.array([10, 20, 30], pa.int64()),
            "s": pa.array(["x", "y", "z"], pa.large_string()),
        }
    )
    frame = ctx.from_arrow(table).select(
        ctx.when(ctx.col("c")).then(ctx.col("a")).otherwise(ctx.col("b")).alias("n"),
        ctx.when(ctx.col("c")).then(ctx.lit("first")).otherwise(ctx.col("s")).alias("t"),
        ctx.when(ctx.col("c")).then(ctx.cast_arrow_type(ctx.lit(None), pa.int64())).otherwise(5).alias("nn"),
    )
    assert rows(ctx, frame, "n", "t", "nn") == sorted([(1, "first", None), (20, "y", 5), (30, "z", 5)], key=repr)


def test_date_arithmetic_casts_and_string_joins_match_arrow_semantics(ctx):
    table = pa.table(
        {
            "d": pa.array([date(2020, 3, 1), date(1799, 12, 30), None], pa.date32()),
            "n": pa.array([1, 22, None], pa.int64()),
            "s": pa.array(["a", None, "c"]),
        }
    )
    epoch = date(1800, 1, 1)
    frame = ctx.from_arrow(table).select(
        (ctx.col("d") - ctx.lit(epoch)).dt.total_days().cast_int64().alias("days"),
        (ctx.col("d").dt.year().cast_int64() * 100 + ctx.col("d").dt.month().cast_int64()).alias("ym"),
        ctx.col("n").cast_string().concat_str(ctx.col("s")).alias("joined"),
        ctx.col("n").is_in([1, 22]).alias("hit"),
        ctx.coalesce(ctx.col("n"), ctx.lit(-1)).alias("filled"),
    )
    assert rows(ctx, frame, "days", "ym", "joined", "hit", "filled") == sorted(
        [(80413, 202003, "1a", True, 1), (-2, 179912, None, True, 22), (None, None, None, False, -1)], key=repr
    )
