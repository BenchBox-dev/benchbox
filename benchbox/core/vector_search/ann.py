from __future__ import annotations

import json
import math
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from benchbox.core.query_catalog_base import QuerySkippedError
from benchbox.core.vector_search.metrics import (
    latency_percentiles,
    queries_per_second,
    recall_at_k,
    validate_search_result,
)
from benchbox.core.vector_search.workload import QUERIES
from benchbox.utils.clock import elapsed_seconds, mono_time

_K = QUERIES["Q5"].k


def _uses_hnsw(nodes: list[dict[str, Any]]) -> bool:
    return any(node["name"] == "HNSW_INDEX_SCAN" or _uses_hnsw(node["children"]) for node in nodes)


def _neighbor_ids(rows: Sequence[Sequence[Any]], *, corpus_size: int | None = None) -> list[int]:
    validate_search_result("Q5", rows)
    if any(type(row[0]) is not int or abs(float(row[1])) > 1.00001 for row in rows):
        raise ValueError("Q5 requires integer IDs and valid cosine similarities")
    if len(rows) == corpus_size and len(rows) < _K:
        raise QuerySkippedError(f"Q5 requires at least {_K} vectors for recall@{_K}; found {corpus_size}")
    if len(rows) != _K:
        raise ValueError("Q5 requires ten distinct integer IDs and valid cosine similarities")
    return [row[0] for row in rows]


@dataclass(frozen=True)
class AnnProbe:
    sql: str
    reference: list[int]
    pgvector_version: str | None = None

    def score(self, rows: Sequence[Sequence[Any]]) -> float:
        return recall_at_k(self.reference, _neighbor_ids(rows), _K)


def ann_metrics(samples: list[tuple[float, float]], *, pgvector_version: str | None = None) -> dict[str, Any] | None:
    if not samples:
        return None
    seconds = [duration for duration, _ in samples]
    if any(not math.isfinite(t) or t <= 0 for t in seconds):
        raise ValueError("Q5 requires a positive measured latency")
    evidence = (
        {
            "backend": "postgresql",
            "operator": "Index Scan",
            "index_method": "hnsw",
            "index_opclass": "vector_cosine_ops",
            "extension_version": pgvector_version,
        }
        if pgvector_version is not None
        else {"operator": "HNSW_INDEX_SCAN"}
    )
    return {
        "query_id": "Q5",
        "probe_id": QUERIES["Q5"].probe_id,
        **evidence,
        "measurements": len(samples),
        "recall_at_10": sum(recall for _, recall in samples) / len(samples),
        "queries_per_second": queries_per_second(len(seconds), sum(seconds)),
        "latency_ms": {key: value * 1000 for key, value in latency_percentiles(seconds).items()},
    }


def load_vss(connection: Any) -> None:
    available = connection.execute(
        "SELECT installed OR loaded FROM duckdb_extensions() WHERE extension_name = 'vss'"
    ).fetchone()
    if not available or not available[0]:
        raise QuerySkippedError("Q5 requires DuckDB VSS. Run INSTALL vss in DuckDB before the benchmark.")
    connection.execute("LOAD vss")
    if connection.execute("SELECT getvariable('benchbox_vector_probe') IS NOT NULL").fetchone()[0]:
        raise ValueError("DuckDB variable benchbox_vector_probe is already in use")


def verify_exact_scan(connection: Any, exact: str) -> None:
    if _uses_hnsw(json.loads(connection.execute("EXPLAIN (FORMAT JSON) " + exact).fetchone()[1])):
        raise ValueError("Q5 reference must be an exact search without HNSW")


def select_probe(connection: Any, candidate: str, probe_id: int) -> None:
    connection.execute(
        "SET VARIABLE benchbox_vector_probe = (SELECT query_vector FROM vector_queries WHERE query_id = ?)",
        [probe_id],
    )
    plan = connection.execute("EXPLAIN (FORMAT JSON) " + candidate).fetchone()[1]
    if not _uses_hnsw(json.loads(plan)):
        raise QuerySkippedError("Q5 skipped: DuckDB did not select an HNSW_INDEX_SCAN")


@contextmanager
def ann_index(connection: Any) -> Iterator[tuple[float, float]]:
    start = mono_time()
    connection.execute("CREATE TEMP TABLE benchbox_vector_ann AS SELECT id, embedding FROM vectors")
    try:
        copy_seconds = elapsed_seconds(start)
        start = mono_time()
        connection.execute(
            "CREATE INDEX benchbox_vector_hnsw ON temp.main.benchbox_vector_ann USING HNSW (embedding) "
            "WITH (metric = 'cosine')"
        )
        yield copy_seconds, elapsed_seconds(start)
    finally:
        connection.execute("RESET VARIABLE benchbox_vector_probe")
        connection.execute("DROP TABLE temp.main.benchbox_vector_ann")


def reference_ids(connection: Any, rows: Sequence[Sequence[Any]]) -> list[int]:
    count = connection.execute("SELECT count(*) FROM vectors").fetchone()[0] if len(rows) < _K else None
    return _neighbor_ids(rows, corpus_size=count)


@contextmanager
def prepare_ann(connection: Any, candidate: str, exact: str) -> Iterator[AnnProbe]:
    load_vss(connection)
    verify_exact_scan(connection, exact)
    reference = reference_ids(connection, connection.execute(exact).fetchall())
    with ann_index(connection):
        select_probe(connection, candidate, QUERIES["Q5"].probe_id)
        yield AnnProbe(candidate, reference)
