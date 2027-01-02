from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import duckdb
import pyarrow as pa
import pytest

from benchbox.core.equivalence.cross_surface import find_cross_surface_divergences
from benchbox.core.equivalence.dataframe_surface import build_dataframe_contexts_from_specs, materialize_rows
from benchbox.core.tpchavoc.validation import ResultValidator

pytestmark = [pytest.mark.unit, pytest.mark.medium]

LARGE = Decimal("90071992547409.93")
_OPEN_ADAPTERS: list[Any] = []


@pytest.fixture(autouse=True)
def _close_adapters():
    yield
    while _OPEN_ADAPTERS:
        _OPEN_ADAPTERS.pop().close()


def _context(engine: str, table: pa.Table) -> Any:
    pd = pytest.importorskip("pandas")
    if engine == "dask":
        pytest.importorskip("dask")
        import dask.dataframe as dd

        from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter

        adapter = DaskDataFrameAdapter(execution_engine="threaded")
        _OPEN_ADAPTERS.append(adapter)
        ctx = adapter.create_context()
        ctx.register_table("t", dd.from_pandas(table.to_pandas(types_mapper=pd.ArrowDtype), npartitions=3))
        return ctx
    from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter

    ctx = PandasDataFrameAdapter().create_context()
    ctx.register_table("t", table.to_pandas(types_mapper=pd.ArrowDtype))
    return ctx


def _money(keys: list[int], amounts: list[Decimal | None], precision: int = 30) -> pa.Table:
    return pa.table({"k": keys, "v": pa.array(amounts, pa.decimal256(precision, 2))})


@pytest.mark.parametrize("engine", ["pandas", "dask"])
def test_a_grouped_average_of_amounts_divides_the_exact_total_once(engine: str) -> None:
    ctx = _context(engine, _money([1, 1, 2, 2, 3], [Decimal("1.01"), Decimal("1.02"), LARGE, Decimal("0.01"), None]))

    grouped = ctx.get_table("t").groupby("k", as_index=False).agg(average=("v", "mean"))

    assert sorted(materialize_rows(grouped)) == [(1, 1.015), (2, float(LARGE + Decimal("0.01")) / 2), (3, None)]


def test_the_obt_average_ticket_adds_exactly_before_it_divides() -> None:
    from benchbox.core.tpcds_obt.dataframe_queries import OBT_TABLE, REGISTRY

    amounts = [LARGE, *[Decimal("0.01")] * 9, -LARGE, *[Decimal("0.03")] * 5]
    ctx = _context("pandas", _money([1] * len(amounts), amounts))
    table = ctx.get_table("t").rename(columns={"k": "channel", "v": "net_paid"})
    ctx.register_table(OBT_TABLE, table.assign(sale_id=range(len(amounts))))
    query = next(query for query in REGISTRY.get_all_queries() if query.query_name == "obt_avg_ticket_by_channel")

    assert materialize_rows(query.pandas_impl(ctx)) == [(1, 0.015, len(amounts))]


@pytest.mark.parametrize("variant", range(2, 11))
def test_every_q17_variant_adds_the_prices_before_it_divides(variant: int) -> None:
    from benchbox.core.tpchavoc.dataframe_queries.q17 import _make_q17_pandas_impl

    amounts = [LARGE, *[Decimal("0.01")] * 9, -LARGE, *[Decimal("0.03")] * 5, Decimal(5)]
    ctx = _context("pandas", _money([1] * len(amounts), amounts))
    prices = ctx.get_table("t").rename(columns={"k": "l_partkey", "v": "l_extendedprice"})
    pd = pytest.importorskip("pandas")
    ctx.register_table("lineitem", prices.assign(l_quantity=[1] * (len(amounts) - 1) + [1000]))
    ctx.register_table(
        "part", pd.DataFrame({"p_partkey": [1], "p_brand": ["Brand#23"], "p_container": ["MED BOX"], "p_size": [1]})
    )

    assert materialize_rows(_make_q17_pandas_impl(variant)(ctx)) == [(pytest.approx(0.24 / 7, rel=1e-12),)]


