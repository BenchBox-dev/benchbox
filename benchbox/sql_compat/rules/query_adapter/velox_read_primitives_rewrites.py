from __future__ import annotations

from collections.abc import Callable

from benchbox.sql_compat.actions import CompatAction
from benchbox.sql_compat.context import Phase
from benchbox.sql_compat.decision import CompatibilityDecision, FailureMode, RewriteQueryPayload, SupportLevel
from benchbox.sql_compat.registry import REGISTRY
from benchbox.utils.dialect_utils import date_range_frames_to_day_numbers

VELOX_READ_PRIMITIVES_REWRITES: dict[str, Callable[[str], str]] = {
    "window_moving_frame": date_range_frames_to_day_numbers,
}

_REASON = (
    "Gluten 1.6.0 cannot plan a RANGE frame with an interval bound over a DATE order key (apache/gluten#13201). "
    "With only the bound written as a day count it re-sorts on the date alone and drops the statement's ORDER BY, "
    "so the frame also orders by the day number."
)

REGISTRY.register(
    CompatibilityDecision(
        rule_id="query_adapter.velox.read_primitives.window_moving_frame",
        action=CompatAction.REWRITE_QUERY,
        support_level=SupportLevel.REWRITTEN,
        failure_mode=FailureMode.UNSUPPORTED_FEATURE,
        payload=RewriteQueryPayload(transformer_id="date_range_frames_to_day_numbers", description=_REASON),
        reason=_REASON,
    ),
    Phase.QUERY_ADAPTER,
    "velox",
    benchmark="read_primitives",
    query_id="window_moving_frame",
)
