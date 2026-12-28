from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any

from benchbox.core.results.query_workload_policy import (
    VECTOR_SEARCH_BENCHMARK_ID,
    VECTOR_SEARCH_POSTGRESQL_BACKEND,
    VECTOR_SEARCH_Q5_DUCKDB_PATTERN,
    VECTOR_SEARCH_Q5_QUERY_ID,
    VECTOR_SEARCH_Q5_REVISION_HNSW,
    VECTOR_SEARCH_Q5_REVISION_PGVECTOR_HNSW,
    is_pgvector_q5_revision,
    normalize_query_revisions,
)
from benchbox.core.results.schema_policy import supports_hnsw_settings_revision, supports_vector_recall_cohort

DUCKDB_OPERATOR = "HNSW_INDEX_SCAN"
DUCKDB_PLATFORM_NAME = "duckdb"
POSTGRESQL_OPERATOR = "Index Scan"
POSTGRESQL_INDEX_METHOD = "hnsw"
POSTGRESQL_INDEX_OPCLASS = "vector_cosine_ops"
POSTGRESQL_PLATFORM_NAME = "postgresql"
LATENCY_MIN_SAMPLES = {"p50": 1, "p95": 20, "p99": 100}
RECALL_PROBES = 100
BASE_KEYS = frozenset(
    {"query_id", "probe_id", "operator", "measurements", "recall_at_10", "queries_per_second", "latency_ms"}
)
COHORT_KEYS = frozenset({"recall_probes", "min_recall_at_10", "table_copy_ms", "index_build_ms"})
POSTGRESQL_KEYS = BASE_KEYS | {"backend", "index_method", "extension_version", "index_opclass"}


def _is_number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value) and value >= 0


def _cohort_problem(metrics: Mapping[str, Any]) -> bool:
    lowest = metrics["min_recall_at_10"]
    return (
        type(metrics["recall_probes"]) is not int
        or metrics["recall_probes"] != RECALL_PROBES
        or not all(_is_number(n) for n in (lowest, metrics["table_copy_ms"], metrics["index_build_ms"]))
        or lowest > metrics["recall_at_10"]
    )


def _measurements_problem(metrics: Mapping[str, Any], *, cohort: bool) -> bool:
    latency, count = metrics["latency_ms"], metrics["measurements"]
    if type(count) is not int or count < 1:
        return True
    expected = {key for key, minimum in LATENCY_MIN_SAMPLES.items() if not cohort or count >= minimum}
    if not isinstance(latency, Mapping) or set(latency) != expected:
        return True
    recall, qps = metrics["recall_at_10"], metrics["queries_per_second"]
    return (
        metrics["query_id"] != VECTOR_SEARCH_Q5_QUERY_ID
        or type(metrics["probe_id"]) is not int
        or metrics["probe_id"] != 1
        or not all(_is_number(n) for n in (recall, qps, *latency.values()))
        or recall > 1
        or qps <= 0
    )


def _platform_name(platform: object) -> str:
    name = platform.get("name") if isinstance(platform, Mapping) else None
    return name.strip().lower() if isinstance(name, str) else ""


def _q5_revision(benchmark: Mapping[str, Any]) -> str | None:
    revisions = normalize_query_revisions(benchmark.get("query_revisions"), benchmark_id=VECTOR_SEARCH_BENCHMARK_ID)
    return (revisions or {}).get(VECTOR_SEARCH_Q5_QUERY_ID)


def _postgresql_pair_problem(
    metrics: Mapping[str, Any], benchmark: Mapping[str, Any], platform: object, version: str
) -> str | None:
    extension_version = metrics["extension_version"]
    if (
        metrics["backend"] != VECTOR_SEARCH_POSTGRESQL_BACKEND
        or metrics["operator"] != POSTGRESQL_OPERATOR
        or metrics["index_method"] != POSTGRESQL_INDEX_METHOD
        or metrics["index_opclass"] != POSTGRESQL_INDEX_OPCLASS
        or not isinstance(extension_version, str)
        or not extension_version.strip()
    ):
        return "benchmark.vector_search holds invalid pgvector HNSW evidence"
    if _platform_name(platform) != POSTGRESQL_PLATFORM_NAME:
        return "benchmark.vector_search pgvector evidence requires platform.name PostgreSQL"
    revision = _q5_revision(benchmark)
    if not is_pgvector_q5_revision(revision):
        return (
            "benchmark.vector_search pgvector evidence requires benchmark.query_revisions Q5 = "
            f"{VECTOR_SEARCH_Q5_REVISION_PGVECTOR_HNSW}, with any HNSW settings appended"
        )
    if revision != VECTOR_SEARCH_Q5_REVISION_PGVECTOR_HNSW and not supports_hnsw_settings_revision(version):
        return "benchmark.vector_search HNSW settings on PostgreSQL require schema version 2.16 or later"
    return None


def vector_search_evidence_problem(benchmark: Mapping[str, Any], platform: object, version: str) -> str | None:
    metrics = benchmark.get("vector_search")
    portable = isinstance(metrics, Mapping) and "backend" in metrics
    cohort = supports_vector_recall_cohort(version)
    if portable and not cohort:
        return "benchmark.vector_search pgvector evidence requires schema version 2.15 or later"
    keys = (POSTGRESQL_KEYS if portable else BASE_KEYS) | (COHORT_KEYS if cohort else frozenset())
    if not isinstance(metrics, Mapping) or set(metrics) != keys:
        return f"benchmark.vector_search must have exactly {sorted(keys)}"
    if _measurements_problem(metrics, cohort=cohort) or (cohort and _cohort_problem(metrics)):
        return "benchmark.vector_search holds invalid HNSW evidence"
    if portable:
        return _postgresql_pair_problem(metrics, benchmark, platform, version)
    if _platform_name(platform) != DUCKDB_PLATFORM_NAME or metrics["operator"] != DUCKDB_OPERATOR:
        return "benchmark.vector_search requires a DuckDB HNSW index scan on platform.name DuckDB"
    if "query_revisions" not in benchmark:
        return None
    revisions = benchmark["query_revisions"]
    revision = revisions.get(VECTOR_SEARCH_Q5_QUERY_ID) if isinstance(revisions, Mapping) else None
    if not isinstance(revision, str) or not re.fullmatch(VECTOR_SEARCH_Q5_DUCKDB_PATTERN, revision):
        return "benchmark.vector_search DuckDB evidence requires a canonical duckdb-hnsw Q5 revision"
    if revision != VECTOR_SEARCH_Q5_REVISION_HNSW and not supports_hnsw_settings_revision(version):
        return "benchmark.vector_search HNSW settings on DuckDB require schema version 2.16 or later"
    return None
