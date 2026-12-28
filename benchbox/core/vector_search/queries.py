# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import importlib
from dataclasses import dataclass, replace

from benchbox.core.query_catalog_base import QuerySkippedError, is_native_dialect
from benchbox.core.vector_search.generator import NUM_QUERY_VECTORS
from benchbox.core.vector_search.workload import QUERIES, VectorQuery
from benchbox.utils.dialect_utils import translate_sql_query

_VARIANT_PLATFORM_ALIASES = {"postgres": "postgresql"}


@dataclass(frozen=True, slots=True)
class _VectorExpressions:
    cosine: str
    l2: str
    cosine_order: str = "similarity DESC"

    def render(self, query: VectorQuery) -> str:
        if query.metric == "l2":
            projection, order = f"{self.l2} AS distance", "distance ASC"
        else:
            projection, order = f"{self.cosine} AS similarity", self.cosine_order
        predicate = ""
        if len(query.categories) == 1:
            predicate = f"\nWHERE v.category = '{query.categories[0]}'"
        elif query.categories:
            literals = ", ".join(f"'{value}'" for value in query.categories)
            predicate = f"\nWHERE v.category IN ({literals})"
        return f"""SELECT v.id,
       {projection}
FROM vectors v
CROSS JOIN (SELECT query_vector FROM vector_queries WHERE query_id = {query.probe_id}) q{predicate}
ORDER BY {order}
LIMIT {query.k}"""

    def exact_queries(self) -> dict[str, str]:
        return {key: self.render(query) for key, query in QUERIES.items() if not query.indexed}


_CANONICAL = _VectorExpressions(
    "array_cosine_similarity(v.embedding, q.query_vector)", "array_distance(v.embedding, q.query_vector)"
)
_PGVECTOR = _VectorExpressions(
    "1 - (v.embedding <=> q.query_vector)", "v.embedding <-> q.query_vector", "v.embedding <=> q.query_vector ASC"
)


def _validate_probe(probe_id: int) -> None:
    if type(probe_id) is not int or not 1 <= probe_id <= NUM_QUERY_VECTORS:
        raise ValueError(f"Expected a positive integer probe ID up to {NUM_QUERY_VECTORS}")


def exact_cosine_query(probe_id: int, *, dialect: str = "duckdb") -> str:
    _validate_probe(probe_id)
    expressions = {"duckdb": _CANONICAL, "postgresql": _PGVECTOR}[dialect]
    return expressions.render(replace(QUERIES["Q1"], probe_id=probe_id))


def pgvector_candidate(probe_id: int) -> str:
    _validate_probe(probe_id)
    distance = f"embedding <=> (SELECT query_vector FROM vector_queries WHERE query_id = {probe_id})"
    sql = f"""SELECT id, 1 - ({distance}) AS similarity
FROM pg_temp.benchbox_vector_ann
ORDER BY {distance}
LIMIT {QUERIES["Q5"].k}"""
    return translate_sql_query(sql, "postgres", source_dialect="postgres", identify=False)


def duckdb_candidate(*, shared: bool = False) -> str:
    table = "main.benchbox_vector_ann" if shared else "temp.main.benchbox_vector_ann"
    return f"""WITH nearest AS (
    SELECT id, array_cosine_distance(embedding, getvariable('benchbox_vector_probe')) AS distance
    FROM {table}
    ORDER BY distance
    LIMIT {QUERIES["Q5"].k}
)
SELECT id, 1 - distance AS similarity FROM nearest ORDER BY distance"""


_QUERIES = _CANONICAL.exact_queries()
_QUERIES["Q5"] = duckdb_candidate()

