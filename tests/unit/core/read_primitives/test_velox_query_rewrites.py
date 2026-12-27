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


def _range_start(query: exp.Expression) -> exp.Expression:
    return next(frame for frame in query.find_all(exp.WindowSpec) if frame.args["kind"] == "RANGE").args["start"]


def test_velox_submits_the_date_range_frame_as_a_day_count():
    original, submitted = _submitted("Velox")

    assert _range_start(submitted) == exp.Literal.number(30)
    _range_start(original).replace(exp.Literal.number(30))
    assert submitted == original


def test_spark_submits_the_interval_frame_unchanged():
    original, submitted = _submitted("Spark")

    assert isinstance(_range_start(submitted), exp.Interval)
    assert submitted == original
