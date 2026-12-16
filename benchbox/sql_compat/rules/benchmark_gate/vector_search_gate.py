from __future__ import annotations

from benchbox.sql_compat.actions import CompatAction
from benchbox.sql_compat.context import Phase
from benchbox.sql_compat.decision import BlockBenchmarkPayload, CompatibilityDecision, FailureMode, SupportLevel
from benchbox.sql_compat.registry import REGISTRY

VECTOR_SEARCH_BLOCKS = {
    "bigquery": "The BigQuery adapter cannot load repeated vector fields from CSV or run the cosine SQL.",
    "sqlite": "The SQLite adapter has no vector storage and distance implementation.",
    "redshift": "The Redshift adapter has no vector schema and cosine implementation.",
    "datafusion": "The DataFusion SQL adapter cannot run the cosine queries.",
    "snowflake": "Snowflake does not support COPY INTO a VECTOR column. The adapter needs a staged load.",
}

for _platform, _reason in VECTOR_SEARCH_BLOCKS.items():
    REGISTRY.register(
        CompatibilityDecision(
            rule_id=f"benchmark_gate.{_platform}.vector_search.unsupported",
            action=CompatAction.BLOCK_BENCHMARK,
            support_level=SupportLevel.BLOCKED,
            failure_mode=FailureMode.UNSUPPORTED_FEATURE,
            payload=BlockBenchmarkPayload(reason=_reason),
            reason=_reason,
        ),
        Phase.BENCHMARK_GATE,
        _platform,
        benchmark="vector_search",
    )
