from __future__ import annotations

import argparse
import json
import os
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from statistics import fmean
from tempfile import TemporaryDirectory
from typing import Any, Literal, Self

import duckdb
from pydantic import PositiveFloat, PositiveInt, model_validator

from benchbox.core.results.metrics import percentile_ms
from benchbox.core.vector_search.ann import AnnProbe, ann_index, load_vss, select_probe, verify_exact_scan
from benchbox.core.vector_search.benchmark import VectorSearchBenchmark
from benchbox.core.vector_search.oracle import exact_neighbors
from benchbox.core.vector_search.pgvector import (
    pgvector_index,
    pgvector_version,
    verify_pgvector_reference,
    verify_pgvector_scan,
)
from benchbox.core.vector_search.queries import exact_cosine_query, pgvector_candidate
from benchbox.core.vector_search.workload import QUERIES
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.platforms.postgresql import PostgreSQLAdapter
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, load_manifest
from examples.use_cases.vector_probe_study import Plan, Record


class Lookup(Record):
    probe: PositiveInt
    exact_ids: list[int]
    candidate_ids: list[int]
    exact_ms: PositiveFloat
    indexed_ms: PositiveFloat

    @model_validator(mode="after")
    def validate_neighbors(self) -> Self:
        for ids in (self.exact_ids, self.candidate_ids):
            if len(ids) != 10 or len(set(ids)) != 10:
                raise ValueError("Expected ten distinct neighbors")
        return self

    @property
    def recall(self) -> float:
        return len(set(self.exact_ids).intersection(self.candidate_ids)) / 10


class EngineRun(Record):
    backend: Literal["duckdb", "postgresql"]
    engine_version: str
    extension_version: str
    operator: Literal["HNSW_INDEX_SCAN", "Index Scan"]
    sql_digest: str
    copy_ms: PositiveFloat
    build_ms: PositiveFloat
    passes: list[list[Lookup]]

    def summary(self) -> dict[str, Any]:
        def summarize(rows: list[Lookup], first: bool) -> dict[str, float | None]:
            times = [row.indexed_ms for row in rows]
            return {
                "samples": len(rows),
                "recall_at_10": fmean(row.recall for row in rows),
                "mean_exact_ms": fmean(row.exact_ms for row in rows),
                "serial_qps": 1000 * len(rows) / sum(times),
                "p50_ms": percentile_ms(times, 0.5),
                "p95_ms": percentile_ms(times, 0.95) if first and len(times) >= 20 else None,
                "p99_ms": percentile_ms(times, 0.99) if first and len(times) >= 100 else None,
            }

        return {
            "first_pass": summarize(self.passes[0], True),
            "repeats": summarize([row for batch in self.passes[1:] for row in batch], False),
        }


class Comparison(Record):
    kind: Literal["matched-vector-probes-v1"] = "matched-vector-probes-v1"
    protocol: Literal["one-session-exact-then-hnsw-through-fetch"] = "one-session-exact-then-hnsw-through-fetch"
    plan: Plan
    data_identity: str
    datagen_version: str
    benchbox_version: str
    vectors: PositiveInt
    duckdb: EngineRun
    postgresql: EngineRun

    @model_validator(mode="after")
    def check_coverage(self) -> Self:
        if self.plan.passes < 2:
            raise ValueError("Report the first pass and at least one repeat separately")
        truth: dict[int, set[int]] = {}
        for name, engine, operator in (
            ("duckdb", self.duckdb, "HNSW_INDEX_SCAN"),
            ("postgresql", self.postgresql, "Index Scan"),
        ):
            if (engine.backend, engine.operator) != (name, operator):
                raise ValueError("Evidence does not match the backend")
            if [[row.probe for row in batch] for batch in engine.passes] != self.plan.orders():
                raise ValueError("Incomplete or mismatched probe schedule")
            for batch in engine.passes:
                for row in batch:
                    ids = set(row.exact_ids)
                    if truth.setdefault(row.probe, ids) != ids:
                        raise ValueError("Different reference neighbors for the same probe")
        return self


def _timed(connection: Any, sql: str) -> tuple[list[tuple], float]:
    start = mono_time()
    rows = connection.execute(sql).fetchall()
    return rows, elapsed_seconds(start) * 1000


