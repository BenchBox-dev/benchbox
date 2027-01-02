from __future__ import annotations

import importlib
import inspect
import json
import subprocess
import sys
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.core.dataframe.pandas_ops import decimals_to_float, materialize
from benchbox.core.equivalence.cross_surface import find_cross_surface_divergences
from benchbox.core.equivalence.dataframe_surface import materialize_rows
from benchbox.core.execution_variant import ENGINE_MONEY_MODES, EXACT_MONEY, FLOAT_MONEY, engine_money_mode
from benchbox.core.loaded_data import dataframe_money_type
from benchbox.core.tpch.dataframe_queries import exact_share
from benchbox.core.tpchavoc.validation import ResultValidator
from tests.utilities.optional_engines import pyspark_usable

pytestmark = [pytest.mark.unit, pytest.mark.medium]

LARGE = Decimal("90071992547409.93")
AMOUNTS = [LARGE, *[Decimal("0.01")] * 9, -LARGE, *[Decimal("0.03")] * 5]
TRUE_AVERAGE = 0.015
MONEY = pa.decimal128(38, 6)
LARGE_IDS = [9_000_000_000_000_000_000, 9_000_000_000_000_000_002]


_ADAPTERS = {
    "polars": ("polars_df", "PolarsDataFrameAdapter"),
    "datafusion": ("datafusion_df", "DataFusionDataFrameAdapter"),
    "pandas": ("pandas_df", "PandasDataFrameAdapter"),
    "dask": ("dask_df", "DaskDataFrameAdapter"),
    "pyspark": ("pyspark_df", "PySparkDataFrameAdapter"),
}
_OPTIONS = {
    "dask": {"execution_engine": "threaded"},
    "pyspark": {"master": "local[1]", "driver_memory": "1g", "shuffle_partitions": 1},
}
_TEXT_READERS = [
    "polars",
    "datafusion",
    "pandas",
    "dask",
    pytest.param("pyspark", marks=pytest.mark.skipif(not pyspark_usable(), reason="needs PySpark and Java")),
]


_DASK_SHARED_SCHEDULER_ROUND_TRIP = """\
import sys
from decimal import Decimal

import dask.dataframe as dd
import pandas as pd
import pyarrow as pa
from distributed import Client, LocalCluster

def shuffled(frame):
    return dd.from_pandas(frame, npartitions=2).shuffle("key", shuffle_method="p2p").compute().sort_index()

plain = pd.DataFrame({
    "key": [2, 1, 2],
    "quantity": pd.array([1, None, 3], dtype="int64[pyarrow]"),
    "label": pd.array(["001", "", None], dtype="string[pyarrow]"),
})
with LocalCluster(
    n_workers=2, threads_per_worker=1, processes=True, host="127.0.0.1", dashboard_address=None
) as cluster:
    with Client(cluster) as user_client:
        before = shuffled(plain)
        amounts = pd.array(
            [Decimal("90071992547409.93"), Decimal("0.01"), Decimal("-90071992547409.93")],
            dtype=pd.ArrowDtype(pa.decimal128(18, 2)),
        )
        money = pd.DataFrame({"key": [2, 1, 2], "amount": amounts})
        original_money = shuffled(money)
        from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter

        adapter = DaskDataFrameAdapter(
            working_dir=sys.argv[1], execution_engine="distributed", scheduler_address=cluster.scheduler_address
        )
        try:
            received = shuffled(money)
            pd.testing.assert_frame_equal(received, money)
            print(received["amount"].sum())
        finally:
            adapter.close()

        with user_client.as_current():
            pd.testing.assert_frame_equal(shuffled(plain), before)
            pd.testing.assert_frame_equal(shuffled(money), original_money)
"""


def test_dask_money_shuffle_preserves_unrelated_work_on_a_supplied_scheduler(tmp_path):
    pytest.importorskip("distributed")
    result = subprocess.run(
        [sys.executable, "-c", _DASK_SHARED_SCHEDULER_ROUND_TRIP, str(tmp_path)],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
        timeout=45,
    )
    assert Decimal(result.stdout.strip()) == Decimal("0.01")


_DASK_FRAME_OUTLIVES_ADAPTER = """\
import gc
import sys

from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter

frame = DaskDataFrameAdapter(working_dir=sys.argv[2], execution_engine="threaded").read_parquet(sys.argv[1])
gc.collect()
print(frame["amount"].sum().compute())
"""


