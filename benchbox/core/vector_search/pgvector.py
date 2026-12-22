from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from benchbox.core.query_catalog_base import QuerySkippedError
from benchbox.core.vector_search.ann import AnnProbe, reference_ids, score_probes
from benchbox.core.vector_search.queries import exact_cosine_query, pgvector_candidate
from benchbox.utils.clock import elapsed_seconds, mono_time


def _nodes(plan: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield plan
    for child in plan.get("Plans", ()):
        yield from _nodes(child)


def _plan(connection: Any, sql: str) -> dict[str, Any]:
    return connection.execute("EXPLAIN (FORMAT JSON) " + sql).fetchone()[0][0]["Plan"]


def verify_pgvector_scan(connection: Any, sql: str) -> None:
    plan = _plan(connection, sql)
    if not any(
        node.get("Node Type") == "Index Scan"
        and node.get("Relation Name") == "benchbox_vector_ann"
        and node.get("Index Name") == "benchbox_vector_hnsw"
        and "<=>" in node.get("Order By", "")
        for node in _nodes(plan)
    ):
        raise QuerySkippedError("Q5 skipped: PostgreSQL did not select the cosine HNSW index")


def verify_pgvector_reference(connection: Any, sql: str) -> None:
    if any(
        node.get("Relation Name") == "vectors" and node.get("Index Name") for node in _nodes(_plan(connection, sql))
    ):
        raise ValueError("Q5 reference must be an index-free exact scan")


def pgvector_version(connection: Any) -> str:
    row = connection.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'").fetchone()
    if not row:
        raise QuerySkippedError("Q5 requires pgvector enabled in the selected database")
    return row[0]


@contextmanager
def pgvector_index(connection: Any) -> Iterator[tuple[float, float]]:
    start = mono_time()
    with connection.transaction():
        connection.execute("CREATE TEMP TABLE benchbox_vector_ann AS SELECT id, embedding FROM vectors")
        copy_seconds = elapsed_seconds(start)
        start = mono_time()
        connection.execute(
            "CREATE INDEX benchbox_vector_hnsw ON pg_temp.benchbox_vector_ann USING hnsw (embedding vector_cosine_ops)"
        )
        connection.execute("ANALYZE pg_temp.benchbox_vector_ann")
        build_seconds = elapsed_seconds(start)
    try:
        yield copy_seconds, build_seconds
    finally:
        from psycopg.pq import TransactionStatus

        if not connection.closed and connection.info.transaction_status != TransactionStatus.INERROR:
            connection.execute("DROP TABLE IF EXISTS pg_temp.benchbox_vector_ann")


@contextmanager
def prepare_pgvector(connection: Any, candidate: str, exact: str) -> Iterator[AnnProbe]:
    version = pgvector_version(connection)
    if candidate != pgvector_candidate(1):
        raise ValueError("Q5 SQL differs from the verified pgvector workload")
    verify_pgvector_reference(connection, exact)
    reference = reference_ids(connection, connection.execute(exact).fetchall())

    def select(probe_id: int) -> tuple[str, str]:
        query, indexed = exact_cosine_query(probe_id, dialect="postgresql"), pgvector_candidate(probe_id)
        verify_pgvector_reference(connection, query)
        verify_pgvector_scan(connection, indexed)
        return query, indexed

    def probe_recalls() -> list[float]:
        with connection.transaction():
            return score_probes(connection, select)

    with pgvector_index(connection) as (copy_seconds, build_seconds):
        verify_pgvector_scan(connection, candidate)
        yield AnnProbe(candidate, reference, version, copy_seconds, build_seconds, probe_recalls)