@pytest.mark.parametrize("engine", ["pandas", "dask"])
@pytest.mark.parametrize("dropna", [True, False], ids=["drop_null_keys", "keep_null_keys"])
def test_grouped_totals_are_exact_for_negative_missing_and_very_large_amounts(engine: str, dropna: bool) -> None:
    beyond_64_bits = Decimal("99999999999999999999999.99")
    keys = [2, None, 1, 2, 3, 1, None, 4, 2, 4]
    amounts = [
        beyond_64_bits,
        Decimal("7.01"),
        Decimal("-1.10"),
        beyond_64_bits,
        None,
        Decimal("0.10"),
        Decimal("-0.02"),
        -beyond_64_bits,
        Decimal("0.03"),
        Decimal("0.01"),
    ]
    table = pa.table(
        {
            "k": pa.array(keys, pa.int64()),
            "part": pa.array(["a"] * len(keys)),
            "v": pa.array(amounts, pa.decimal256(30, 2)),
        }
    )
    expected: dict[Any, Decimal] = {}
    for key, amount in zip(keys, amounts, strict=True):
        if key is not None or not dropna:
            expected[key] = expected.get(key, Decimal(0)) + (amount or Decimal(0))

    grouped = (
        _context(engine, table)
        .get_table("t")
        .groupby(["k", "part"], as_index=False, dropna=dropna)
        .agg(counted=("part", "size"), total=("v", "sum"), again=("v", "sum"))
    )

    rows = materialize_rows(grouped)
    assert {key: total for key, _, _, total, _ in rows} == expected
    assert all(total == again and isinstance(total, Decimal) for *_, total, again in rows)
    assert {key: count for key, _, count, *_ in rows} == {key: keys.count(key) for key in expected}


@pytest.mark.parametrize("engine", ["pandas", "dask"])
@pytest.mark.parametrize("dropna", [True, False], ids=["drop_null_keys", "keep_null_keys"])
def test_grouped_extremes_are_exact_and_missing_only_for_groups_without_amounts(engine: str, dropna: bool) -> None:
    beyond_64_bits = Decimal("99999999999999999999999.99")
    keys = [2, None, 1, 2, 3, 1, None, 4, 2, 4]
    amounts = [
        beyond_64_bits,
        Decimal("7.01"),
        Decimal("-1.10"),
        beyond_64_bits - Decimal("0.01"),
        None,
        Decimal("-1.11"),
        Decimal("-0.02"),
        -beyond_64_bits,
        None,
        Decimal("0.01"),
    ]
    table = pa.table({"k": pa.array(keys, pa.int64()), "v": pa.array(amounts, pa.decimal256(30, 2))})
    present: dict[Any, list[Decimal]] = {}
    for key, amount in zip(keys, amounts, strict=True):
        if key is not None or not dropna:
            present.setdefault(key, []).extend([] if amount is None else [amount])

    grouped = (
        _context(engine, table)
        .get_table("t")
        .groupby("k", as_index=False, dropna=dropna)
        .agg(low=("v", "min"), high=("v", "max"), total=("v", "sum"))
    )

    assert {key: (low, high, total) for key, low, high, total in materialize_rows(grouped)} == {
        key: (min(found, default=None), max(found, default=None), sum(found, Decimal(0)))
        for key, found in present.items()
    }


def _categorical_money() -> Any:
    pd = pytest.importorskip("pandas")
    kind = pd.ArrowDtype(pa.decimal256(30, 2))
    return pd.DataFrame(
        {
            "k": pd.Categorical(["b", "d", "b"], categories=["a", "b", "c", "d"]),
            "v": pd.Series([Decimal("1.01"), Decimal("5.00"), Decimal("1.02")], dtype=kind),
            "n": [3, 1, 2],
        }
    )


@pytest.mark.parametrize("as_index", [True, False])
def test_a_category_without_rows_totals_exactly_zero(as_index: bool) -> None:
    from benchbox.core.dataframe.pandas_ops import aggregate_groups

    grouped = aggregate_groups(
        _categorical_money(), ["k"], {"total": ("v", "sum")}, as_index=as_index, observed=False
    ).reset_index()

    assert dict(zip(grouped["k"], grouped["total"], strict=True)) == {
        "a": Decimal("0.00"),
        "b": Decimal("2.03"),
        "c": Decimal("0.00"),
        "d": Decimal("5.00"),
    }


@pytest.mark.parametrize("function", ["min", "max"])
def test_a_category_without_rows_has_no_smallest_or_largest_amount(function: str) -> None:
    from benchbox.core.dataframe.pandas_ops import aggregate_groups

    grouped = aggregate_groups(_categorical_money(), ["k"], {"v": ("v", function)}, as_index=False, observed=False)

    expected = {"min": Decimal("1.01"), "max": Decimal("1.02")}[function]
    assert grouped["v"].isna().tolist() == [True, False, True, False]
    assert grouped["v"].dropna().tolist() == [expected, Decimal("5.00")]


def test_several_functions_for_one_column_keep_the_pandas_result_shape() -> None:
    from benchbox.core.dataframe.pandas_ops import aggregate_groups

    grouped = aggregate_groups(_categorical_money(), "k", {"v": "sum", "n": ["min", "max"]}, observed=True)

    assert grouped.columns.tolist() == [("v", "sum"), ("n", "min"), ("n", "max")]
    assert grouped.loc["b"].tolist() == [Decimal("2.03"), 2, 3]


