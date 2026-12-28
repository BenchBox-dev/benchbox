from __future__ import annotations

from dataclasses import dataclass

from benchbox.sql_compat.actions import CompatAction
from benchbox.sql_compat.context import Phase
from benchbox.sql_compat.decision import BlockBenchmarkPayload, CompatibilityDecision, FailureMode, SupportLevel
from benchbox.sql_compat.registry import REGISTRY

VECTOR_SEARCH_BLOCKS = {
    "bigquery": "The BigQuery adapter cannot load repeated vector fields from CSV or run the cosine SQL.",
    "cedardb": "CedarDB cannot configure a vector extension: CREATE EXTENSION is not implemented.",
    "sqlite": "The SQLite adapter has no vector storage and distance implementation.",
    "redshift": "The Redshift adapter has no vector schema and cosine implementation.",
    "datafusion": "The DataFusion SQL adapter cannot run the cosine queries.",
    "ducklake": "DuckLake has no fixed-size array type, so it cannot store the FLOAT[N] vectors the queries need.",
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


VECTOR_SEARCH_DATAFRAME_PLATFORMS = frozenset({"pandas", "polars", "pyspark"})


@dataclass(frozen=True)
class VectorSearchAdmission:
    platform: str
    mode: str
    executable: bool
    reason: str


def _resolve_route(platform: str, mode: str | None) -> tuple[str | None, str, str | None]:
    from benchbox.core.deployment import LEGACY_CLICKHOUSE_SELECTOR_BASE, resolve_config_platform
    from benchbox.core.platform_manifest import (
        PLATFORM_MANIFEST_BY_KEY,
        get_all_platform_aliases,
        get_platform_alias_modes,
    )
    from benchbox.core.platform_registry import PlatformRegistry

    mode = mode if mode in ("sql", "dataframe") else None
    key = platform.strip().lower()
    if key.startswith(f"{LEGACY_CLICKHOUSE_SELECTOR_BASE}:"):
        key = key.replace(":", "-", 1)
    try:
        selection = resolve_config_platform(key)
    except ValueError as exc:
        return None, mode or "sql", str(exc)
    canonical = get_all_platform_aliases().get(selection.platform, selection.platform)
    if canonical not in PLATFORM_MANIFEST_BY_KEY:
        return None, mode or "sql", f"'{platform}' is not a known BenchBox platform."
    resolved_mode = mode or selection.implied_mode or get_platform_alias_modes("cli").get(key)
    return canonical, resolved_mode or PlatformRegistry.get_default_mode(canonical), None


def vector_search_admission(
    platform: str, mode: str | None = None, *, table_mode: str | None = None
) -> VectorSearchAdmission:
    from benchbox.core.platform_registry import PlatformRegistry

    canonical, resolved_mode, error = _resolve_route(platform, mode)
    if canonical is None:
        return VectorSearchAdmission(platform, resolved_mode, False, error or "")
    if resolved_mode == "dataframe" and canonical in VECTOR_SEARCH_DATAFRAME_PLATFORMS:
        return VectorSearchAdmission(canonical, resolved_mode, True, "Native DataFrame implementation.")
    blocked = PlatformRegistry.get_benchmark_block_reason(canonical, "vector_search")
    if blocked:
        return VectorSearchAdmission(canonical, resolved_mode, False, blocked)
    capabilities = PlatformRegistry.get_platform_capabilities(canonical)
    if resolved_mode == "sql" and capabilities is not None and capabilities.supports_sql:
        if canonical in {"duckdb", "motherduck"} and (table_mode or "").lower() == "external":
            return VectorSearchAdmission(
                canonical,
                resolved_mode,
                False,
                "External tables do not preserve fixed-width vectors. Use --table-mode native.",
            )
        return VectorSearchAdmission(canonical, resolved_mode, True, "No known Vector Search failure.")
    return VectorSearchAdmission(
        canonical, resolved_mode, False, f"vector_search has no {resolved_mode} implementation on {canonical}."
    )
