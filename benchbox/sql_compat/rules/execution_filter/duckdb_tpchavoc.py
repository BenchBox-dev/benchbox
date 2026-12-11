from __future__ import annotations

from benchbox.sql_compat.actions import CompatAction
from benchbox.sql_compat.context import Phase
from benchbox.sql_compat.decision import CompatibilityDecision, FailureMode, SkipQueryPayload, SupportLevel
from benchbox.sql_compat.registry import REGISTRY

DUCKDB_TPCHAVOC_SKIPS: dict[str, str] = {
    "5_v1": (
        "DuckDB 2.0.1 and later plan this correlated scalar subquery plus EXISTS variant so that it spills the "
        "whole join to disk and fills max_temp_directory_size (83 GiB on the runner; 8 GiB in a bounded SF1 "
        "reproduction) without finishing; DuckDB 2.0.0 completes it in under a second."
    ),
}

for _query_id, _reason in DUCKDB_TPCHAVOC_SKIPS.items():
    REGISTRY.register(
        CompatibilityDecision(
            rule_id=f"execution_filter.duckdb.tpchavoc.{_query_id}",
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
        "duckdb",
        benchmark="tpchavoc",
        query_id=_query_id,
    )