def test_a_dask_money_frame_still_computes_after_its_adapter_is_collected(tmp_path):
    pytest.importorskip("distributed")
    path = tmp_path / "money.parquet"
    amounts = pa.array([Decimal("12.25"), Decimal("0.50")], pa.decimal128(18, 2))
    pq.write_table(pa.table({"amount": amounts}), path)
    result = subprocess.run(
        [sys.executable, "-c", _DASK_FRAME_OUTLIVES_ADAPTER, str(path), str(tmp_path / "work")],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
        timeout=45,
    )
    assert float(result.stdout.strip()) == 12.75


_FLOAT_ENGINES = [engine for engine in _ADAPTERS if engine_money_mode(engine) == FLOAT_MONEY]

_OPEN_ADAPTERS: list[Any] = []


@pytest.fixture(autouse=True, scope="module")
def _close_adapters():
    yield
    while _OPEN_ADAPTERS:
        _OPEN_ADAPTERS.pop().close()


def _adapter(engine: str) -> Any:
    pytest.importorskip(engine)
    module, name = _ADAPTERS[engine]
    adapter_class = getattr(importlib.import_module(f"benchbox.platforms.dataframe.{module}"), name)
    adapter = adapter_class(**_OPTIONS.get(engine, {}))
    if hasattr(adapter, "close"):
        _OPEN_ADAPTERS.append(adapter)
    return adapter


def _context(engine: str, tables: dict[str, pa.Table]) -> Any:
    adapter = _adapter(engine)
    ctx = adapter.create_context()
    for name, table in tables.items():
        if engine == "polars":
            frame = pytest.importorskip("polars").from_arrow(table).lazy()
        elif engine == "pandas":
            frame = decimals_to_float(table.to_pandas(types_mapper=pytest.importorskip("pandas").ArrowDtype))
        elif engine == "pyspark":
            frame = adapter.spark.createDataFrame(table)
        else:
            frame = adapter.session_ctx.from_arrow(table)
        ctx.register_table(name, frame)
    return ctx


@pytest.mark.parametrize("engine", ["pandas", "dask"])
def test_grouped_deviations_and_averages_of_decimals_start_from_exact_sums(engine: str) -> None:
    pd = pytest.importorskip("pandas")
    base = Decimal("90071992547409.92")
    amounts = [base, base + Decimal("0.01"), base + Decimal("0.02"), Decimal("5.00"), None]
    table = pa.table({"k": [1, 1, 1, 2, 3], "v": pa.array(amounts, pa.decimal128(17, 2))})
    frame = table.to_pandas(types_mapper=pd.ArrowDtype)
    if engine == "dask":
        frame = pytest.importorskip("dask.dataframe").from_pandas(frame, npartitions=2)
    ctx = _adapter(engine).create_context()
    ctx.register_table("t", frame)
    grouped = ctx.get_table("t").groupby(["k"], as_index=False)

    rows = materialize_rows(grouped.agg(spread=("v", "std"), average=("v", "mean"), total=("v", "max")))

    spreads = {row[0]: row[1] for row in rows}
    assert spreads[1] == pytest.approx(0.01, rel=1e-15)
    assert spreads[2] is None and spreads[3] is None
    averages = {row[0]: row[2] for row in rows}
    assert averages[1] == pytest.approx(float(base + Decimal("0.01")), rel=1e-15)
    assert averages[2] == 5.0 and averages[3] is None
    assert {row[0]: row[3] for row in rows} == {1: base + Decimal("0.02"), 2: Decimal("5.00"), 3: None}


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


@pytest.mark.parametrize("variant", range(2, 11))
@pytest.mark.parametrize("engine", ["polars", "datafusion"])
def test_every_q17_variant_adds_the_prices_before_it_divides(engine: str, variant: int) -> None:
    from benchbox.core.tpchavoc.dataframe_queries.q17 import _make_q17_expression_impl

    count = len(AMOUNTS)
    lineitem = pa.table(
        {
            "l_partkey": [1] * (count + 1),
            "l_quantity": pa.array([Decimal(1)] * count + [Decimal(1000)], pa.decimal128(15, 2)),
            "l_extendedprice": pa.array([*AMOUNTS, Decimal(5)], pa.decimal128(18, 2)),
        }
    )
    part = pa.table({"p_partkey": [1], "p_brand": ["Brand#23"], "p_container": ["MED BOX"], "p_size": [1]})
    ctx = _context(engine, {"lineitem": lineitem, "part": part})

    assert materialize_rows(_make_q17_expression_impl(variant)(ctx)) == [(pytest.approx(0.24 / 7, rel=1e-12),)]


