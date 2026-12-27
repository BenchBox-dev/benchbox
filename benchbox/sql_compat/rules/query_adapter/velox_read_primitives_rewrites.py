from __future__ import annotations

from collections.abc import Callable

from benchbox._vendor import sqlglot
from benchbox._vendor.sqlglot import exp
from benchbox.sql_compat.actions import CompatAction
from benchbox.sql_compat.context import Phase
from benchbox.sql_compat.decision import CompatibilityDecision, FailureMode, RewriteQueryPayload, SupportLevel
from benchbox.sql_compat.registry import REGISTRY


def range_day_intervals_to_day_counts(sql: str) -> str:
    query = sqlglot.parse_one(sql, read="spark")
    for frame in query.find_all(exp.WindowSpec):
        if frame.args.get("kind") != "RANGE":
            continue
        for side in ("start", "end"):
            bound = frame.args.get(side)
            if isinstance(bound, exp.Interval) and bound.text("unit").upper() == "DAY":
                frame.set(side, exp.Literal.number(bound.this.name))
    return query.sql(dialect="spark")


VELOX_READ_PRIMITIVES_REWRITES: dict[str, Callable[[str], str]] = {
    "window_moving_frame": range_day_intervals_to_day_counts,
}

_REASON = (
    "Gluten 1.6.0 cannot plan a RANGE frame with an interval bound over a DATE order key (apache/gluten#13201); "
    "a day count selects the same rows and runs on Velox."
)

REGISTRY.register(
    CompatibilityDecision(
        rule_id="query_adapter.velox.read_primitives.window_moving_frame",
        action=CompatAction.REWRITE_QUERY,
        support_level=SupportLevel.REWRITTEN,
        failure_mode=FailureMode.UNSUPPORTED_FEATURE,
        payload=RewriteQueryPayload(transformer_id="range_day_intervals_to_day_counts", description=_REASON),
        reason=_REASON,
    ),
    Phase.QUERY_ADAPTER,
    "velox",
    benchmark="read_primitives",
    query_id="window_moving_frame",
)
