from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from typing import Any

from benchbox.core.query_catalog_base import QuerySkippedError
from benchbox.core.tuning.applied_ledger import PHASE_POST_LOAD, PHASE_SESSION
from benchbox.core.vector_search.ann import UNTUNED, AnnProbe, HnswTuning, reference_ids, score_probes
from benchbox.core.vector_search.queries import exact_cosine_query, pgvector_candidate
from benchbox.utils.clock import elapsed_seconds, mono_time

_BUILD_OPTIONS = {"ef_construction": "ef_construction", "m": "m"}
MAX_VECTOR_DIMENSIONS = 16_000
MAX_HNSW_DIMENSIONS = 2_000


def pgvector_refusal(dimensions: int, *, only_indexed: bool, parquet: bool) -> str | None:
    if dimensions > MAX_VECTOR_DIMENSIONS:
        return (
            f"Vector Search on PostgreSQL supports at most {MAX_VECTOR_DIMENSIONS:,} dimensions, the limit of the "
            f"pgvector vector type; {dimensions:,} were requested."
        )
    if only_indexed and dimensions > MAX_HNSW_DIMENSIONS:
        return f"{_hnsw_limit_reason(dimensions)} Q5 is the only query requested, so there is nothing to run."
    if parquet:
        return (
            "Vector Search on PostgreSQL cannot load vectors from Parquet. Run without --table-format, --presort and "
            "--file-layout, and without a file layout in the tuning file, to load the CSV data."
        )
    return None


def _hnsw_limit_reason(dimensions: int) -> str:
    return (
        f"Q5 needs a pgvector HNSW index, which supports at most {MAX_HNSW_DIMENSIONS:,} dimensions; "
        f"the vectors have {dimensions:,}."
    )


def require_indexable_width(connection: Any) -> None:
    row = connection.execute("SELECT vector_dims(embedding) FROM vectors LIMIT 1").fetchone()
    if row and row[0] > MAX_HNSW_DIMENSIONS:
        raise QuerySkippedError(_hnsw_limit_reason(row[0]))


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


def verify_pgvector_settings(connection: Any, tuning: HnswTuning) -> None:
    options, ef_search, default_search = connection.execute(
        "SELECT reloptions, current_setting('hnsw.ef_search'), boot_val FROM pg_class CROSS JOIN pg_settings "
        "WHERE pg_class.oid = 'pg_temp.benchbox_vector_hnsw'::regclass AND pg_settings.name = 'hnsw.ef_search'"
    ).fetchone()
    reported = dict(option.split("=", 1) for option in options or ())
    reported["ef_search"] = ef_search
    tuning.require(reported, default_search=int(default_search))


@contextmanager
def pgvector_index(
    connection: Any, tuning: HnswTuning = UNTUNED, *, adapter_managed: bool = False
) -> Iterator[tuple[float, float]]:
    build_options = tuning.build_options(_BUILD_OPTIONS)
    create_index = (
        "CREATE INDEX benchbox_vector_hnsw ON pg_temp.benchbox_vector_ann USING hnsw (embedding vector_cosine_ops)"
        + (f" WITH ({', '.join(build_options)})" if build_options else "")
    )
    start = mono_time()
    with connection.transaction():
        connection.execute("CREATE TEMP TABLE benchbox_vector_ann AS SELECT id, embedding FROM vectors")
        copy_seconds = elapsed_seconds(start)
        start = mono_time()
        connection.execute(create_index)
        connection.execute("ANALYZE pg_temp.benchbox_vector_ann")
        build_seconds = elapsed_seconds(start)
        previous, default_search = connection.execute(
            "SELECT setting::int, boot_val::int FROM pg_settings WHERE name = 'hnsw.ef_search'"
        ).fetchone()
        search = default_search if tuning.ef_search is None else tuning.ef_search
        if search != previous or tuning.ef_search is not None:
            connection.execute(f"SET hnsw.ef_search = {search}")
    if build_options:
        tuning.record(create_index, PHASE_POST_LOAD)
    if tuning.ef_search is not None:
        tuning.record(f"SET hnsw.ef_search = {tuning.ef_search}", PHASE_SESSION)
    try:
        with nullcontext() if adapter_managed else connection.transaction():
            verify_pgvector_settings(connection, tuning)
            yield copy_seconds, build_seconds
    finally:
        from psycopg.pq import TransactionStatus

        if not connection.closed and connection.info.transaction_status != TransactionStatus.INERROR:
            connection.execute("DROP TABLE IF EXISTS pg_temp.benchbox_vector_ann")
            if search != previous or tuning.ef_search is not None:
                connection.execute(f"SET hnsw.ef_search = {previous}")


@contextmanager
def prepare_pgvector(
    connection: Any,
    candidate: str,
    exact: str,
    tuning: HnswTuning = UNTUNED,
    *,
    adapter_managed: bool = False,
) -> Iterator[AnnProbe]:
    version = pgvector_version(connection)
    if candidate != pgvector_candidate(1):
        raise ValueError("Q5 SQL differs from the verified pgvector workload")
    require_indexable_width(connection)
    verify_pgvector_reference(connection, exact)
    reference = reference_ids(connection, connection.execute(exact).fetchall())

    def select(probe_id: int) -> tuple[str, str]:
        query, indexed = exact_cosine_query(probe_id, dialect="postgresql"), pgvector_candidate(probe_id)
        verify_pgvector_reference(connection, query)
        verify_pgvector_scan(connection, indexed)
        return query, indexed

    def probe_recalls() -> list[float]:
        with connection.transaction():
            verify_pgvector_settings(connection, tuning)
            return score_probes(connection, select)

    with pgvector_index(connection, tuning, adapter_managed=adapter_managed) as (copy_seconds, build_seconds):
        verify_pgvector_scan(connection, candidate)
        yield AnnProbe(candidate, reference, version, copy_seconds, build_seconds, probe_recalls)
