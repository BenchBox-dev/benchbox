from __future__ import annotations

from benchbox.sql_compat.actions import CompatAction
from benchbox.sql_compat.context import Phase
from benchbox.sql_compat.decision import CompatibilityDecision, FailureMode, SkipQueryPayload, SupportLevel
from benchbox.sql_compat.registry import REGISTRY

POSTGRES_TPCHAVOC_SKIPS: dict[str, str] = {
    "5_v9": "PostgreSQL-family engines reject aggregate expressions inside window definitions.",
    "7_v9": "PostgreSQL-family engines reject aggregate expressions inside window definitions.",
    "9_v9": "PostgreSQL-family engines reject aggregate expressions inside window definitions.",
    "10_v9": "PostgreSQL-family engines reject aggregate expressions inside window definitions.",
    "11_v9": "PostgreSQL-family engines reject this window expression in WHERE.",
    "13_v9": "PostgreSQL-family engines reject aggregate expressions inside window definitions.",
}

for _platform in ("pg-duckdb", "pg-mooncake", "timescaledb"):
    for _query_id, _reason in POSTGRES_TPCHAVOC_SKIPS.items():
        REGISTRY.register(
            CompatibilityDecision(
                rule_id=f"execution_filter.{_platform}.tpchavoc.{_query_id}",
                action=CompatAction.SKIP_QUERY,
                support_level=SupportLevel.SKIPPED_QUERY,
                failure_mode=FailureMode.UNSUPPORTED_FEATURE,
                payload=SkipQueryPayload(
                    reason=_reason,
                    query_id=_query_id,
                ),
                reason=_reason,
            ),
            Phase.EXECUTION_FILTER,
            _platform,
            benchmark="tpchavoc",
            query_id=_query_id,
        )
