from __future__ import annotations

from benchbox.sql_compat.actions import CompatAction
from benchbox.sql_compat.context import Phase
from benchbox.sql_compat.decision import CompatibilityDecision, FailureMode, SkipQueryPayload, SupportLevel
from benchbox.sql_compat.registry import REGISTRY

CLICKHOUSE_TPCHAVOC_SKIPS: dict[str, str] = {
    "1_v10": "ClickHouse rejects a GROUP BY whose key is a CASE aliased to the same name as a column it references (alias shadowing, Code 215 NOT_AN_AGGREGATE).",
    "3_v1": "ClickHouse does not support correlated subqueries in ORDER BY (Code 48 NOT_IMPLEMENTED).",
    "3_v9": "ClickHouse rejects a window function used in WHERE (Code 184 ILLEGAL_AGGREGATION).",
    "3_v10": "ClickHouse cannot SUM a `Variant(Decimal, Float64)` column produced by this variant's mixed-type CASE (Code 43 ILLEGAL_TYPE_OF_ARGUMENT).",
    "4_v7": "ClickHouse does not support correlated subqueries in an aggregate-function argument (Code 48 NOT_IMPLEMENTED).",
    "4_v10": "ClickHouse does not support correlated subqueries in an aggregate-function argument (Code 48 NOT_IMPLEMENTED).",
    "5_v1": "ClickHouse does not support correlated subqueries in ORDER BY (Code 48 NOT_IMPLEMENTED).",
    "5_v4": "ClickHouse rejects an aggregate over a select-list-alias aggregate (nested aggregate, Code 184 ILLEGAL_AGGREGATION).",
    "5_v10": "ClickHouse cannot SUM a `Variant(Decimal, Float64)` column produced by this variant's mixed-type CASE (Code 43 ILLEGAL_TYPE_OF_ARGUMENT).",
    "10_v1": "ClickHouse does not support correlated subqueries in ORDER BY (Code 48 NOT_IMPLEMENTED).",
    "11_v4": "ClickHouse rejects an aggregate over a select-list-alias aggregate (nested aggregate, Code 184 ILLEGAL_AGGREGATION).",
    "13_v8": "ClickHouse returns a wrong result for this variant (ClickHouse 26.8.46.6: 37 rows against the canonical Q13's 36; chDB 26.11.1: NULL where the canonical count is 0).",
    "14_v8": "ClickHouse does not support correlated subqueries in an aggregate-function argument (Code 48 NOT_IMPLEMENTED).",
    "16_v1": "ClickHouse does not support correlated subqueries in ORDER BY (Code 48 NOT_IMPLEMENTED).",
    "17_v7": "ClickHouse does not support correlated subqueries in an aggregate-function argument (Code 48 NOT_IMPLEMENTED).",
    "17_v10": "ClickHouse does not support correlated subqueries in an aggregate-function argument (Code 48 NOT_IMPLEMENTED).",
}

CLICKHOUSE_SERVER_TPCHAVOC_SKIPS: dict[str, str] = {
    **CLICKHOUSE_TPCHAVOC_SKIPS,
    "16_v4": "Unproven on ClickHouse Server (CI pins 26.8) and Cloud: this variant's correlated subquery passes on chDB (chdb-core 26.11.1) but has not run there.",
}

_CLICKHOUSE_TPCHAVOC_PLATFORMS = ("clickhouse-local", "clickhouse-server", "clickhouse-cloud")

for _platform in _CLICKHOUSE_TPCHAVOC_PLATFORMS:
    _skips = CLICKHOUSE_TPCHAVOC_SKIPS if _platform == "clickhouse-local" else CLICKHOUSE_SERVER_TPCHAVOC_SKIPS
    for _query_id, _reason in _skips.items():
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