def test_a_row_without_a_group_key_gets_no_group_average() -> None:
    from benchbox.core.dataframe.pandas_ops import group_mean

    pd = pytest.importorskip("pandas")
    kind = pd.ArrowDtype(pa.decimal256(30, 2))
    amounts = pd.Series([Decimal("1.01"), Decimal("5.00"), Decimal("1.02")], dtype=kind)

    averages = group_mean(amounts.groupby(pd.Series([1.0, None, 1.0])), transform=True)

    assert averages.isna().tolist() == [False, True, False]
    assert averages.dropna().tolist() == [1.015, 1.015]


def test_q58_keeps_an_item_exactly_ten_percent_above_the_others() -> None:
    from benchbox.core.tpcds.dataframe_queries.queries import _q58_balance_pandas

    pd = pytest.importorskip("pandas")
    revenue = pd.ArrowDtype(pa.decimal256(30, 3))
    amounts = {"ss_item_rev": Decimal("36.355"), "cs_item_rev": Decimal("33.050"), "ws_item_rev": Decimal("33.050")}
    sales = pd.DataFrame({name: pd.array([amount], dtype=revenue) for name, amount in amounts.items()})

    assert len(_q58_balance_pandas(sales)) == 1


@pytest.mark.parametrize("engine", ["pandas", "dask"])
@pytest.mark.parametrize("transform", [False, True], ids=["reduce", "transform"])
def test_a_grouped_column_average_is_not_rounded_to_cents(engine: str, transform: bool) -> None:
    from benchbox.core.dataframe.pandas_ops import group_mean, materialize

    frame = _context(engine, _money([1, 1], [Decimal("1.01"), Decimal("1.02")])).get_table("t").native

    averages = materialize(group_mean(frame.groupby("k")["v"], transform=transform))

    assert list(averages) == [1.015] * (2 if transform else 1)


def test_lazy_averages_and_counts_come_back_in_the_order_asked() -> None:
    from benchbox.core.dataframe.pandas_ops import materialize, mean

    frame = _context("dask", _money([1, 1, 2], [Decimal("1.01"), Decimal("1.02"), None])).get_table("t").native
    amounts, none = frame["v"], frame[frame["k"] > 5]["v"]

    values = materialize(mean(amounts), amounts.count(), mean(none), none.count())

    assert (values[0], values[1], str(values[2]), values[3]) == (1.015, 2, "<NA>", 0)


@pytest.mark.parametrize("engine", ["pandas", "dask"])
def test_a_running_total_of_amounts_stays_decimal(engine: str) -> None:
    from benchbox.core.dataframe.pandas_groups import per_group
    from benchbox.core.dataframe.pandas_ops import running_total

    table = _money([1, 2, 1, 1], [LARGE, Decimal("5.00"), None, Decimal("0.01")])
    ctx = _context(engine, table.append_column("n", pa.array([1, 2, 3, 4])))

    def accumulate(part: Any) -> Any:
        ordered = part.sort_values("n")
        return ordered.assign(total=running_total(ordered["v"], ordered["k"]))

    totals = per_group(ctx.get_table("t"), "k", accumulate)

    assert sorted(materialize_rows(totals[["k", "total"]]), key=repr) == sorted(
        [(1, LARGE), (2, Decimal("5.00")), (1, None), (1, LARGE + Decimal("0.01"))], key=repr
    )


def test_the_gate_tables_give_pandas_the_float_amounts_its_loader_gives() -> None:
    with duckdb.connect() as connection:
        connection.execute("CREATE TABLE t AS SELECT 1 AS k, 99999.99::DECIMAL(7,2) AS v FROM range(100)")
        contexts = build_dataframe_contexts_from_specs(connection, [("t", [("k", "INTEGER"), ("v", "DECIMAL(7,2)")])])

    grouped = contexts["pandas"].get_table("t").groupby("k", as_index=False).agg(total=("v", "sum"))

    ((_, total),) = materialize_rows(grouped)
    assert type(total) is float
    assert total == pytest.approx(9999999.00, rel=1e-10)


class _Query:
    def __init__(self, total: float) -> None:
        self.total = total

    def get_impl_for_family(self, family: str) -> Any:
        return lambda ctx: pa.table({"total": [self.total]})


