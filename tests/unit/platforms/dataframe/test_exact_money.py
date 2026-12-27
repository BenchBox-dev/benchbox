from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.core.equivalence.cross_surface import find_cross_surface_divergences
from benchbox.core.equivalence.dataframe_surface import materialize_rows
from benchbox.core.tpch.dataframe_queries import exact_share
from benchbox.core.tpchavoc.validation import ResultValidator

pytestmark = [pytest.mark.unit, pytest.mark.medium]

LARGE = Decimal("90071992547409.93")
AMOUNTS = [LARGE, *[Decimal("0.01")] * 9, -LARGE, *[Decimal("0.03")] * 5]
TRUE_AVERAGE = 0.015
MONEY = pa.decimal128(38, 6)
LARGE_IDS = [9_000_000_000_000_000_000, 9_000_000_000_000_000_002]


def _context(engine: str, tables: dict[str, pa.Table]) -> Any:
    if engine == "polars":
        pl = pytest.importorskip("polars")
        from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

        ctx = PolarsDataFrameAdapter().create_context()
        for name, table in tables.items():
            ctx.register_table(name, pl.from_arrow(table).lazy())
        return ctx
    pytest.importorskip("datafusion")
    from benchbox.platforms.dataframe.datafusion_df import DataFusionDataFrameAdapter

    adapter = DataFusionDataFrameAdapter()
    ctx = adapter.create_context()
    for name, table in tables.items():
        ctx.register_table(name, adapter.session_ctx.from_arrow(table))
    return ctx


@pytest.fixture(params=["polars", "datafusion"])
def sales(request: pytest.FixtureRequest) -> Any:
    count = len(AMOUNTS)
    table = pa.table(
        {
            "store": [1] * count + [2],
            "keep": [True] * count + [False],
            "amount": pa.array([*AMOUNTS, None], MONEY),
        }
    )
    ids = pa.table({"id": pa.array(LARGE_IDS, pa.int64())})
    return _context(request.param, {"sales": table, "ids": ids})


@pytest.mark.parametrize(
    "average",
    [
        lambda ctx, frame: frame.group_by("store").agg(ctx.col("amount").mean().alias("a")),
        lambda ctx, frame: frame.group_by("store").agg(ctx.mean("amount").alias("a")),
        lambda ctx, frame: frame.with_columns(ctx.col("amount").mean().over("store").alias("a")).select("store", "a"),
        lambda ctx, frame: frame.with_columns(ctx.window_avg("amount", partition_by=["store"]).alias("a")).select(
            "store", "a"
        ),
    ],
    ids=["grouped", "context", "window", "context window"],
)
def test_an_average_adds_exactly_before_it_divides(sales: Any, average: Any) -> None:
    averages = dict(materialize_rows(average(sales, sales.get_table("sales"))))

    assert averages == {1: pytest.approx(TRUE_AVERAGE, rel=1e-12), 2: None}


def test_an_average_of_large_integers_does_not_overflow(sales: Any) -> None:
    frame = sales.get_table("ids").select(sales.col("id").mean().alias("a"))

    assert materialize_rows(frame) == [(pytest.approx(9e18, rel=1e-12),)]


def test_a_ratio_divides_exact_totals_once(sales: Any) -> None:
    col = sales.col
    frame = sales.get_table("sales").filter(col("keep")).select((col("amount").sum() / sales.lit(7)).alias("ratio"))

    assert materialize_rows(frame) == [(pytest.approx(0.24 / 7, rel=1e-12),)]


@pytest.mark.parametrize("engine", ["polars", "datafusion"])
def test_rounding_money_moves_halves_away_from_zero(engine: str) -> None:
    halves = pa.table({"amount": pa.array([Decimal("0.125"), Decimal("-0.125")], MONEY)})
    ctx = _context(engine, {"halves": halves})

    rows = materialize_rows(ctx.get_table("halves").select(ctx.col("amount").round(2).alias("a")))

    assert rows == [(Decimal("0.13"),), (Decimal("-0.13"),)]


def test_a_union_with_a_zero_placeholder_stays_decimal(sales: Any) -> None:
    table = sales.get_table("sales").filter(sales.col("keep"))
    zeros = table.select(sales.lit(Decimal("0.00")).alias("amount"))

    combined = sales.concat([zeros, table.select("amount")]).select(sales.col("amount").sum().alias("total"))

    assert materialize_rows(combined) == [(Decimal("0.24"),)]


def test_a_missing_amount_filled_with_zero_stays_decimal(sales: Any) -> None:
    filled = sales.get_table("sales").select(sales.col("amount").fill_null(0).sum().alias("total"))

    assert materialize_rows(filled) == [(Decimal("0.24"),)]


