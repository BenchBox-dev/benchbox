from __future__ import annotations

from decimal import Decimal
from typing import Any

import duckdb
import pyarrow as pa
import pytest

from benchbox.core.equivalence.cross_surface import find_cross_surface_divergences
from benchbox.core.equivalence.dataframe_surface import build_dataframe_contexts_from_specs, materialize_rows
from benchbox.core.tpchavoc.validation import ResultValidator

pytestmark = [pytest.mark.unit, pytest.mark.medium]

LARGE = Decimal("90071992547409.93")


def _context(engine: str, table: pa.Table) -> Any:
    pd = pytest.importorskip("pandas")
    if engine == "dask":
        pytest.importorskip("dask")
        import dask.dataframe as dd

        from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter

        ctx = DaskDataFrameAdapter(execution_engine="threaded").create_context()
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


def test_the_gate_tables_give_pandas_exact_sums_past_the_source_precision() -> None:
    with duckdb.connect() as connection:
        connection.execute("CREATE TABLE t AS SELECT 1 AS k, 99999.99::DECIMAL(7,2) AS v FROM range(100)")
        contexts = build_dataframe_contexts_from_specs(connection, [("t", [("k", "INTEGER"), ("v", "DECIMAL(7,2)")])])

    grouped = contexts["pandas"].get_table("t").groupby("k", as_index=False).agg(total=("v", "sum"))

    ((_, total),) = materialize_rows(grouped)
    assert (type(total), total) == (Decimal, Decimal("9999999.00"))


class _Query:
    def get_impl_for_family(self, family: str) -> Any:
        return lambda ctx: pa.table({"total": [1000000000000.01]})


def test_the_gate_rejects_a_float_amount_from_pandas() -> None:
    with duckdb.connect() as connection:
        divergences = find_cross_surface_divergences(
            connection,
            query_ids=["Q1"],
            reference_sql=lambda _: "SELECT 1000000000000.01::DECIMAL(15,2) AS total",
            dataframe_query=lambda _: _Query(),
            contexts={"pandas": None},
            validator=ResultValidator(tolerance=1e-10),
            backends=("pandas",),
        )

    assert ["returns a float where the reference returns a decimal" in d.detail for d in divergences] == [True]


def test_a_distributed_shuffle_leaves_amounts_decimal() -> None:
    pd = pytest.importorskip("pandas")
    dd = pytest.importorskip("dask.dataframe")
    pytest.importorskip("distributed")
    from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter

    table = _money([1, 2, 1, 1], [LARGE, Decimal("5.00"), None, Decimal("0.01")])
    adapter = DaskDataFrameAdapter(n_workers=1, threads_per_worker=1, execution_engine="distributed")
    try:
        frame = dd.from_pandas(table.to_pandas(types_mapper=pd.ArrowDtype), npartitions=3)
        shuffled = frame.shuffle(on="k").compute()
    finally:
        adapter.close()

    assert shuffled["v"].dtype == pd.ArrowDtype(pa.decimal256(30, 2))
    assert sorted(shuffled["v"].dropna()) == [Decimal("0.01"), Decimal("5.00"), LARGE]