@pytest.mark.parametrize(
    ("backend", "total", "problem"),
    [
        ("pandas", 1000000000000.01, None),
        ("pandas", 1000000001000.01, "1000000001000.01"),
        ("expression", 1000000000000.01, "returns a float where the reference returns a decimal"),
        ("datafusion", 1000000000000.01, "returns a float where the reference returns a decimal"),
    ],
)
def test_the_gate_accepts_float_amounts_only_from_pandas_and_only_when_they_match(
    backend: str, total: float, problem: str | None
) -> None:
    with duckdb.connect() as connection:
        divergences = find_cross_surface_divergences(
            connection,
            query_ids=["Q1"],
            reference_sql=lambda _: "SELECT 1000000000000.01::DECIMAL(15,2) AS total",
            dataframe_query=lambda _: _Query(total),
            contexts={backend: None},
            validator=ResultValidator(tolerance=1e-10),
            backends=(backend,),
        )

    assert [problem in d.detail for d in divergences] == ([] if problem is None else [True])


@pytest.mark.parametrize(
    ("backend", "reference", "matches"),
    [
        ("pandas", "NULL::DOUBLE", True),
        ("pandas", "'nan'::DOUBLE", True),
        ("pandas", "0::DOUBLE", False),
        ("expression", "NULL::DOUBLE", False),
        ("datafusion", "NULL::DOUBLE", False),
    ],
)
def test_nan_stands_for_null_only_in_pandas_results_and_never_for_a_number(
    backend: str, reference: str, matches: bool
) -> None:
    with duckdb.connect() as connection:
        divergences = find_cross_surface_divergences(
            connection,
            query_ids=["Q1"],
            reference_sql=lambda _: f"SELECT {reference} AS total",
            dataframe_query=lambda _: _Query(float("nan")),
            contexts={backend: None},
            validator=ResultValidator(tolerance=1e-10),
            backends=(backend,),
        )

    assert (divergences == []) is matches


@pytest.mark.parametrize("engine", ["pandas", "dask"])
def test_tpcdi_money_stays_decimal_while_loaded_tables_use_floats(engine: str) -> None:
    from benchbox.core.tpcdi.dataframe.family.steps import _cents_to_decimal
    from benchbox.platforms import get_dataframe_adapter

    pytest.importorskip(engine)
    options = {"execution_engine": "threaded"} if engine == "dask" else {}
    ctx = get_dataframe_adapter(f"{engine}-df", **options).create_etl_context()
    staged = pa.table({"c": [12345, 999999999999999], "fee": pa.array([Decimal("0.10"), LARGE], pa.decimal128(18, 2))})

    rows = ctx.from_arrow(staged)
    table = ctx.to_arrow(rows.select(_cents_to_decimal(ctx, ctx.col("c"), "FactCashBalances", "Cash"), ctx.col("fee")))

    assert [pa.types.is_decimal(kind) for kind in table.schema.types] == [True, True]
    assert sorted(table["Cash"].to_pylist()) == [Decimal("123.45"), Decimal("9999999999999.99")]
    assert sorted(table["fee"].to_pylist()) == [Decimal("0.10"), LARGE]


def test_amounts_stay_decimal_after_another_dask_adapter_closes() -> None:
    pd = pytest.importorskip("pandas")
    dd = pytest.importorskip("dask.dataframe")
    pytest.importorskip("distributed")
    from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter

    table = _money([1, 2, 1, 1], [LARGE, Decimal("5.00"), None, Decimal("0.01")])
    adapter = DaskDataFrameAdapter(n_workers=1, threads_per_worker=1, execution_engine="distributed")
    try:
        other = DaskDataFrameAdapter(execution_engine="threaded")
        other.close()
        other.close()
        frame = dd.from_pandas(table.to_pandas(types_mapper=pd.ArrowDtype), npartitions=3)
        shuffled = adapter.compute(frame.shuffle(on="k"))
    finally:
        adapter.close()

    assert shuffled["v"].dtype == pd.ArrowDtype(pa.decimal256(30, 2))
    assert sorted(shuffled["v"].dropna()) == [Decimal("0.01"), Decimal("5.00"), LARGE]


def test_a_second_distributed_tpcdi_run_keeps_shuffled_decimal_types() -> None:
    pytest.importorskip("distributed")
    from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter

    amounts = _money([1, 2, 1, 1], [LARGE, Decimal("5.00"), None, Decimal("0.01")])
    for _ in range(2):
        adapter = DaskDataFrameAdapter(n_workers=1, threads_per_worker=1, execution_engine="distributed")
        try:
            ctx = adapter.create_etl_context()
            frame = ctx.from_arrow(amounts)
            shuffled = ctx.to_arrow(replace(frame, native=frame.native.shuffle(on="k")))
        finally:
            adapter.close()

        assert shuffled.schema.field("v").type == pa.decimal256(30, 2)
        assert sorted(shuffled["v"].drop_null().to_pylist()) == [Decimal("0.01"), Decimal("5.00"), LARGE]


