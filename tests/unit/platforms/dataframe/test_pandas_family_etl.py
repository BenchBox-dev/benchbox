from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal

import pyarrow as pa
import pytest

from benchbox.core.dataframe.window_spec import CalendarAggregate, OrderKey
from benchbox.core.tpcdi import step_timings
from benchbox.core.tpcdi.dataframe.common import Warehouse, empty_table
from benchbox.core.tpcdi.dataframe.family import runner, steps
from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter
from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter
from benchbox.platforms.dataframe.pandas_family_etl import PandasEtlContext, PandasFamilyFrame

pytest.importorskip("dask")

pytestmark = [pytest.mark.unit, pytest.mark.medium]

ENGINES = {
    "pandas": lambda: PandasDataFrameAdapter().create_etl_context(),
    "dask": lambda: DaskDataFrameAdapter(execution_engine="threaded").create_etl_context(partitions=3),
}


@pytest.fixture(params=sorted(ENGINES))
def ctx(request) -> PandasEtlContext:
    return ENGINES[request.param]()


def rows(ctx: PandasEtlContext, frame, *names: str) -> list[tuple]:
    table = ctx.to_arrow(frame)
    return sorted(zip(*(table[name].to_pylist() for name in names), strict=True), key=repr)


def partition_counts(ctx: PandasEtlContext, frame, column: str, value) -> list[int]:
    native = frame.native
    if ctx.partitions is None:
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
    if ctx.partitions is not None:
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


def test_descending_keys_order_independently_with_nulls_last(ctx):
    table = pa.table(
        {
            "k": pa.array([1, 1, 1, 1], pa.int64()),
            "a": pa.array([2, None, 2, 1], pa.int64()),
            "b": pa.array([1, 2, 3, 4]),
        }
    )
    order = [OrderKey("a", descending=True), OrderKey("b", descending=True)]
    result = ctx.from_arrow(table).with_columns(ctx.ordered_row_number(order, ["k"]).alias("rn"))
    assert rows(ctx, result, "b", "rn") == [(1, 2), (2, 4), (3, 1), (4, 3)]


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
        [(80413, 202003, "1a", True, 1), (-2, 179912, None, True, 22), (None, None, None, None, -1)], key=repr
    )


def engine_context(name: str):
    if name == "polars":
        pytest.importorskip("polars")
        from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

        return PolarsDataFrameAdapter().create_context()
    if name == "datafusion":
        pytest.importorskip("datafusion")
        from benchbox.platforms.dataframe.datafusion_df import DataFusionDataFrameAdapter

        return DataFusionDataFrameAdapter().create_context()
    return ENGINES[name]()


@pytest.mark.parametrize("name", ["polars", "datafusion", "pandas", "dask"])
def test_a_calendar_window_over_only_null_values_is_null_on_every_engine(name):
    ctx = engine_context(name)
    table = pa.table(
        {
            "s": pa.array(["x", "x", "x", "y"]),
            "d": pa.array([date(2020, 1, 1), date(2020, 2, 1), date(2021, 6, 1), date(2020, 1, 1)], pa.date32()),
            "p": pa.array([None, Decimal("4.00"), None, Decimal("9.00")], pa.decimal128(8, 2)),
        }
    )
    frame = ctx.from_arrow(table).with_calendar_window(
        partition_by=["s"],
        order_by="d",
        months=12,
        aggregates={"hi": CalendarAggregate("max", "p"), "lo": CalendarAggregate("min", "p")},
    )
    result = ctx.to_arrow(frame)
    produced = sorted(zip(*(result[n].to_pylist() for n in ("s", "d", "hi", "lo")), strict=True), key=repr)
    assert produced == sorted(
        [
            ("x", date(2020, 1, 1), None, None),
            ("x", date(2020, 2, 1), Decimal("4.00"), Decimal("4.00")),
            ("x", date(2021, 6, 1), None, None),
            ("y", date(2020, 1, 1), Decimal("9.00"), Decimal("9.00")),
        ],
        key=repr,
    )


def test_string_operations_use_character_positions_and_sql_null_rules(ctx):
    table = pa.table({"s": pa.array(["  aé.b00  ", None, "x"], pa.large_string())})
    column = ctx.col("s")
    frame = ctx.from_arrow(table).select(
        column.str.trim().alias("trimmed"),
        column.str.rtrim().alias("right"),
        column.str.trim().str.position(".").alias("position"),
        column.str.trim().str.regex_find(r"b0+").alias("found"),
        column.str.trim().str.replace(r"0+$", "").alias("replaced"),
        column.str.trim().str.len_chars().alias("length"),
        column.str.trim().str.slice(1, 2).alias("piece"),
        column.str.trim().str.to_uppercase().alias("upper"),
        column.str.trim().str.starts_with("a").alias("starts"),
    )
    assert rows(
        ctx, frame, "trimmed", "right", "position", "found", "replaced", "length", "piece", "upper", "starts"
    ) == sorted(
        [
            ("aé.b00", "  aé.b00", 3, 3, "aé.b", 6, "é.", "AÉ.B00", True),
            (None, None, None, None, None, None, None, None, None),
            ("x", "x", 0, None, "x", 1, "", "X", False),
        ],
        key=repr,
    )


