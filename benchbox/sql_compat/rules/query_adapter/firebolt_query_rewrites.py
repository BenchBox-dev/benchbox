from __future__ import annotations

from benchbox.sql_compat.actions import CompatAction
from benchbox.sql_compat.context import Phase
from benchbox.sql_compat.decision import (
    CompatibilityDecision,
    FailureMode,
    RewriteQueryPayload,
    SupportLevel,
)
from benchbox.sql_compat.registry import REGISTRY

for _qid, _slug, _transformer_id, _reason in (
    (
        "8",
        "q8_decimal_division_to_double",
        "decimal_division_to_double",
        "Firebolt rejects division between decimals of different precision and scale; divide as DOUBLE",
    ),
    (
        "16",
        "q16_not_in_to_not_exists",
        "not_in_subquery_to_not_exists",
        "Firebolt binds the NOT in `NOT x IN (...)` to x and rejects the integer operand; use NOT EXISTS",
    ),
):
    REGISTRY.register(
        CompatibilityDecision(
            rule_id=f"query_adapter.firebolt.tpch.{_slug}",
            action=CompatAction.REWRITE_QUERY,
            support_level=SupportLevel.REWRITTEN,
            failure_mode=FailureMode.UNSUPPORTED_FEATURE,
            payload=RewriteQueryPayload(transformer_id=_transformer_id, description=_reason),
            reason=_reason,
        ),
        Phase.QUERY_ADAPTER,
        "firebolt",
        benchmark="tpch",
        query_id=_qid,
    )