QUERY_VARIANTS = {
    "spark": _VectorExpressions(
        """aggregate(zip_with(v.embedding, q.query_vector, (x, y) -> x * y), 0D, (acc, z) -> acc + z)
       / NULLIF(
           sqrt(aggregate(v.embedding, 0D, (acc, x) -> acc + x * x))
           * sqrt(aggregate(q.query_vector, 0D, (acc, x) -> acc + x * x)),
           0D
         )""",
        "sqrt(aggregate(zip_with(v.embedding, q.query_vector, (x, y) -> (x - y) * (x - y)), 0D, (acc, z) -> acc + z))",
    ).exact_queries(),
    "starrocks": _VectorExpressions(
        "cosine_similarity(v.embedding, q.query_vector)", "sqrt(l2_distance(v.embedding, q.query_vector))"
    ).exact_queries(),
    "doris": _VectorExpressions(
        "1 - cosine_distance(v.embedding, q.query_vector)", "l2_distance(v.embedding, q.query_vector)"
    ).exact_queries(),
    "postgresql": _PGVECTOR.exact_queries(),
    "clickhouse": _VectorExpressions(
        "1 - cosineDistance(v.embedding, q.query_vector)",
        "L2Distance(v.embedding, q.query_vector)",
        "cosineDistance(v.embedding, q.query_vector) ASC",
    ).exact_queries(),
    "snowflake": _VectorExpressions(
        "VECTOR_COSINE_SIMILARITY(v.embedding, q.query_vector)", "VECTOR_L2_DISTANCE(v.embedding, q.query_vector)"
    ).exact_queries(),
}

for _spark_alias in ("pyspark", "velox", "databricks"):
    QUERY_VARIANTS[_spark_alias] = QUERY_VARIANTS["spark"]


class VectorSearchQueryManager:
    ALL_QUERY_IDS = list(QUERIES)

    DESCRIPTIONS: dict[str, str] = {
        "Q1": "kNN cosine similarity exact search (top-10)",
        "Q2": "kNN L2-distance exact search (top-10)",
        "Q3": "Filtered kNN cosine - single category (top-10)",
        "Q4": "Large-k exact cosine search (top-100)",
        "Q5": "HNSW cosine top-10 (requires a verified DuckDB VSS or PostgreSQL pgvector index scan)",
        "Q6": "Multi-category filtered cosine search (top-20)",
    }

    def __init__(self) -> None:
        self._queries = dict(_QUERIES)

    def get_query(self, query_id: str, *, dialect: str | None = None, platform_version: str | None = None) -> str:
        key = str(query_id).upper()
        if key not in self._queries:
            available = ", ".join(sorted(self._queries.keys()))
            raise ValueError(f"Invalid query ID: {query_id!r}. Available: {available}")

        if dialect:
            dialect_lower = _VARIANT_PLATFORM_ALIASES.get(dialect.lower(), dialect.lower())
            source = "spark" if dialect_lower in {"pyspark", "velox", "databricks"} else dialect_lower

            importlib.import_module("benchbox.sql_compat.rules.query_source.vector_search_variants")
            from benchbox.sql_compat.actions import CompatAction
            from benchbox.sql_compat.context import CompatibilityContext, Phase
            from benchbox.sql_compat.registry import REGISTRY

            ctx = CompatibilityContext(
                platform=source,
                platform_version=platform_version,
                benchmark="vector_search",
                query_id=key,
                phase=Phase.QUERY_SOURCE,
                mode="sql",
                dialect=dialect,
            )
            registry_decision = REGISTRY.resolve(ctx)
            if registry_decision is not None:
                if registry_decision.action is CompatAction.SELECT_VARIANT:
                    return registry_decision.payload.variant_sql
                if registry_decision.action is CompatAction.SKIP_QUERY:
                    reason = getattr(registry_decision.payload, "reason", None) or registry_decision.reason
                    raise QuerySkippedError(
                        f"Query '{key}' is not supported on dialect '{dialect}' "
                        f"for platform version '{platform_version or 'unknown'}': {reason}"
                    )

            if key == "Q5" and dialect_lower == "postgresql":
                return pgvector_candidate(QUERIES[key].probe_id)
            if key == "Q5" and dialect_lower != "duckdb":
                raise QuerySkippedError(f"Q5 requires verified HNSW execution, unavailable on {dialect}")
            if is_native_dialect("duckdb", dialect):
                return self._queries[key]
            return translate_sql_query(self._queries[key], dialect, source_dialect="duckdb")

        return self._queries[key]

    def get_all_queries(self, *, dialect: str | None = None, platform_version: str | None = None) -> dict[str, str]:
        queries: dict[str, str] = {}
        for qid in self.ALL_QUERY_IDS:
            try:
                queries[qid] = self.get_query(qid, dialect=dialect, platform_version=platform_version)
            except QuerySkippedError:
                continue
        return queries

    def get_description(self, query_id: str) -> str:
        return self.DESCRIPTIONS.get(str(query_id).upper(), "Unknown query")

    def variant_dialects(self) -> list[str]:
        return list(QUERY_VARIANTS.keys())