def test_decimal_support_lasts_from_adapter_start_to_close() -> None:
    pytest.importorskip("distributed")
    from benchbox.platforms.dataframe import dask_decimals
    from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter

    before = dask_decimals._users
    adapter = DaskDataFrameAdapter(execution_engine="threaded")
    try:
        assert dask_decimals._users == before + 1
    finally:
        adapter.close()

    assert dask_decimals._users == before


def test_a_failed_plugin_registration_releases_decimal_support(monkeypatch) -> None:
    pytest.importorskip("distributed")
    from benchbox.platforms.dataframe import dask_decimals
    from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter

    registered: list[str] = []
    closed: list[bool] = []

    class _RefusingClient:
        def register_plugin(self, plugin: Any) -> None:
            registered.append(plugin.name)
            raise OSError("refused")

        def unregister_worker_plugin(self, name: str) -> None:
            registered.remove(name)
            raise ValueError("already gone")

        def close(self) -> None:
            closed.append(True)

    def connect(adapter: Any) -> None:
        adapter._client = _RefusingClient()

    monkeypatch.setattr(DaskDataFrameAdapter, "_setup_distributed", connect)
    monkeypatch.setattr(DaskDataFrameAdapter, "_record_distributed_tuning", lambda adapter: None)
    before = dask_decimals._users

    with pytest.raises(OSError, match="refused"):
        DaskDataFrameAdapter(execution_engine="distributed", scheduler_address="tcp://127.0.0.1:1")

    assert dask_decimals._users == before
    assert registered == []
    assert closed == [True]


_EXTRA_DECIMAL_SUPPORT_TEARDOWN = """\
from decimal import Decimal

import pandas as pd
from dask.dataframe.dispatch import from_pyarrow_table_dispatch
from dask.dataframe.extensions import make_scalar

from benchbox.platforms.dataframe import dask_decimals

original = from_pyarrow_table_dispatch.dispatch(pd.DataFrame)
support = dask_decimals.DecimalSupport()
support.teardown(None)
support.setup(None)
assert from_pyarrow_table_dispatch.dispatch(pd.DataFrame) is dask_decimals._from_arrow_keeping_decimals
assert Decimal in make_scalar._lookup
support.teardown(None)
assert from_pyarrow_table_dispatch.dispatch(pd.DataFrame) is original
assert Decimal not in make_scalar._lookup
"""


def test_an_extra_decimal_support_teardown_does_not_disable_the_next_setup() -> None:
    pytest.importorskip("distributed")
    subprocess.run([sys.executable, "-c", _EXTRA_DECIMAL_SUPPORT_TEARDOWN], check=True, timeout=45)


def test_grouped_queries_get_one_partition_from_wrapped_and_plain_dask_tables() -> None:
    from benchbox.core.dataframe.pandas_ops import aggregate_groups, grouped_agg

    table = pa.table({"k": [1, 1, 2, 2, 3], "v": [1.0, 3.0, 5.0, 7.0, 9.0]})
    wrapped = _context("dask", table).get_table("t")
    aggregates = {"total": ("v", "sum"), "average": ("v", "mean")}

    from_wrapped = grouped_agg(wrapped, ["k"], **aggregates)
    from_plain = aggregate_groups(wrapped.native, ["k"], aggregates).reset_index()

    for result in (from_wrapped, from_plain):
        assert result.npartitions == 1
        rows = result.compute().sort_values("k")
        assert rows["total"].tolist() == [4.0, 12.0, 9.0]
        assert rows["average"].tolist() == [2.0, 6.0, 9.0]


def _decimal_series(values: list[Any], precision: int = 38) -> Any:
    pd = pytest.importorskip("pandas")
    amounts = [None if value is None else Decimal(value) for value in values]
    return pd.Series(amounts, dtype=pd.ArrowDtype(pa.decimal256(precision, 2)), name="v")


def _amounts(series: Any) -> list[Any]:
    pd = pytest.importorskip("pandas")
    series = series.compute() if hasattr(series, "compute") else series
    return [None if value is pd.NA else value for value in series]


def _for_engine(engine: str, series: Any) -> Any:
    if engine == "pandas":
        return series
    return pytest.importorskip("dask.dataframe").from_pandas(series, npartitions=2)


@pytest.mark.parametrize("engine", ["pandas", "dask"])
def test_a_running_maximum_keeps_negative_amounts_around_missing_ones(engine: str) -> None:
    pd = pytest.importorskip("pandas")
    from benchbox.core.dataframe.pandas_ops import running_max

    values = _decimal_series(["-10.00", None, "-5.00", "-7.00"])
    keys = pd.Series([1, 1, 1, 1], name="k")

    result = running_max(_for_engine(engine, values), _for_engine(engine, keys))

    assert _amounts(result) == [Decimal("-10.00"), None, Decimal("-5.00"), Decimal("-5.00")]


