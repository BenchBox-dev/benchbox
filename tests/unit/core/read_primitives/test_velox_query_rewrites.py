import pytest

from benchbox._vendor import sqlglot
from benchbox._vendor.sqlglot import exp
from benchbox.core.read_primitives.benchmark import ReadPrimitivesBenchmark
from benchbox.platforms.base import execution

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _Adapter(execution.TestDriversMixin):
    def __init__(self, platform_name: str) -> None:
        self.platform_name = platform_name

    def get_target_dialect(self) -> str:
        return "spark"


def _submitted(platform_name: str) -> tuple[exp.Expression, exp.Expression]:
    benchmark = ReadPrimitivesBenchmark(scale_factor=0.01)
    queries = benchmark.get_queries(dialect="spark")
    filtered = _Adapter(platform_name)._filter_queries(queries, benchmark, "read_primitives", {})
    return (
        sqlglot.parse_one(queries["window_moving_frame"], read="spark"),
        sqlglot.parse_one(filtered["window_moving_frame"], read="spark"),
    )


def _range_window(query: exp.Expression) -> exp.Window:
    return next(window for window in query.find_all(exp.Window) if window.args["spec"].args["kind"] == "RANGE")


def test_velox_submits_the_date_range_frame_over_day_numbers():
    original, submitted = _submitted("Velox")

    window = _range_window(submitted)
    assert window.args["spec"].args["start"] == exp.Literal.number(30)
    assert [type(key.this) for key in window.args["order"].expressions] == [exp.UnixDate]
    expected = _range_window(original)
    expected.args["spec"].set("start", exp.Literal.number(30))
    for key in expected.args["order"].expressions:
        key.set("this", exp.UnixDate(this=key.this))
    assert submitted == original


def test_spark_submits_the_interval_frame_unchanged():
    original, submitted = _submitted("Spark")

    assert isinstance(_range_window(submitted).args["spec"].args["start"], exp.Interval)
    assert submitted == original
