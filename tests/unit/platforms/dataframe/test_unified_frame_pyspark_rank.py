from __future__ import annotations

import sys

import pytest

from tests.utilities.optional_engines import pyspark_skip_reason, pyspark_usable

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.skipif(sys.platform == "win32", reason="PySpark needs winutils.exe on Windows"),
    pytest.mark.skipif(not pyspark_usable(), reason=pyspark_skip_reason() or "PySpark is usable"),
]


@pytest.fixture(scope="module")
def spark(pyspark_test_environment):
    from benchbox.platforms.dataframe.pyspark_df import PySparkDataFrameAdapter

    adapter = PySparkDataFrameAdapter(master="local[1]", app_name="BenchBox-Rank-PySpark", driver_memory="1g")
    adapter.create_context()
    yield adapter.spark
    adapter.close()


@pytest.mark.parametrize(
    ("method", "descending", "expected"),
    [
        ("min", False, {1: 1, 2: 2, 3: 2, 4: 4}),
        ("min", True, {1: 4, 2: 2, 3: 2, 4: 1}),
        ("dense", False, {1: 1, 2: 2, 3: 2, 4: 3}),
    ],
)
def test_pyspark_rank_without_over_ranks_the_whole_frame(spark, method, descending, expected):
    from types import SimpleNamespace

    from pyspark.sql.functions import col

    from benchbox.platforms.dataframe.unified_frame import UnifiedExpr, UnifiedLazyFrame

    frame = UnifiedLazyFrame(
        spark.createDataFrame([(1, 10.5), (2, 20.5), (3, 20.5), (4, 90.5)], ["id", "x"]),
        adapter=SimpleNamespace(platform_name="PySpark"),
    )

    ranked = frame.with_columns(UnifiedExpr(col("x")).rank(method=method, descending=descending).alias("r"))

    assert {row["id"]: row["r"] for row in ranked.native.collect()} == expected