@pytest.mark.parametrize("engine", ["pandas", "dask"])
@pytest.mark.parametrize(
    "amounts",
    [
        ["100000000000000000000.01", None, "-5.00", "7.00"],
        ["92233720368547758.00", "92233720368547758.00", None, "1.00"],
    ],
    ids=["each_beyond_int64", "total_beyond_int64"],
)
def test_running_amounts_beyond_int64_stay_exact(engine: str, amounts: list[str | None]) -> None:
    pd = pytest.importorskip("pandas")
    from benchbox.core.dataframe.pandas_ops import running_max, running_total

    values = _decimal_series(amounts)
    keys = pd.Series([1, 1, 1, 2], name="k")
    totals, highest, groups = [], [], {}
    for key, value in zip(keys, _amounts(values)):
        seen = groups.setdefault(key, [])
        if value is not None:
            seen.append(value)
        totals.append(None if value is None else sum(seen))
        highest.append(None if value is None else max(seen))

    lazy, lazy_keys = _for_engine(engine, values), _for_engine(engine, keys)

    assert _amounts(running_total(lazy, lazy_keys)) == totals
    assert _amounts(running_max(lazy, lazy_keys)) == highest


def test_units_beyond_int64_rank_and_convert_back() -> None:
    pd = pytest.importorskip("pandas")
    from benchbox.core.dataframe.pandas_ops import from_units, to_units

    values = _decimal_series(["100000000000000000000.01", None, "-5.00"])

    units = to_units(values)

    assert _amounts(units) == [10000000000000000000001, None, -500]
    assert units.groupby(pd.Series([1, 1, 1])).rank().tolist()[::2] == [2.0, 1.0]
    assert _amounts(from_units(units, values.dtype)) == _amounts(values)


