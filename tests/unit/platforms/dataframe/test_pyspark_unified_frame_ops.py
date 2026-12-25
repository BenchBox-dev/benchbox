from __future__ import annotations

import os
import sys
from datetime import date, datetime
from decimal import Decimal

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.fixture(scope="module")
def spark_session():
    if sys.platform == "win32":
        pytest.skip("Local Spark on Windows requires Hadoop winutils.exe setup")
    pytest.importorskip("pyspark", reason="requires PySpark")
    from benchbox.platforms.pyspark import ensure_compatible_java, is_java_compatible

    with pytest.MonkeyPatch.context() as settings:
        settings.setenv("JAVA_HOME", os.environ.get("JAVA_HOME", ""))
        settings.setenv("PYSPARK_PYTHON", sys.executable)
        settings.setenv("SPARK_LOCAL_IP", "127.0.0.1")
        version, _ = ensure_compatible_java()
        if not is_java_compatible(version):
            pytest.skip("requires a compatible Java runtime")
        from pyspark.sql import SparkSession

        spark = (
            SparkSession.builder.master("local[1]")
            .appName("BenchBox-unified-frame-ops")
            .config("spark.ui.enabled", "false")
            .config("spark.sql.shuffle.partitions", "1")
            .getOrCreate()
        )
        try:
            yield spark
        finally:
            spark.stop()


@pytest.fixture(params=["pyspark", "lakesail"])
def ctx(request, spark_session):
    from benchbox.platforms.dataframe.lakesail_df import LakeSailDataFrameAdapter
    from benchbox.platforms.dataframe.pyspark_df import PySparkDataFrameAdapter

    adapter = PySparkDataFrameAdapter() if request.param == "pyspark" else LakeSailDataFrameAdapter()
    adapter._spark = spark_session
    try:
        yield adapter.create_context(), spark_session
    finally:
        adapter._spark = None


def _frame(ctx, spark, rows, schema):
    from benchbox.platforms.dataframe.unified_frame import UnifiedLazyFrame

    return UnifiedLazyFrame(spark.createDataFrame(rows, schema), ctx._adapter)


def test_chained_when_then_builds_one_case_expression(ctx):
    context, spark = ctx
    frame = _frame(context, spark, [(-1,), (0,), (5,)], "v INT")
    col, lit = context.col, context.lit
    label = (
        context.when(col("v") < lit(0))
        .then(lit("neg"))
        .when(col("v") == lit(0))
        .then(lit("zero"))
        .otherwise(lit("pos"))
    )
    rows = frame.with_columns(label.alias("label")).sort(["v"]).native.collect()
    assert [r["label"] for r in rows] == ["neg", "zero", "pos"]


def test_slice_applies_offset_then_length_after_sort(ctx):
    context, spark = ctx
    frame = _frame(context, spark, [(i,) for i in (5, 3, 9, 1, 7)], "v INT")
    rows = frame.sort(["v"]).slice(1, 2).native.collect()
    assert [r["v"] for r in rows] == [3, 5]
    assert [r["v"] for r in frame.sort(["v"]).slice(0, 2).native.collect()] == [1, 3]
    assert [r["v"] for r in frame.sort(["v"]).slice(3).native.collect()] == [7, 9]


def test_date_differences_count_whole_days_and_seconds(ctx):
    context, spark = ctx
    frame = _frame(
        context,
        spark,
        [
            (date(2000, 3, 1), date(2000, 2, 28), datetime(2000, 1, 3, 12, 0, 1, 500000), datetime(2000, 1, 1)),
            (date(1900, 2, 28), date(1900, 3, 1), datetime(2000, 1, 1), datetime(2000, 1, 3, 12, 0, 1, 500000)),
            (None, date(2000, 1, 1), None, datetime(2000, 1, 1)),
        ],
        "a DATE, b DATE, c TIMESTAMP_NTZ, d TIMESTAMP_NTZ",
    )
    col = context.col
    days, instants = col("a") - col("b"), col("c") - col("d")
    rows = frame.select(
        days.dt.total_days().alias("days"),
        days.dt.total_seconds().alias("day_seconds"),
        instants.dt.total_days().alias("instant_days"),
        instants.dt.total_seconds().alias("instant_seconds"),
    ).native.collect()
    assert [tuple(row) for row in rows] == [
        (2, 172_800, 2, 216_001),
        (-1, -86_400, -2, -216_001),
        (None, None, None, None),
    ]


def test_read_primitives_days_to_ship_matches_duckdb(ctx):
    duckdb = pytest.importorskip("duckdb")
    pa = pytest.importorskip("pyarrow")
    from benchbox.core.read_primitives.dataframe_queries import asof_join_basic_expression_impl
    from benchbox.core.read_primitives.queries import ReadPrimitivesQueryManager

    context, spark = ctx
    orders = [(1, date(1994, 12, 30), Decimal("10.00")), (2, date(1995, 1, 20), Decimal("20.00"))]
    lineitem = [(1, date(1995, 1, 1)), (1, date(1995, 1, 31)), (2, date(1995, 1, 19)), (2, date(1995, 1, 20))]
    context.register_table(
        "orders", _frame(context, spark, orders, "o_orderkey INT, o_orderdate DATE, o_totalprice DECIMAL(15,2)").native
    )
    context.register_table("lineitem", _frame(context, spark, lineitem, "l_orderkey INT, l_shipdate DATE").native)
    connection = duckdb.connect()
    for name, columns, rows in (
        ("orders", ("o_orderkey", "o_orderdate", "o_totalprice"), orders),
        ("lineitem", ("l_orderkey", "l_shipdate"), lineitem),
    ):
        connection.register(name, pa.table(dict(zip(columns, map(list, zip(*rows, strict=True)), strict=True))))

    result = asof_join_basic_expression_impl(context).native.collect()

    assert [tuple(row) for row in result] == connection.execute(
        ReadPrimitivesQueryManager().get_query("asof_join_basic")
    ).fetchall()


def test_date_add_accepts_wrapped_column(ctx):
    context, spark = ctx
    frame = _frame(context, spark, [("2001-01-01",)], "d STRING")
    expr = context.date_add(context.cast_date(context.col("d")), 5)
    rows = frame.select(expr.alias("r")).native.collect()
    assert str(rows[0]["r"]) == "2001-01-06"


def test_create_dataframe_with_all_null_column(ctx):
    context, _ = ctx
    if context._adapter.platform_name != "PySpark":
        pytest.skip("LakeSail builds in-memory frames through a different path")
    frame = context.create_dataframe({"ratio": [None]})
    assert frame.native.collect()[0]["ratio"] is None
