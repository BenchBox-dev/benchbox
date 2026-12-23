from __future__ import annotations

from benchbox.sql_compat.actions import CompatAction
from benchbox.sql_compat.context import Phase
from benchbox.sql_compat.decision import CompatibilityDecision, FailureMode, SkipQueryPayload, SupportLevel
from benchbox.sql_compat.registry import REGISTRY

CLOUD_TPCHAVOC_SKIPS: dict[str, dict[str, str]] = {
    "bigquery": {
        "2_v2": "BigQuery rejects the correlated scalar subquery in this grouped variant.",
    },
    "snowflake": {
        "1_v7": "The Snowflake form of the list aggregates (REDUCE over TRANSFORM(ARRAYS_ZIP(...))) has not run on Snowflake yet, so its results are unproven.",
        "2_v2": "Snowflake rejects the correlated scalar subquery in this grouped variant.",
    },
    "databricks": {
        "1_v7": "The Databricks form of the list aggregates (AGGREGATE over SORT_ARRAY(COLLECT_LIST(...))) has not run on Databricks yet, so its results are unproven.",
    },
}

for _platform, _skips in CLOUD_TPCHAVOC_SKIPS.items():
    for _query_id, _reason in _skips.items():
        REGISTRY.register(
            CompatibilityDecision(
                rule_id=f"execution_filter.{_platform}.tpchavoc.{_query_id}",
                action=CompatAction.SKIP_QUERY,
                support_level=SupportLevel.SKIPPED_QUERY,
                failure_mode=FailureMode.UNSUPPORTED_FEATURE,
                payload=SkipQueryPayload(reason=_reason, query_id=_query_id),
                reason=_reason,
            ),
            Phase.EXECUTION_FILTER,
            _platform,
            benchmark="tpchavoc",
            query_id=_query_id,
        )