@pytest.mark.parametrize("engine", ["pandas", "dask"])
@pytest.mark.parametrize(("precision", "scale"), [(15, 2), (27, 2), (38, 10), (38, 30)])
def test_amounts_convert_to_the_nearest_float(engine: str, precision: int, scale: int) -> None:
    pd = pytest.importorskip("pandas")
    from benchbox.core.dataframe.pandas_ops import to_float

    limit = 10**precision - 1
    units = [0, 1, -1, 7, limit, -limit, *[value for value in (2**53 - 1, -(2**53) - 1) if abs(value) <= limit]]
    units += [limit // 3**power for power in range(1, 30)]
    amounts = [Decimal((int(unit < 0), tuple(map(int, str(abs(unit)))), -scale)) for unit in units]
    values = pd.Series([*amounts, None], dtype=pd.ArrowDtype(pa.decimal256(precision, scale)), name="v")

    result = to_float(_for_engine(engine, values))

    assert _amounts(result) == [*map(float, amounts), None]


@pytest.mark.parametrize("engine", ["pandas", "dask"])
def test_float_money_rounds_only_real_half_cents_up(engine: str) -> None:
    pd = pytest.importorskip("pandas")
    from benchbox.core.dataframe.pandas_ops import round_half_up

    amounts = [1.005, 1.004999999, -1.004999999, 2.675, 0.285, -0.285, 1000000000.005, 1000000000.004999]
    values = pd.Series(amounts, dtype="float64[pyarrow]", name="v")

    rounded = round_half_up(_for_engine(engine, values), 2)

    assert _amounts(rounded) == [1.01, 1.0, -1.0, 2.68, 0.29, -0.29, 1000000000.01, 1000000000.0]


@pytest.mark.parametrize("engine", ["pandas", "dask"])
@pytest.mark.parametrize(
    ("amounts", "decimals"),
    [
        (["8796097461564.72", "11258999068426.25", "20000000000000.01", "-20000000000000.01"], 2),
        (["668882000709.6649", "1.0049999997"], 2),
        (["9137240714.130049"], 4),
        (["6871947.675", "5358376183.525", "-9565717928.425", "4721058.045"], 2),
    ],
    ids=["whole_cents", "just_under_half", "four_places", "half_cents"],
)
def test_float_money_rounds_as_exact_decimals_do(engine: str, amounts: list[str], decimals: int) -> None:
    pd = pytest.importorskip("pandas")
    from benchbox.core.dataframe.pandas_ops import round_half_up

    values = pd.Series([float(amount) for amount in amounts], dtype="float64[pyarrow]", name="v")

    rounded = round_half_up(_for_engine(engine, values), decimals)

    step = Decimal(1).scaleb(-decimals)
    assert _amounts(rounded) == [float(Decimal(amount).quantize(step, ROUND_HALF_UP)) for amount in amounts]


@pytest.mark.parametrize("engine", ["pandas", "dask"])
@pytest.mark.parametrize("dropna", [True, False], ids=["drop_null_keys", "keep_null_keys"])
def test_a_grouped_query_helper_keeps_or_drops_null_keys_as_asked(engine: str, dropna: bool) -> None:
    from benchbox.core.dataframe.pandas_ops import grouped_agg

    table = pa.table({"k": [1, None, 1, None], "v": [1.0, 2.0, 4.0, 8.0]})
    frame = _context(engine, table).get_table("t")
    with duckdb.connect() as connection:
        connection.register("t", table)
        where = "WHERE k IS NOT NULL" if dropna else ""
        expected = connection.execute(f"SELECT k, AVG(v) FROM t {where} GROUP BY k ORDER BY k").fetchall()

    grouped = grouped_agg(frame, ["k"], dropna=dropna, average=("v", "mean"))

    assert sorted(materialize_rows(grouped), key=lambda row: row[0] is None) == expected


@pytest.mark.parametrize("engine", ["pandas", "dask"])
def test_the_smallest_int64_amount_and_null_keys_keep_running_values_exact(engine: str) -> None:
    pd = pytest.importorskip("pandas")
    from benchbox.core.dataframe.pandas_ops import running_max, running_total

    smallest = _decimal_series(["-92233720368547758.08"])
    assert _amounts(running_total(_for_engine(engine, smallest))) == _amounts(smallest)

    values = _decimal_series(["90071992547409.93", "1.00", "0.01"])
    keys = pd.Series([1, None, 1], dtype="int64[pyarrow]", name="k")
    for running, last in ((running_total, LARGE + Decimal("0.01")), (running_max, LARGE)):
        result = running(_for_engine(engine, values), _for_engine(engine, keys))

        assert _amounts(result) == [LARGE, None, last]


@pytest.mark.parametrize("engine", ["pandas", "dask"])
def test_q78_totals_beyond_int64_stay_exact(engine: str) -> None:
    pd = pytest.importorskip("pandas")
    from benchbox.core.tpcds.dataframe_queries.queries import q78_pandas_impl

    huge = Decimal("92233720368547758.00")
    tables: dict[str, dict[str, Any]] = {"date_dim": {"d_date_sk": [1], "d_year": [2000]}}
    for prefix, sales, returns, order, customer in (
        ("ss", "store_sales", "store_returns", "ss_ticket_number", "ss_customer_sk"),
        ("cs", "catalog_sales", "catalog_returns", "cs_order_number", "cs_bill_customer_sk"),
        ("ws", "web_sales", "web_returns", "ws_order_number", "ws_bill_customer_sk"),
    ):
        amounts = pd.array([huge, huge], dtype=pd.ArrowDtype(pa.decimal256(38, 2)))
        tables[sales] = {
            order: [1, 2],
            f"{prefix}_item_sk": [1, 1],
            customer: [1, 1],
            f"{prefix}_sold_date_sk": [1, 1],
            f"{prefix}_quantity": [1, 1],
            f"{prefix}_wholesale_cost": amounts,
            f"{prefix}_sales_price": amounts,
        }
        letter = returns[0] + "r"
        returned = "ticket_number" if prefix == "ss" else "order_number"
        tables[returns] = {f"{letter}_{returned}": [9], f"{letter}_item_sk": [9], f"{letter}_returned_date_sk": [1]}
    ctx = _context(engine, pa.table({"k": [1]}))
    for name, columns in tables.items():
        frame = pd.DataFrame(columns)
        if engine == "dask":
            frame = pytest.importorskip("dask.dataframe").from_pandas(frame, npartitions=2)
        ctx.register_table(name, frame)

    result = q78_pandas_impl(ctx)
    result = result.compute() if hasattr(result, "compute") else result

    assert result["store_wholesale_cost"].tolist() == [huge + huge]
    assert result["other_chan_sales_price"].tolist() == [4 * huge]


class _NativeFrames:
    def __init__(self, **frames: Any) -> None:
        self.get_table = frames.__getitem__


def test_grouped_queries_average_amounts_exactly_on_plain_frames() -> None:
    pd = pytest.importorskip("pandas")
    from benchbox.core.nyctaxi.dataframe_queries.queries import _pandas_group
    from benchbox.core.read_primitives.dataframe_queries import aggregation_materialize_subquery_pandas_impl
    from benchbox.core.tpch.dataframe_queries import q17_pandas_impl

    def amounts(*values: str) -> Any:
        return _decimal_series(list(values), precision=17)

    trips = pd.DataFrame({"zone": [None, None, None], "fare": amounts("1.00", "1.00", "1.01")})
    grouped = _pandas_group(trips, ["zone"], average=("fare", "mean"))

    orders = _NativeFrames(
        customer=pd.DataFrame({"c_custkey": [1], "c_mktsegment": ["a"]}),
        orders=pd.DataFrame({"o_custkey": [1, 1, 1], "o_orderkey": [1, 2, 3]}),
        lineitem=pd.DataFrame(
            {"l_orderkey": [1, 2, 3], "l_extendedprice": [1.0, 1.0, 1.0], "l_discount": [0.0, 0.0, 0.0]}
        ).assign(l_extendedprice=amounts("1.00", "1.00", "1.01"), l_discount=amounts("0.00", "0.00", "0.00")),
    )
    segments = aggregation_materialize_subquery_pandas_impl(orders)

    lines = _NativeFrames(
        part=pd.DataFrame({"p_partkey": [1], "p_brand": ["Brand#23"], "p_container": ["MED BOX"]}),
        lineitem=pd.DataFrame(
            {"l_partkey": [1] * 6, "l_quantity": amounts("0.00", "0.00", "0.00", "0.00", "0.01", "0.11")}
        ).assign(l_extendedprice=[7.0] * 6),
    )

    assert grouped["average"].tolist() == [pytest.approx(3.01 / 3)]
    assert segments["avg_segment_order"].tolist() == [pytest.approx(3.01 / 3)]
    assert materialize_rows(q17_pandas_impl(lines)) == [(4.0,)]


_Q17_SQL = """
    SELECT SUM(l_extendedprice) / 7.0 FROM lineitem, part
    WHERE p_partkey = l_partkey AND p_brand = 'Brand#23' AND p_container = 'MED BOX'
      AND l_quantity < (SELECT 0.2 * AVG(l_quantity) FROM lineitem WHERE l_partkey = p_partkey)
"""


@pytest.mark.parametrize("engine", ["pandas", "dask"])
@pytest.mark.parametrize("variant", range(1, 11))
def test_q17_and_its_variants_match_duckdb(engine: str, variant: int) -> None:
    pd = pytest.importorskip("pandas")
    from benchbox.core.tpch.dataframe_queries import q17_pandas_impl
    from benchbox.core.tpchavoc.dataframe_queries.q17 import _make_q17_pandas_impl

    lineitem = pd.DataFrame(
        {
            "l_partkey": [1, 1, 1, 1, 2, 2, 3, 3],
            "l_quantity": [1.0, 2.0, 30.0, 47.0, 1.0, 40.0, 1.0, 50.0],
            "l_extendedprice": [10.5, 20.25, 30.0, 40.0, 50.75, 60.0, 70.0, 80.0],
        }
    )
    part = pd.DataFrame(
        {
            "p_partkey": [1, 2, 3],
            "p_brand": ["Brand#23", "Brand#23", "Brand#11"],
            "p_container": ["MED BOX"] * 3,
            "p_size": [1, 1, 1],
        }
    )
    ctx = _context(engine, pa.table({"k": [1]}))
    with duckdb.connect() as connection:
        for name, frame in (("lineitem", lineitem), ("part", part)):
            connection.register(name, frame)
            native = frame
            if engine == "dask":
                native = pytest.importorskip("dask.dataframe").from_pandas(frame, npartitions=2)
            ctx.register_table(name, native)
        expected = connection.execute(_Q17_SQL).fetchone()[0]
    impl = q17_pandas_impl if variant == 1 else _make_q17_pandas_impl(variant)

    result = impl(ctx)
    result = result.compute() if hasattr(result, "compute") else result

    assert materialize_rows(result) == [(pytest.approx(expected, rel=1e-12),)]


@pytest.mark.parametrize("engine", ["pandas", "dask"])
def test_whole_cent_totals_equal_decimal_totals(engine: str) -> None:
    from benchbox.core.dataframe.pandas_ops import from_units, to_units

    amounts = [Decimal("0.10"), Decimal("0.20"), Decimal("-99999.99"), Decimal("99999.99"), None, Decimal("0.01")]
    frame = _context(engine, _money([1, 1, 2, 2, 3, 3], amounts, precision=17)).get_table("t")
    dtype = frame["v"].dtype
    expected = sorted(materialize_rows(frame.groupby("k", as_index=False).agg(total=("v", "sum"))))

    frame["v"] = to_units(frame["v"])
    totals = frame.groupby("k", as_index=False).agg(total=("v", "sum"))
    totals["total"] = from_units(totals["total"], dtype)

    assert sorted(materialize_rows(totals)) == expected
    assert expected == [(1, Decimal("0.30")), (2, Decimal("0.00")), (3, Decimal("0.01"))]