def _run(
    connection: Any,
    plan: Plan,
    benchmark: VectorSearchBenchmark,
    vectors: list[tuple],
    probes: dict[int, list[float]],
    *,
    postgres: bool,
) -> EngineRun:
    backend: Literal["postgresql", "duckdb"] = "postgresql" if postgres else "duckdb"
    if postgres:
        engine = connection.execute("SHOW server_version").fetchone()[0]
        extension = pgvector_version(connection)
    else:
        load_vss(connection)
        engine = duckdb.__version__
        extension = connection.execute(
            "SELECT extension_version FROM duckdb_extensions() WHERE extension_name='vss'"
        ).fetchone()[0]
    candidate_sql = benchmark.get_query("Q5", dialect=backend)
    digest = sha256()
    batches = []
    with pgvector_index(connection) if postgres else ann_index(connection) as (copy, build):
        for order in plan.orders():
            batch = []
            for probe in order:
                exact = exact_cosine_query(probe, dialect=backend)
                candidate = pgvector_candidate(probe) if postgres else candidate_sql
                digest.update(json.dumps([exact, candidate]).encode())
                if postgres:
                    verify_pgvector_reference(connection, exact)
                    verify_pgvector_scan(connection, candidate)
                else:
                    verify_exact_scan(connection, exact)
                    select_probe(connection, candidate, probe)
                reference, exact_ms = _timed(connection, exact)
                rows, indexed_ms = _timed(connection, candidate)
                truth = exact_neighbors(QUERIES["Q1"], vectors, probes[probe])
                truth.verify(reference)
                exact_ids = truth.unambiguous_ids()
                AnnProbe(candidate, exact_ids).score(rows)
                batch.append(
                    Lookup(
                        probe=probe,
                        exact_ids=exact_ids,
                        candidate_ids=[r[0] for r in rows],
                        exact_ms=exact_ms,
                        indexed_ms=indexed_ms,
                    )
                )
            batches.append(batch)
    return EngineRun(
        backend=backend,
        engine_version=engine,
        extension_version=extension,
        operator="Index Scan" if postgres else "HNSW_INDEX_SCAN",
        sql_digest=digest.hexdigest(),
        copy_ms=copy * 1000,
        build_ms=build * 1000,
        passes=batches,
    )


def run(plan: Plan) -> Comparison:
    import psycopg

    with (
        TemporaryDirectory() as directory,
        duckdb.connect(config={"threads": 1}) as db,
        psycopg.connect(os.environ["BENCHBOX_POSTGRES_DSN"]) as pg,
    ):
        root = Path(directory)
        benchmark = VectorSearchBenchmark(
            scale_factor=plan.scale, dimensions=plan.dimensions, output_dir=root, compression_enabled=False
        )
        benchmark.generate_data()
        manifest = load_manifest(root / MANIFEST_FILENAME)
        adapter = DuckDBAdapter()
        adapter.create_schema(benchmark, db)
        adapter.load_data(benchmark, db, root)
        vectors = db.execute("SELECT id, embedding, category FROM vectors ORDER BY id").fetchall()
        probes = dict(db.execute("SELECT query_id, query_vector FROM vector_queries").fetchall())
        pgvector_version(pg)
        pg.execute("SET max_parallel_workers_per_gather = 0")
        pg.execute("SET max_parallel_maintenance_workers = 0")
        pg.execute("SET search_path TO pg_temp, public")
        from psycopg import sql

        width = sql.Literal(plan.dimensions)
        pg.execute(
            sql.SQL(
                "CREATE TEMP TABLE vectors (id bigint PRIMARY KEY, embedding vector({}), category text, doc_id text)"
            ).format(width)
        )
        pg.execute(
            sql.SQL("CREATE TEMP TABLE vector_queries (query_id integer PRIMARY KEY, query_vector vector({}))").format(
                width
            )
        )
        stats, _, _ = PostgreSQLAdapter(schema="pg_temp").load_data(benchmark, pg, root)
        if stats != {"vectors": len(vectors), "vector_queries": len(probes)}:
            raise ValueError("PostgreSQL did not load the complete corpus and probe set")
        for table, expected in (
            ("SELECT id, embedding::real[], category FROM vectors ORDER BY id", vectors),
            ("SELECT query_id, query_vector::real[] FROM vector_queries ORDER BY query_id", sorted(probes.items())),
        ):
            for actual, source in zip(pg.execute(table, binary=True), expected, strict=True):
                if actual[0] != source[0] or actual[2:] != source[2:]:
                    raise ValueError(f"Loaded ID or category differs at {source[0]}")
                for idx, (a, b) in enumerate(zip(actual[1], source[1], strict=True)):
                    if a != b:
                        raise ValueError(f"Float32 input mismatch at ID {source[0]}, component {idx}: {a} != {b}")
        return Comparison(
            plan=plan,
            data_identity=manifest["data_generation_identity_hash"],
            datagen_version=version("benchbox-datagen"),
            benchbox_version=version("benchbox"),
            vectors=len(vectors),
            duckdb=_run(db, plan, benchmark, vectors, probes, postgres=False),
            postgresql=_run(pg, plan, benchmark, vectors, probes, postgres=True),
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare complete paired DuckDB and pgvector HNSW probe cohorts")
    parser.add_argument("output", type=Path)
    parser.add_argument("--probes", type=int, choices=(1, 20, 100), required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Choose a new output path")
    report = run(Plan(probes=args.probes, passes=2, seed=42, dimensions=64, scale=0.001))
    with args.output.open("x", encoding="utf-8") as stream:
        stream.write(report.model_dump_json(indent=2))
    restored = Comparison.model_validate_json(args.output.read_bytes())
    for engine in (restored.duckdb, restored.postgresql):
        print(engine.backend, engine.engine_version, engine.extension_version, json.dumps(engine.summary()))


if __name__ == "__main__":
    main()