def test_date_offsets_least_greatest_and_null_safe_equality(ctx):
    table = pa.table(
        {
            "d": pa.array([date(2020, 2, 29), None, date(2019, 3, 1)], pa.date32()),
            "n": pa.array([3, 4, None], pa.int64()),
            "a": pa.array([5, None, None], pa.int64()),
            "b": pa.array([2, 7, None], pa.int64()),
        }
    )
    frame = ctx.from_arrow(table).select(
        ctx.col("d").dt.offset_years(-1).alias("year_back"),
        ctx.col("d").dt.offset_days(ctx.col("n")).alias("later"),
        ctx.col("d").dt.offset_days(-1).alias("day_back"),
        ctx.least(ctx.col("a"), ctx.col("b")).alias("low"),
        ctx.greatest(ctx.col("a"), ctx.col("b")).alias("high"),
        ctx.col("a").eq_null_safe(ctx.col("b")).alias("same"),
    )
    assert rows(ctx, frame, "year_back", "later", "day_back", "low", "high", "same") == sorted(
        [
            (date(2019, 2, 28), date(2020, 3, 3), date(2020, 2, 28), 2, 5, False),
            (None, None, None, 7, 7, False),
            (date(2018, 3, 1), None, date(2019, 2, 28), None, None, True),
        ],
        key=repr,
    )


def test_running_sums_skip_nulls_and_keep_decimals_exact_across_partitions(ctx):
    table = pa.table(
        {
            "k": pa.array([1, 2, 1, 2, 1, 2], pa.int64()),
            "t": pa.array([1, 1, 2, 2, 3, 3], pa.int64()),
            "v": pa.array(
                [Decimal("0.10"), Decimal("1.00"), None, Decimal("2.50"), Decimal("0.20"), Decimal("-0.50")],
                pa.decimal128(12, 2),
            ),
        }
    )
    frame = ctx.from_arrow(table).with_columns(ctx.col("v").cum_sum().over("k", order_by="t").alias("run"))
    assert rows(ctx, frame, "k", "t", "run") == sorted(
        [
            (1, 1, Decimal("0.10")),
            (1, 2, None),
            (1, 3, Decimal("0.30")),
            (2, 1, Decimal("1.00")),
            (2, 2, Decimal("3.50")),
            (2, 3, Decimal("3.00")),
        ],
        key=repr,
    )


def test_unique_row_counts_and_whole_frame_aggregates_cover_every_partition(ctx):
    table = pa.table(
        {
            "k": pa.array([1, 1, 2, 2, 2, 3], pa.int64()),
            "d": pa.array([date(2020, 1, n) for n in (5, 5, 3, 9, 3, 7)], pa.date32()),
        }
    )
    frame = ctx.from_arrow(table)
    assert rows(ctx, frame.select("k", "d").unique(), "k", "d") == sorted(
        [(1, date(2020, 1, 5)), (2, date(2020, 1, 3)), (2, date(2020, 1, 9)), (3, date(2020, 1, 7))], key=repr
    )
    assert rows(
        ctx, frame.select(ctx.col("d").min().alias("first"), ctx.col("d").max().alias("last")), "first", "last"
    ) == [(date(2020, 1, 3), date(2020, 1, 9))]
    counted = frame.select(ctx.lit("rows").alias("label"), ctx.len().cast_string().alias("total"))
    assert rows(ctx, counted, "label", "total") == [("rows", "6")]


def test_unsupported_window_shapes_are_refused_by_name(ctx):
    frame = ctx.from_arrow(pa.table({"k": pa.array([1], pa.int64()), "t": pa.array([1], pa.int64())}))
    with pytest.raises(NotImplementedError, match="place nulls last"):
        order = [OrderKey("t", nulls_last=False)]
        ctx.to_arrow(frame.with_columns(ctx.ordered_row_number(order, ["k"]).alias("rn")))
    with pytest.raises(NotImplementedError, match="filter cannot evaluate a window"):
        frame.filter(ctx.ordered_row_number([OrderKey("t")], ["k"]) == 1)
    with pytest.raises(NotImplementedError, match="decimal columns"):
        ctx.to_arrow(frame.with_columns(ctx.col("t").cum_sum().over("k", order_by="t").alias("run")))