def test_a_percentile_of_amounts_stays_decimal() -> None:
    amounts = [Decimal("0.01"), Decimal("0.03"), Decimal("2.30"), Decimal("10.05")]
    ctx = _context("polars", {"t": pa.table({"k": [1] * len(amounts), "v": pa.array(amounts, pa.decimal128(15, 2))})})
    percentile = ctx.col("v").quantile(0.95, interpolation="linear").alias("p95")
    [(_, p95)] = materialize_rows(ctx.get_table("t").group_by("k").agg(percentile))

    assert isinstance(p95, Decimal)
    assert p95 == Decimal("8.8875")


def test_a_ratio_divides_exact_totals_once(sales: Any) -> None:
    col = sales.col
    frame = sales.get_table("sales").filter(col("keep")).select((col("amount").sum() / sales.lit(7)).alias("ratio"))

    assert materialize_rows(frame) == [(pytest.approx(0.24 / 7, rel=1e-12),)]


@pytest.mark.parametrize("engine", ["polars", "pandas"])
def test_monthly_growth_divides_exact_revenue_and_skips_an_empty_month(engine: str) -> None:
    from benchbox.core.read_primitives import dataframe_queries

    amounts = [Decimal("100.00"), Decimal("0.00"), Decimal("333333333.37"), Decimal("1000000007.11")]
    orders = pa.table(
        {
            "o_orderkey": [1, 2, 3, 4],
            "o_orderdate": [date(1995, month, 3) for month in range(1, 5)],
            "o_totalprice": pa.array(amounts, pa.decimal128(15, 2)),
        }
    )
    family = "pandas" if engine == "pandas" else "expression"
    query = getattr(dataframe_queries, f"timeseries_trend_analysis_{family}_impl")

    read = _pandas_family_rows if engine == "pandas" else materialize_rows
    rows = read(query(_context(engine, {"orders": orders})))

    assert [row[-1] for row in rows] == [None, -100.0, None, pytest.approx(200.0000021, rel=1e-15)]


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


class _Sales:
    name = "sales"

    def get_schema(self) -> dict[str, Any]:
        columns = [{"name": "id", "type": "BIGINT"}, {"name": "amount", "type": "DECIMAL(16,2)"}]
        return {"sales": {"name": "sales", "columns": columns}}


def _pandas_family_rows(result: Any) -> list[tuple[Any, ...]]:
    return [tuple(None if value != value else value for value in row) for row in materialize_rows(result)]


def _read_amounts(engine: str, path: Path) -> list[tuple[Any, ...]]:
    adapter = _adapter(engine)
    ctx = adapter.create_context()
    row_count = adapter.load_table(
        ctx, "sales", [path], column_names=["id", "amount"], delimiter="|", benchmark=_Sales()
    )
    table = ctx.get_table("sales")
    if engine in ("pandas", "dask"):
        rows = [(int(key), amount) for key, amount in _pandas_family_rows(table[["id", "amount"]])]
    elif engine == "pyspark":
        arrow = adapter.native_to_arrow(table.native.selectExpr("int(id)", "amount"))
        rows = list(zip(*(column.to_pylist() for column in arrow.columns)))
    else:
        rows = materialize_rows(table.select("id", "amount"))
    assert row_count == len(rows)
    return rows


def _assert_loads_the_declared_money(engine: str, directory: Path) -> None:
    amounts = {"id": pa.array([1], pa.int64()), "amount": pa.array([Decimal("1.25")], pa.decimal128(16, 2))}
    pq.write_table(pa.table(amounts), directory / "sales.parquet")
    (directory / "sales.tbl").write_text("1|1.25\n", encoding="utf-8")
    expected = "float" if engine_money_mode(engine) == FLOAT_MONEY else "decimal"
    for path in (directory / "sales.parquet", directory / "sales.tbl"):
        adapter = _adapter(engine)
        ctx = adapter.create_context()
        adapter.load_table(ctx, "sales", [path], column_names=["id", "amount"], delimiter="|", benchmark=_Sales())
        assert dataframe_money_type(_Sales(), "sales", ctx) == expected, (engine, path.name)