@pytest.mark.parametrize(
    ("precision", "scale", "loaded_scale"),
    [(15, 2, 6), (7, 2, 6), (18, 4, 12), (18, 14, 22), (38, 6, 6), (12, 0, 0)],
)
def test_polars_keeps_room_for_a_product_of_three_amounts(precision: int, scale: int, loaded_scale: int) -> None:
    pl = pytest.importorskip("polars")
    from benchbox.platforms.dataframe.polars_df import exact_product_type

    assert exact_product_type(precision, scale) == pl.Decimal(38, loaded_scale)


@pytest.fixture
def amounts_file(tmp_path: Path) -> Path:
    path = tmp_path / "sales.tbl"
    path.write_text("1|90071992547409.93\n2|\n3|0.01\n", encoding="utf-8")
    return path


def _read_amounts(path: Path) -> list[tuple[Any, ...]]:
    pytest.importorskip("polars")
    from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

    frame = PolarsDataFrameAdapter().read_csv(
        path,
        delimiter="|",
        has_header=False,
        column_names=["id", "amount"],
        decimal_columns={"amount": pa.decimal128(16, 2)},
    )
    return materialize_rows(frame)


def test_polars_reads_an_amount_from_text_without_a_float(amounts_file: Path) -> None:
    assert _read_amounts(amounts_file) == [(1, LARGE), (2, None), (3, Decimal("0.01"))]


@pytest.mark.parametrize("value", ["not a number", "9" * 36])
def test_polars_refuses_an_amount_that_does_not_fit(amounts_file: Path, value: str) -> None:
    amounts_file.write_text(f"1|{value}\n", encoding="utf-8")

    with pytest.raises(Exception, match="column 'amount'"):
        _read_amounts(amounts_file)


def test_polars_multiplies_ordinary_parquet_amounts_exactly(tmp_path: Path) -> None:
    pytest.importorskip("polars")
    from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

    price = pa.array([Decimal("901.05"), Decimal("33.33")], pa.decimal128(15, 2))
    rate = pa.array([Decimal("0.07"), Decimal("0.03")], pa.decimal128(15, 2))
    pq.write_table(pa.table({"price": price, "discount": rate, "tax": rate}), tmp_path / "lines.parquet")
    adapter = PolarsDataFrameAdapter()
    ctx = adapter.create_context()

    adapter.load_table(ctx, "lines", [tmp_path / "lines.parquet"])
    col, lit = ctx.col, ctx.lit
    charge = col("price") * (lit(1) - col("discount")) * (lit(1) + col("tax"))
    rows = materialize_rows(ctx.get_table("lines").select(charge.sum().alias("charge")))

    assert rows == [(Decimal("901.05") * Decimal("0.9951") + Decimal("33.33") * Decimal("0.9991"),)]


def test_polars_still_skips_row_groups_on_a_sorted_date(tmp_path: Path) -> None:
    pl = pytest.importorskip("polars")
    from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

    days = [date(2000, 1, 1) + timedelta(days=day) for day in range(400)]
    amounts = pa.array([Decimal("1.00")] * 400, pa.decimal128(15, 2))
    path = tmp_path / "days.parquet"
    pq.write_table(pa.table({"day": days, "amount": amounts}), path, row_group_size=100)

    plan = PolarsDataFrameAdapter().read_parquet(path).filter(pl.col("day") > date(2001, 1, 15)).explain()

    assert 'SELECTION: col("day")' in plan


def test_exact_share_multiplies_the_written_fraction() -> None:
    assert exact_share(Decimal("8102913.40"), 0.0001) == Decimal("810.291340")


class _Query:
    def __init__(self, amount: Any) -> None:
        self._amount = amount

    def get_impl_for_family(self, family: str) -> Any:
        return lambda ctx: pa.table({"total": [self._amount]})


@pytest.mark.parametrize(
    ("amount", "problem"),
    [
        (Decimal("1000000000000.01"), None),
        (Decimal("1000000000000.02"), "Value mismatch"),
        (1000000000000.01, "returns a float where the reference returns a decimal"),
    ],
    ids=["equal", "one cent apart", "float"],
)
def test_the_gate_accepts_only_the_exact_decimal(amount: Any, problem: str | None) -> None:
    with duckdb.connect() as connection:
        divergences = find_cross_surface_divergences(
            connection,
            query_ids=["Q1"],
            reference_sql=lambda _: "SELECT 1000000000000.01::DECIMAL(15,2) AS total",
            dataframe_query=lambda _: _Query(amount),
            contexts={"expression": None},
            validator=ResultValidator(tolerance=1e-10),
            backends=("expression",),
        )

    assert [problem in divergence.detail for divergence in divergences] == ([] if problem is None else [True])