def test_calendar_windows_keep_wide_values_exact_and_refuse_null_dates(ctx):
    days = pa.array([date(2020, 1, 1), date(2020, 1, 2)], pa.date32())
    wide = [9_999_999_999_999_999, 9_999_999_999_999_998]
    table = pa.table({"s": pa.array(["x", "x"]), "d": days, "p": pa.array(wide, pa.int64())})
    window = {"partition_by": ["s"], "order_by": "d", "months": 12}
    frame = ctx.from_arrow(table).with_calendar_window(**window, aggregates={"lo": CalendarAggregate("min", "p")})
    assert rows(ctx, frame, "p", "lo") == [(wide[1], wide[1]), (wide[0], wide[0])]
    undated = table.set_column(1, "d", pa.array([date(2020, 1, 1), None], pa.date32()))
    with pytest.raises(ValueError, match="contains nulls"):
        ctx.to_arrow(
            ctx.from_arrow(undated).with_calendar_window(**window, aggregates={"lo": CalendarAggregate("min", "p")})
        )


def test_whole_frame_aggregates_of_only_nulls_are_null(ctx):
    frame = ctx.from_arrow(pa.table({"v": pa.array([None, None], pa.decimal128(8, 2))}))
    totals = frame.select(ctx.col("v").sum().alias("total"), ctx.col("v").max().alias("top"))
    assert rows(ctx, totals, "total", "top") == [(None, None)]


@pytest.mark.parametrize("with_append", [False, True])
def test_dask_computes_shared_partitions_once_for_all_outputs(with_append):
    ctx = ENGINES["dask"]()
    money = pa.decimal128(20, 2)
    amounts = [Decimal("9007199254740992.01"), None, Decimal("-0.01"), None, Decimal("1.23"), None]
    source = ctx.from_arrow(pa.table({"key": range(6), "cash": pa.array(amounts, money)})).native
    computed = []

    def record(part):
        computed.append(len(part))
        return part

    shared = PandasFamilyFrame(source.map_partitions(record, meta=source._meta), ctx)
    replace = shared.filter(ctx.col("key") < ctx.lit(2))
    append = shared.filter(ctx.col("key") >= ctx.lit(2)) if with_append else None
    replaced, appended, alerted = ctx.to_arrow_all((replace, append, shared))

    assert len(computed) == source.npartitions > 1
    assert sum(computed) == len(amounts)
    assert replaced["cash"].to_pylist() == amounts[:2]
    assert alerted["cash"].to_pylist() == amounts
    assert replaced["cash"].type == alerted["cash"].type == money
    if with_append:
        assert appended["cash"].type == money
        assert appended["cash"].to_pylist() == amounts[2:]
    else:
        assert appended is None


@pytest.mark.parametrize("fail", [False, True])
def test_dask_materialization_is_timed_once_and_precedes_publication(tmp_path, monkeypatch, fail):
    ctx = ENGINES["dask"]()
    table = "StatusType"
    commits, emitted = [], []
    warehouse = Warehouse(sink=emitted.append, tables={table: empty_table(table)})
    run = runner.FamilyRun(ctx, warehouse, tmp_path, lambda tables, pending: commits.append(pending))
    rows = ctx.from_arrow(pa.table({"ST_ID": ["ACTV"], "ST_NAME": ["Active"]}))
    messages = ctx.from_arrow(empty_table("DImessages"))
    change = steps.TableChange(table, replace=rows, append=rows, messages=messages)
    step = steps.FamilyStep("status", table, (), lambda view, inputs: [change])
    inputs = steps.PhaseInputs(1, date(2020, 1, 1))
    compute = ctx.adapter.compute_all
    calls = []

    def materialize(frames):
        calls.append(len(frames))
        if fail:
            raise RuntimeError("joint computation failed")
        return compute(frames)

    monkeypatch.setattr(ctx.adapter, "compute_all", materialize)
    ticks = iter((0.0, 1.0, 4.0, 10.0))
    monkeypatch.setattr(step_timings, "mono_time", lambda: next(ticks))
    monkeypatch.setattr(step_timings, "elapsed_seconds", lambda started: next(ticks) - started)
    step_timings.reset()
    if fail:
        with pytest.raises(RuntimeError, match="joint computation failed"):
            run._publish(ctx, [step], inputs)
        assert not commits and not emitted and not warehouse.pending
        assert warehouse.rows(table) == 0
    else:
        run._publish(ctx, [step], inputs)
        assert len(commits) == 1
        assert warehouse.rows(table) == 2
    assert calls == [3]
    step_timings.write(tmp_path)
    entries = json.loads((tmp_path / step_timings.TIMINGS_FILE).read_text(encoding="utf-8"))
    expected = ["execution"] if fail else ["execution", "conversion", "publication"]
    assert [entry["part"] for entry in entries] == expected
    assert entries[0]["seconds"] == (1.0 if fail else 7.0)
    step_timings.reset()
