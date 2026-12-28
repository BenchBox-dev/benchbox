from __future__ import annotations

from benchbox.sql_compat.actions import CompatAction
from benchbox.sql_compat.context import Phase
from benchbox.sql_compat.decision import CompatibilityDecision, FailureMode, SkipQueryPayload, SupportLevel
from benchbox.sql_compat.registry import REGISTRY

_NO_TABLESAMPLE = (
    "Firebolt does not support TABLESAMPLE: "
    "https://docs.firebolt.io/reference-sql/postgresql-differences lists it as not available."
)

FIREBOLT_READ_PRIMITIVES_SKIPS: dict[str, str] = {
    "decimal_arithmetic": (
        "Firebolt's PostgreSQL translation dialect does not provide the exact DECIMAL(38,23) quotient."
    ),
    "sampling_system": _NO_TABLESAMPLE,
    "sampling_bernoulli": _NO_TABLESAMPLE,
    "sampling_system_random": _NO_TABLESAMPLE,
    "sampling_system_random_topn": _NO_TABLESAMPLE,
}

for _query_id, _reason in FIREBOLT_READ_PRIMITIVES_SKIPS.items():
    REGISTRY.register(
        CompatibilityDecision(
            rule_id=f"execution_filter.firebolt.read_primitives.{_query_id}",
            action=CompatAction.SKIP_QUERY,
            support_level=SupportLevel.SKIPPED_QUERY,
            failure_mode=FailureMode.UNSUPPORTED_FEATURE,
            payload=SkipQueryPayload(reason=_reason, query_id=_query_id),
            reason=_reason,
        ),
        Phase.EXECUTION_FILTER,
        "firebolt",
        benchmark="read_primitives",
        query_id=_query_id,
    )
