from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from benchbox.core.query_catalog_base import QuerySkippedError
from benchbox.core.results.vector_search_evidence import LATENCY_MIN_SAMPLES, RECALL_PROBES
from benchbox.core.tuning.applied_ledger import PHASE_POST_LOAD, PHASE_SESSION
from benchbox.core.vector_search.metrics import (
    latency_percentiles,
    queries_per_second,
    recall_at_k,
    validate_search_result,
)
from benchbox.core.vector_search.queries import exact_cosine_query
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
    copy_seconds: float = 0.0
    build_seconds: float = 0.0
    probe_recalls: Callable[[], list[float]] = list

    def score(self, rows: Sequence[Sequence[Any]]) -> float:
        return recall_at_k(self.reference, _neighbor_ids(rows), _K)


@dataclass(frozen=True)
class HnswTuning:
    settings: Mapping[str, int] = field(default_factory=dict)
    record: Callable[[str, str], None] = lambda _statement, _phase: None
    readback: Callable[[dict[str, int]], None] | None = None

    @property
    def ef_search(self) -> int | None:
        return self.settings.get("ef_search")

    def build_options(self, engine_names: Mapping[str, str]) -> list[str]:
        return [f"{engine_names[name]} = {value}" for name, value in self.settings.items() if name in engine_names]

    def require(self, reported: Mapping[str, str | None], *, default_search: int | None = None) -> None:
        for name, value in self.settings.items():
            if reported.get(name) != str(value):
                raise ValueError(f"Q5 requested HNSW {name}={value}, but the engine reports {reported.get(name)}")
        if self.ef_search is None and reported["ef_search"] != (
            None if default_search is None else str(default_search)
        ):
            raise ValueError(f"Q5 expected default HNSW search effort, but the engine reports {reported['ef_search']}")
        if self.readback and self.settings:
            self.readback({name: int(value) for name, value in reported.items() if name in self.settings and value})


UNTUNED = HnswTuning()
_DUCKDB_BUILD_OPTIONS = {"ef_construction": "ef_construction", "m": "M"}


def score_probes(connection: Any, select: Callable[[int], tuple[str, str]]) -> list[float]:
    recalls = []
    for probe_id in range(1, RECALL_PROBES + 1):
        exact, candidate = select(probe_id)
        reference = reference_ids(connection, connection.execute(exact).fetchall())
        recalls.append(AnnProbe(candidate, reference).score(connection.execute(candidate).fetchall()))
    return recalls


def ann_metrics(seconds: list[float], probe: AnnProbe) -> dict[str, Any]:
    if not seconds or any(not math.isfinite(t) or t <= 0 for t in seconds):
        raise ValueError("Q5 requires a positive measured latency")
    recalls = probe.probe_recalls()
    if not recalls:
        raise ValueError("Q5 requires recall from at least one probe")
    evidence = (
        {
            "backend": "postgresql",
            "operator": "Index Scan",
            "index_method": "hnsw",
            "index_opclass": "vector_cosine_ops",
            "extension_version": probe.pgvector_version,
        }
        if probe.pgvector_version is not None
        else {"operator": "HNSW_INDEX_SCAN"}
    )
    return {
        "query_id": "Q5",
        "probe_id": QUERIES["Q5"].probe_id,
        **evidence,
        "measurements": len(seconds),
        "recall_probes": len(recalls),
        "recall_at_10": math.fsum(recalls) / len(recalls),
        "min_recall_at_10": min(recalls),
        "table_copy_ms": probe.copy_seconds * 1000,
        "index_build_ms": probe.build_seconds * 1000,
        "queries_per_second": queries_per_second(len(seconds), sum(seconds)),
        "latency_ms": {
            key: value * 1000
            for key, value in latency_percentiles(seconds).items()
            if len(seconds) >= LATENCY_MIN_SAMPLES[key]
        },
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


def _duckdb_search(connection: Any) -> str | None:
    return connection.execute("SELECT value FROM duckdb_settings() WHERE name = 'hnsw_ef_search'").fetchone()[0]


def verify_duckdb_settings(connection: Any, tuning: HnswTuning) -> None:
    reported = {"ef_search": _duckdb_search(connection)}
    if _DUCKDB_BUILD_OPTIONS.keys() & tuning.settings.keys():
        ddl = connection.execute(
            "SELECT sql FROM duckdb_indexes() WHERE index_name = 'benchbox_vector_hnsw' AND database_name = 'temp'"
        ).fetchone()[0]
        for name, option in _DUCKDB_BUILD_OPTIONS.items():
            match = re.search(rf"\b{option}\s*=\s*(\d+)", ddl)
            reported[name] = match and match[1]
    tuning.require(reported)


@contextmanager
def ann_index(connection: Any, tuning: HnswTuning = UNTUNED) -> Iterator[tuple[float, float]]:
    build_options = tuning.build_options(_DUCKDB_BUILD_OPTIONS)
    options = ", ".join(["metric = 'cosine'", *build_options])
    create_index = (
        f"CREATE INDEX benchbox_vector_hnsw ON temp.main.benchbox_vector_ann USING HNSW (embedding) WITH ({options})"
    )
    previous = _duckdb_search(connection)
    start = mono_time()
    connection.execute("CREATE TEMP TABLE benchbox_vector_ann AS SELECT id, embedding FROM vectors")
    try:
        copy_seconds = elapsed_seconds(start)
        start = mono_time()
        connection.execute(create_index)
        build_seconds = elapsed_seconds(start)
        if build_options:
            tuning.record(create_index, PHASE_POST_LOAD)
        if tuning.ef_search is not None:
            set_ef_search = f"SET hnsw_ef_search = {tuning.ef_search}"
            connection.execute(set_ef_search)
            tuning.record(set_ef_search, PHASE_SESSION)
        elif previous is not None:
            connection.execute("RESET hnsw_ef_search")
        verify_duckdb_settings(connection, tuning)
        yield copy_seconds, build_seconds
    finally:
        if previous is not None:
            connection.execute(f"SET hnsw_ef_search = {int(previous)}")
        elif tuning.ef_search is not None:
            connection.execute("RESET hnsw_ef_search")
        connection.execute("RESET VARIABLE benchbox_vector_probe")
        connection.execute("DROP TABLE temp.main.benchbox_vector_ann")


def reference_ids(connection: Any, rows: Sequence[Sequence[Any]]) -> list[int]:
    count = connection.execute("SELECT count(*) FROM vectors").fetchone()[0] if len(rows) < _K else None
    return _neighbor_ids(rows, corpus_size=count)


@contextmanager
def prepare_ann(connection: Any, candidate: str, exact: str, tuning: HnswTuning = UNTUNED) -> Iterator[AnnProbe]:
    load_vss(connection)
    verify_exact_scan(connection, exact)
    reference = reference_ids(connection, connection.execute(exact).fetchall())

    def select(probe_id: int) -> tuple[str, str]:
        query = exact_cosine_query(probe_id)
        verify_exact_scan(connection, query)
        select_probe(connection, candidate, probe_id)
        return query, candidate

    def probe_recalls() -> list[float]:
        verify_duckdb_settings(connection, tuning)
        return score_probes(connection, select)

    with ann_index(connection, tuning) as (copy_seconds, build_seconds):
        select_probe(connection, candidate, QUERIES["Q5"].probe_id)
        yield AnnProbe(
            candidate,
            reference,
            copy_seconds=copy_seconds,
            build_seconds=build_seconds,
            probe_recalls=probe_recalls,
        )