@pytest.mark.usefixtures("spark_runtime_environment")
@pytest.mark.parametrize("engine", _TEXT_READERS)
def test_each_engine_loads_money_as_its_declared_mode(engine: str, tmp_path: Path) -> None:
    _assert_loads_the_declared_money(engine, tmp_path)


@pytest.mark.parametrize("declared", [EXACT_MONEY, FLOAT_MONEY])
def test_the_load_and_its_check_follow_the_declared_mode_alone(
    declared: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setitem(ENGINE_MONEY_MODES, "dask", declared)
    _assert_loads_the_declared_money("dask", tmp_path)


def test_a_float_engine_declared_exact_fails_the_check(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setitem(ENGINE_MONEY_MODES, "pandas", EXACT_MONEY)
    with pytest.raises(AssertionError, match="sales.tbl"):
        _assert_loads_the_declared_money("pandas", tmp_path)


@pytest.mark.parametrize("engine", _FLOAT_ENGINES)
@pytest.mark.parametrize("source", ["text", "parquet"])
def test_the_pandas_family_loads_each_amount_as_the_nearest_float(
    engine: str, source: str, amounts_file: Path, tmp_path: Path
) -> None:
    path = amounts_file
    if source == "parquet":
        path = tmp_path / "sales.parquet"
        pq.write_table(
            pa.table({"id": [1, 2, 3], "amount": pa.array([LARGE, None, Decimal("0.01")], pa.decimal128(16, 2))}), path
        )
    adapter = _adapter(engine)
    ctx = adapter.create_context()

    adapter.load_table(ctx, "sales", [path], column_names=["id", "amount"], delimiter="|", benchmark=_Sales())
    rows = sorted(_pandas_family_rows(ctx.get_table("sales")[["id", "amount"]]))

    assert rows == [(1, float(LARGE)), (2, None), (3, 0.01)]
    assert [type(amount) for _, amount in rows] == [float, type(None), float]


@pytest.mark.parametrize("engine", ["pandas", "dask"])
def test_float_money_rounds_half_a_cent_away_from_zero(engine: str) -> None:
    pd = pytest.importorskip("pandas")
    from benchbox.core.dataframe.pandas_ops import round_half_up

    exact = ["4721058.045", "1.005", "2.675", "-1.005", "1.004999", "0.0049", "99999999.994999", "3.00"]
    values = pd.Series([*map(float, exact), None], dtype="float64[pyarrow]", name="v")
    if engine == "dask":
        values = pytest.importorskip("dask.dataframe").from_pandas(values, npartitions=2)

    rounded = materialize(round_half_up(values, 2))

    expected = [float(Decimal(value).quantize(Decimal("0.01"), ROUND_HALF_UP)) for value in exact]
    assert rounded.iloc[:-1].tolist() == expected
    assert rounded.iloc[-1] is pd.NA


@pytest.mark.parametrize(("precision", "scale"), [(7, 2), (15, 2), (18, 2), (38, 6)])
def test_every_loaded_decimal_becomes_its_nearest_float(precision: int, scale: int) -> None:
    pd = pytest.importorskip("pandas")
    largest = 10**precision - 1
    units = [0, 1, 7, 29, 57, 58, 113, -29, largest, -largest, *range(largest // 3, largest // 3 + 200)]
    amounts = [Decimal(f"{unit}e-{scale}") for unit in units]
    table = pa.table({"amount": pa.array([*amounts, None], pa.decimal128(precision, scale)), "id": range(211)})

    loaded = decimals_to_float(table.to_pandas(types_mapper=pd.ArrowDtype))

    assert [str(kind) for kind in loaded.dtypes] == ["float64", "int64[pyarrow]"]
    assert loaded["amount"].iloc[:-1].tolist() == [float(amount) for amount in amounts]
    assert pd.isna(loaded["amount"].iloc[-1])


@pytest.mark.parametrize(("engine", "ending"), [("polars", ""), ("datafusion", ""), ("datafusion", "|")])
def test_an_amount_is_read_from_text_without_a_float(engine: str, ending: str, amounts_file: Path) -> None:
    if ending:
        lines = amounts_file.read_text(encoding="utf-8").splitlines()
        amounts_file.write_text("".join(f"{line}{ending}\n" for line in lines), encoding="utf-8")

    assert _read_amounts(engine, amounts_file) == [(1, LARGE), (2, None), (3, Decimal("0.01"))]


@pytest.mark.usefixtures("spark_runtime_environment")
@pytest.mark.parametrize("engine", [reader for reader in _TEXT_READERS if reader != "pandas"])
@pytest.mark.parametrize("value", ["not a number", "9" * 36, "999999999999999.00", "0.011"])
def test_an_amount_that_does_not_fit_is_refused(
    engine: str, value: str, amounts_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    amounts_file.write_text(f"1|{value}\n", encoding="utf-8")
    adapter = _adapter(engine)
    if engine == "dask":
        monkeypatch.setattr("benchbox.platforms.dataframe.dask_df._SINGLE_PARTITION_MAX_INPUT_BYTES", 0)
    ctx = adapter.create_context()

    with pytest.raises(Exception, match=r"(?i)decimal|precision|column '?(amount|#1)"):
        adapter.load_table(
            ctx, "sales", [amounts_file], column_names=["id", "amount"], delimiter="|", benchmark=_Sales()
        )

    assert not ctx.table_exists("sales")


@pytest.mark.parametrize("engine", ["polars", "datafusion", "dask"])
def test_schema_backed_directory_load_validates_amounts(engine: str, amounts_file: Path) -> None:
    amounts_file.write_text("1|0.011\n", encoding="utf-8")
    manifest = {
        "benchmark": "sales",
        "scale_factor": 1.0,
        "tables": {"sales": [{"path": amounts_file.name, "size_bytes": amounts_file.stat().st_size, "row_count": 1}]},
    }
    (amounts_file.parent / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    adapter = _adapter(engine)
    ctx = adapter.create_context()

    with pytest.raises(Exception, match=r"(?i)decimal|precision|column '?(amount|#1)"):
        adapter.load_tables_from_data_source(ctx, amounts_file.parent, schema_info=_Sales().get_schema())

    assert not ctx.table_exists("sales")


@pytest.mark.usefixtures("spark_runtime_environment")
@pytest.mark.parametrize(
    ("engine", "ansi"),
    [
        ("polars", None),
        pytest.param("pyspark", False, marks=pytest.mark.skipif(not pyspark_usable(), reason="needs PySpark and Java")),
        pytest.param("pyspark", True, marks=pytest.mark.skipif(not pyspark_usable(), reason="needs PySpark and Java")),
    ],
)
@pytest.mark.parametrize(
    ("extension", "value"),
    [("csv", "1e-3"), ("tbl", "1E2"), ("csv", "0.011"), ("tbl", "999999999999999.00"), ("csv", "bad")],
)
def test_text_load_validates_every_amount_before_registering(
    engine: str, ansi: bool | None, extension: str, value: str, tmp_path: Path
) -> None:
    class SalesWithTax(_Sales):
        def get_schema(self) -> dict[str, Any]:
            schema = super().get_schema()
            schema["sales"]["columns"].append({"name": "tax", "type": "DECIMAL(16,2)"})
            return schema

    path = tmp_path / f"sales.{extension}"
    if extension == "csv":
        path.write_text(f"id,amount,tax\n1,+12.3000,-0.02\n2,,{value}\n", encoding="utf-8")
    else:
        path.write_text(f"1|+12.3000|-0.02\n2||{value}\n", encoding="utf-8")
    adapter = _adapter(engine)
    ctx = adapter.create_context()
    conf = adapter.spark.conf if ansi is not None else None
    key = "spark.sql.ansi.enabled"
    previous = conf.get(key) if conf is not None else None
    if conf is not None:
        conf.set(key, str(ansi).lower())
    try:
        with pytest.raises(Exception, match=r"(?i)decimal|precision|column '?tax"):
            adapter.load_table(ctx, "sales", [path], column_names=["id", "amount", "tax"], benchmark=SalesWithTax())
        assert not ctx.table_exists("sales")
    finally:
        if conf is not None:
            conf.set(key, previous)


@pytest.mark.usefixtures("spark_runtime_environment")
@pytest.mark.parametrize("engine", _TEXT_READERS)
def test_an_amount_with_trailing_zeros_still_loads(engine: str, amounts_file: Path) -> None:
    amounts_file.write_text("1|+00012.3000\n2|-0.02\n3|\n", encoding="utf-8")

    kind = float if engine_money_mode(engine) == FLOAT_MONEY else Decimal

    assert _read_amounts(engine, amounts_file) == [(1, kind("12.30")), (2, kind("-0.02")), (3, None)]


def test_the_parquet_cache_holds_the_declared_decimal(amounts_file: Path, tmp_path: Path) -> None:
    from benchbox.core.dataframe.data_loader import DataFrameDataLoader

    benchmark = _Sales()
    benchmark.tables = {"sales": amounts_file}
    loader = DataFrameDataLoader(platform="polars", cache_dir=tmp_path / "cache")

    cached = loader.prepare_benchmark_data(benchmark, 1.0, data_dir=tmp_path)["sales"]
    table = pq.read_table(cached)

    assert table.schema.field("amount").type == pa.decimal128(16, 2)
    assert table["amount"].to_pylist() == [LARGE, None, Decimal("0.01")]


def _prepare_for_dask(amounts_file: Path, tmp_path: Path) -> Any:
    from benchbox.core.dataframe.data_loader import DataFrameDataLoader

    benchmark = _Sales()
    benchmark.tables = {"sales": amounts_file}
    return DataFrameDataLoader(platform="dask", cache_dir=tmp_path / "cache").prepare_benchmark_data(
        benchmark, 1.0, data_dir=tmp_path
    )["sales"]


def test_the_dask_parquet_cache_holds_the_nearest_floats(amounts_file: Path, tmp_path: Path) -> None:
    table = pq.read_table(_prepare_for_dask(amounts_file, tmp_path))

    assert table.schema.field("amount").type == pa.float64()
    assert table["amount"].to_pylist() == [float(LARGE), None, 0.01]


@pytest.mark.parametrize("value", ["999999999999999.00", "0.011"])
def test_dask_preparation_does_not_hide_an_amount_that_does_not_fit(
    value: str, amounts_file: Path, tmp_path: Path
) -> None:
    amounts_file.write_text(f"1|{value}\n", encoding="utf-8")

    with pytest.raises(RuntimeError, match=r"(?i)table sales from sales\.tbl.*decimal"):
        _prepare_for_dask(amounts_file, tmp_path)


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


def test_polars_still_skips_row_groups_on_a_sorted_date(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    pl = pytest.importorskip("polars")
    from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

    days = [date(2000, 1, 1) + timedelta(days=day) for day in range(400)]
    amounts = pa.array([Decimal("1.00")] * 400, pa.decimal128(15, 2))
    path = tmp_path / "days.parquet"
    pq.write_table(pa.table({"day": days, "amount": amounts}), path, row_group_size=100)

    with pl.Config(verbose=True):
        PolarsDataFrameAdapter().read_parquet(path).filter(pl.col("day") > date(2001, 1, 15)).collect()

    assert "reading 1 / 4 row groups" in capfd.readouterr().err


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


class _Lines:
    name = "lines"

    def get_schema(self) -> dict[str, Any]:
        columns = [{"name": "quantity", "type": "INTEGER"}, {"name": "price", "type": "DECIMAL(16,2)"}]
        return {"lines": {"name": "lines", "columns": columns}}


@pytest.mark.parametrize("engine", _FLOAT_ENGINES)
@pytest.mark.parametrize("source", ["text", "parquet"])
def test_a_missing_quantity_leaves_its_product_missing(engine: str, source: str, tmp_path: Path) -> None:
    path = tmp_path / "lines.tbl"
    path.write_text(f"3|{LARGE}\n|0.01\n", encoding="utf-8")
    if source == "parquet":
        path = tmp_path / "lines.parquet"
        price = pa.array([LARGE, Decimal("0.01")], pa.decimal128(16, 2))
        pq.write_table(pa.table({"quantity": pa.array([3, None], pa.int32()), "price": price}), path)
    adapter = _adapter(engine)
    ctx = adapter.create_context()

    adapter.load_table(ctx, "lines", [path], column_names=["quantity", "price"], delimiter="|", benchmark=_Lines())
    lines = ctx.get_table("lines")
    products = lines.assign(product=lines["quantity"] * lines["price"])

    assert [product for (product,) in _pandas_family_rows(products[["product"]])] == [3 * float(LARGE), None]


def test_q24_reads_its_totals_from_a_spark_connect_frame() -> None:
    from benchbox.platforms.dataframe.unified_frame import UnifiedLazyFrame

    class ConnectFrame:
        __module__ = "pyspark.sql.connect.dataframe"

        def __getattr__(self, name: str) -> object:
            return object()

        def first(self) -> tuple[Decimal, int]:
            return Decimal("10.00"), 4

    assert UnifiedLazyFrame(ConnectFrame(), None).first_row() == (Decimal("10.00"), 4)


def test_a_spark_connect_frame_is_not_mistaken_for_a_polars_frame() -> None:
    from benchbox.platforms.dataframe.unified_frame import UnifiedLazyFrame

    class ConnectFrame:
        __module__ = "pyspark.sql.connect.dataframe"
        columns = ["amount"]

        def __getattr__(self, name: str) -> object:
            return object()

    assert UnifiedLazyFrame(ConnectFrame(), None).columns == ["amount"]


@pytest.mark.parametrize(
    ("described", "name"),
    [
        ("avg(x) AS agg1", "agg1"),
        ("CAST(x AS DOUBLE) AS `total sum`", "total sum"),
        ("x AS total sum", "total sum"),
        ("amount", None),
        ("CAST(x AS DOUBLE)", None),
        ("(CAST(x AS DOUBLE) + 1)", None),
        ("concat(x, ' AS y')", None),
    ],
)
def test_a_spark_column_reports_its_output_name(described: str, name: str | None) -> None:
    from benchbox.platforms.dataframe.unified_frame import _pyspark_output_name

    column = type("Column", (), {"__str__": lambda self: f"Column<'{described}'>"})()

    assert _pyspark_output_name(column) == name


@pytest.mark.parametrize(
    ("alias", "name"),
    [(("sum(x)",), "sum(x)"), (None, None)],
)
def test_a_spark_connect_column_reports_its_alias_node(alias: tuple[str] | None, name: str | None) -> None:
    from benchbox.platforms.dataframe.unified_frame import _pyspark_output_name

    class Expression:
        if alias:
            _alias = alias

    column = type("Column", (), {"__str__": lambda self: "Column<'CAST(x AS DOUBLE)'>"})()
    column._expr = Expression()

    assert _pyspark_output_name(column) == name


def _load_tied_suppliers(engine: str, folder: Path) -> tuple[Any, Any]:
    prices = [Decimal("76312.08"), Decimal("64588.86"), Decimal("16647.02")]
    discounts = [Decimal("0.07"), Decimal("0.03"), Decimal("0.07")]
    money = pa.decimal128(15, 2)
    tables = {
        "supplier": pa.table(
            {"s_suppkey": [1, 2, 3], **{f"s_{name}": ["a", "b", "c"] for name in ("name", "address", "phone")}}
        ),
        "lineitem": pa.table(
            {
                "l_suppkey": [1, 1, 1, 2, 2, 2, 3],
                "l_extendedprice": pa.array([*prices, *reversed(prices), Decimal("14910315.71")], money),
                "l_discount": pa.array([*discounts, *reversed(discounts), Decimal("0.99")], money),
                "l_shipdate": [date(1996, 1, 1)] * 7,
            }
        ),
    }
    adapter = _adapter(engine)
    ctx = adapter.create_context()
    for name, table in tables.items():
        pq.write_table(table, folder / f"{name}.parquet")
        adapter.load_table(ctx, name, [folder / f"{name}.parquet"])
    return adapter, ctx


@pytest.mark.usefixtures("spark_runtime_environment")
@pytest.mark.parametrize("engine", _TEXT_READERS)
def test_q15_returns_every_supplier_with_the_top_revenue(engine: str, tmp_path: Path) -> None:
    from benchbox.core.tpch.dataframe_queries import get_query

    adapter, ctx = _load_tied_suppliers(engine, tmp_path)

    result = get_query("Q15").get_impl_for_family("pandas" if engine in ("pandas", "dask") else "expression")(ctx)
    native = getattr(result, "native", result)
    rows = adapter.native_to_arrow(native).to_pylist() if engine == "pyspark" else None
    rows = (
        [tuple(row.values()) for row in rows]
        if rows is not None
        else materialize_rows(native.compute() if engine == "dask" else result)
    )

    top = Decimal("149103.1572")
    expected = pytest.approx(float(top), abs=1e-6) if engine_money_mode(engine) == FLOAT_MONEY else top
    assert [int(row[0]) for row in rows] == [1, 2]
    assert all(row[-1] == expected for row in rows)


def test_top_revenue_accepts_decimals_that_arrow_does_not_back() -> None:
    import pandas as pd

    from benchbox.core.dataframe.pandas_ops import is_top_revenue

    revenue = pd.Series([Decimal("149103.1572"), Decimal("149103.1572"), Decimal("149103.1571")], dtype=object)

    assert is_top_revenue(revenue, revenue.max()).tolist() == [True, True, False]


@pytest.mark.parametrize("engine", _FLOAT_ENGINES)
@pytest.mark.parametrize("variant", range(1, 11))
def test_every_havoc_q15_variant_keeps_tied_top_suppliers(engine: str, variant: int, tmp_path: Path) -> None:
    from benchbox.core.tpchavoc.dataframe_queries import q15

    _, ctx = _load_tied_suppliers(engine, tmp_path)

    result = getattr(q15, f"q15_v{variant}_pandas_impl")(ctx)
    native = getattr(result, "native", result)
    native = native.compute() if hasattr(native, "compute") else native

    assert sorted(int(key) for key in native["s_suppkey"]) == [1, 2]


def _count_schema_lookups(monkeypatch: pytest.MonkeyPatch, engine: str, frame: Any) -> list[None]:
    name = "collect_schema" if engine == "polars" else "schema"
    frame_class = type(frame.native)
    original = inspect.getattr_static(frame_class, name)
    accessor = getattr(original, "fget", None) or getattr(original, "func", None)
    read = accessor or original
    lookups: list[None] = []

    def counted(native: Any) -> Any:
        lookups.append(None)
        return read(native)

    monkeypatch.setattr(frame_class, name, property(counted) if accessor else counted)
    return lookups


@pytest.mark.usefixtures("spark_runtime_environment")
@pytest.mark.parametrize("engine", ["polars", "datafusion", "pyspark"])
def test_averages_of_one_frame_share_one_schema_lookup(engine: str, monkeypatch: pytest.MonkeyPatch) -> None:
    if engine == "pyspark" and not pyspark_usable():
        pytest.skip("PySpark cannot run here")
    table = pa.table(
        {
            "k": [1, 1],
            "a": pa.array([Decimal("0.01"), Decimal("0.02")], MONEY),
            "b": pa.array([Decimal("1.00"), Decimal("2.00")], MONEY),
            "c": [1.0, 2.0],
        }
    )
    ctx = _context(engine, {"t": table})
    frame = ctx.get_table("t")
    grouped = frame.group_by("k")
    averages = [ctx.col(name).mean().alias(f"avg_{name}") for name in ("a", "b", "c")]
    lookups = _count_schema_lookups(monkeypatch, engine, frame)

    result = grouped.agg(*averages)

    assert len(lookups) == 1
    assert materialize_rows(result) == [(1, 0.015, 1.5, 1.5)]


def test_a_column_replaced_in_place_is_typed_again() -> None:
    pl = pytest.importorskip("polars")
    from benchbox.platforms.dataframe.unified_frame import UnifiedLazyFrame

    ctx = _adapter("polars").create_context()
    native = pl.DataFrame({"v": [Decimal("1.00")]})
    frame = UnifiedLazyFrame(native, ctx._adapter)
    percentile = ctx.col("v").quantile(0.5)

    assert frame.select(percentile).native.dtypes == [pl.Decimal(38, 4)]
    native.replace_column(0, pl.Series("v", [1.0]))
    assert frame.select(percentile).native.dtypes == [pl.Float64]


def _connect_reference(**members: Any) -> Any:
    reference = type("ColumnReference", (), {"name": lambda self: "amount"})()
    for name, value in members.items():
        setattr(reference, name, value)
    return type("Column", (), {"_expr": reference})()


@pytest.mark.parametrize(
    ("members", "name"),
    [
        ({"_plan_id": None, "_is_metadata_column": False}, "amount"),
        ({"_plan_id": 7, "_is_metadata_column": False}, None),
        ({"_plan_id": None, "_is_metadata_column": True}, None),
        ({"_plan_id": None}, None),
        ({}, None),
    ],
)
def test_a_connect_reference_is_bare_only_when_every_detail_says_so(members: dict[str, Any], name: str | None) -> None:
    from benchbox.platforms.dataframe.unified_frame import _bare_pyspark_column_name

    assert _bare_pyspark_column_name(_connect_reference(**members)) == name


def test_a_classic_column_with_unfamiliar_internals_is_left_to_the_engine() -> None:
    pytest.importorskip("py4j")
    from benchbox.platforms.dataframe.unified_frame import _bare_pyspark_column_name

    classic = type("Column", (), {"__module__": "pyspark.sql.classic.column", "_jc": object()})()

    assert _bare_pyspark_column_name(classic) is None
