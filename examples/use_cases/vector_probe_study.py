from __future__ import annotations

import argparse
import json
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from statistics import fmean
from tempfile import TemporaryDirectory
from typing import Any, Literal, Self

import duckdb
from pydantic import BaseModel, ConfigDict, Field, PositiveFloat, PositiveInt, model_validator

from benchbox.core.query_catalog_base import QuerySkippedError
from benchbox.core.results.metrics import percentile_ms
from benchbox.core.vector_search.ann import (
    AnnProbe,
    ann_index,
    load_vss,
    reference_ids,
    select_probe,
    verify_exact_scan,
)
from benchbox.core.vector_search.benchmark import VectorSearchBenchmark
from benchbox.core.vector_search.generator import NUM_QUERY_VECTORS, VECTOR_SEED
from benchbox.core.vector_search.metrics import queries_per_second
from benchbox.core.vector_search.queries import exact_cosine_query
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, load_manifest


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Plan(Record):
    probes: int = Field(ge=1, le=NUM_QUERY_VECTORS)
    passes: int = Field(ge=1, le=10)
    seed: int
    dimensions: Literal[64, 128, 384, 768, 1536]
    scale: float = Field(ge=0.001, le=0.05)

    def orders(self) -> list[list[int]]:
        def order(ids: range | list[int], index: int) -> list[int]:
            return sorted(ids, key=lambda i: sha256(f"{self.seed}:{index}:{i}".encode()).digest())

        cohort = [1] if self.probes == 1 else order(range(1, NUM_QUERY_VECTORS + 1), 0)[: self.probes]
        return [cohort, *(order(cohort, i) for i in range(1, self.passes))]


class Measurement(Record):
    operator: Literal["HNSW_INDEX_SCAN"]
    exact_ms: PositiveFloat
    indexed_ms: PositiveFloat
    recall_at_10: float = Field(ge=0, le=1)


class Attempt(Record):
    probe: PositiveInt
    status: Literal["success", "skipped", "failed"]
    measurement: Measurement | None = None
    reason: str | None = None

    @model_validator(mode="after")
    def check_status(self) -> Self:
        success = self.status == "success"
        if success != (self.measurement is not None) or success == bool(self.reason):
            raise ValueError("Only successful attempts carry measurements; other attempts require a reason")
        return self


class Study(Record):
    kind: Literal["vector-probes-v1"]
    plan: Plan
    protocol: Literal["paired-exact-then-hnsw-one-connection"]
    data_seed: int
    data_identity: str = Field(min_length=1)
    sql_identity: str = Field(min_length=1)
    vectors: PositiveInt
    source_bytes: PositiveInt
    benchbox_version: str
    duckdb_version: str
    datagen_version: str
    vss_version: str | None
    threads: PositiveInt
    copy_ms: PositiveFloat | None
    build_ms: PositiveFloat | None
    passes: list[list[Attempt]]
    skipped: str | None

    @model_validator(mode="after")
    def check_plan(self) -> Self:
        if self.skipped:
            if self.passes or self.copy_ms is not None or self.build_ms is not None:
                raise ValueError("Skipped study cannot carry timings")
        elif (
            self.copy_ms is None
            or self.build_ms is None
            or [[a.probe for a in batch] for batch in self.passes] != self.plan.orders()
        ):
            raise ValueError("Expected measured setup and the scheduled probes in order")
        return self

    def require_match(self, other: Study) -> None:
        for study in (self, other):
            if study.skipped or any(a.status != "success" for batch in study.passes for a in batch):
                raise ValueError("Incomplete studies cannot be compared")
        observed = {"passes", "copy_ms", "build_ms"}
        if self.model_dump(exclude=observed) != other.model_dump(exclude=observed):
            raise ValueError("Study workloads or environments differ")

    def summary(self) -> dict[str, Any]:
        cohort = self.plan.orders()[0]
        attempts = [a for batch in self.passes for a in batch]
        by_probe: dict[int, list[Measurement]] = {i: [] for i in cohort}
        for attempt in attempts:
            if attempt.measurement is not None:
                by_probe[attempt.probe].append(attempt.measurement)
        first = [a.measurement for a in self.passes[0] if a.measurement] if self.passes else []
        repeats = [a.measurement for batch in self.passes[1:] for a in batch if a.measurement]
        return {
            "requested": self.plan.probes * self.plan.passes,
            "attempts": len(attempts),
            "successes": len(first) + len(repeats),
            "missing_probes": [i for i, samples in by_probe.items() if len(samples) < self.plan.passes],
            "first_pass": summarize(first, distinct=True),
            "repeats": summarize(repeats),
            "per_probe": {i: summarize(samples) for i, samples in by_probe.items()},
        }


def summarize(samples: list[Measurement], *, distinct: bool = False) -> dict[str, Any] | None:
    if not samples:
        return None
    times = [s.indexed_ms for s in samples]
    return {
        "measurements": len(times),
        "recall_at_10": fmean(s.recall_at_10 for s in samples),
        "mean_exact_ms": fmean(s.exact_ms for s in samples),
        "mean_indexed_ms": fmean(times),
        "serial_qps": queries_per_second(len(times), sum(times) / 1000),
        "p50_ms": percentile_ms(times, 0.5),
        "p95_ms": percentile_ms(times, 0.95) if distinct and len(times) >= 20 else None,
        "p99_ms": percentile_ms(times, 0.99) if distinct and len(times) >= 100 else None,
    }


def timed_lookup(conn: duckdb.DuckDBPyConnection, sql: str) -> tuple[list[tuple], float]:
    start = mono_time()
    rows = conn.execute(sql).fetchall()
    return rows, elapsed_seconds(start) * 1000


def measure(conn: duckdb.DuckDBPyConnection, candidate: str, probe: int) -> Attempt:
    exact = exact_cosine_query(probe)
    try:
        verify_exact_scan(conn, exact)
        select_probe(conn, candidate, probe)
        reference, exact_ms = timed_lookup(conn, exact)
        scorer = AnnProbe(candidate, reference_ids(conn, reference))
        rows, indexed_ms = timed_lookup(conn, candidate)
        measurement = Measurement(
            operator="HNSW_INDEX_SCAN", exact_ms=exact_ms, indexed_ms=indexed_ms, recall_at_10=scorer.score(rows)
        )
    except QuerySkippedError as exc:
        return Attempt(probe=probe, status="skipped", reason=str(exc))
    except (ValueError, duckdb.Error) as exc:
        return Attempt(probe=probe, status="failed", reason=str(exc))
    return Attempt(probe=probe, status="success", measurement=measurement)


def run_study(plan: Plan) -> Study:
    with TemporaryDirectory(prefix="vector-probes-") as directory, duckdb.connect(config={"threads": 1}) as conn:
        root = Path(directory)
        benchmark = VectorSearchBenchmark(scale_factor=plan.scale, dimensions=plan.dimensions, output_dir=root)
        paths = benchmark.generate_data()
        manifest = load_manifest(root / MANIFEST_FILENAME)
        adapter = DuckDBAdapter()
        adapter.create_schema(benchmark, conn)
        adapter.load_data(benchmark, conn, root)
        ids = conn.execute("SELECT query_id FROM vector_queries ORDER BY query_id").fetchall()
        if [row[0] for row in ids] != list(range(1, NUM_QUERY_VECTORS + 1)):
            raise ValueError("Expected each generated query ID exactly once")
        candidate = benchmark.get_query("Q5", dialect="duckdb")
        batches = []
        skipped = None
        copy_ms = build_ms = None
        try:
            load_vss(conn)
            with ann_index(conn) as (copy, build):
                copy_ms, build_ms = copy * 1000, build * 1000
                batches = [[measure(conn, candidate, probe) for probe in order] for order in plan.orders()]
        except QuerySkippedError as exc:
            skipped = str(exc)
        return Study(
            kind="vector-probes-v1",
            protocol="paired-exact-then-hnsw-one-connection",
            plan=plan,
            data_seed=VECTOR_SEED,
            data_identity=manifest["data_generation_identity_hash"],
            sql_identity=sha256((exact_cosine_query(1) + candidate).encode()).hexdigest(),
            vectors=conn.execute("SELECT count(*) FROM vectors").fetchall()[0][0],
            source_bytes=sum(Path(path).stat().st_size for path in paths.values()),
            benchbox_version=version("benchbox"),
            duckdb_version=duckdb.__version__,
            datagen_version=version("benchbox-datagen"),
            vss_version=conn.execute(
                "SELECT extension_version FROM duckdb_extensions() WHERE extension_name='vss'"
            ).fetchall()[0][0],
            threads=conn.execute("SELECT current_setting('threads')").fetchall()[0][0],
            copy_ms=copy_ms,
            build_ms=build_ms,
            passes=batches,
            skipped=skipped,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Measure matched exact and HNSW lookups on one DuckDB connection")
    parser.add_argument("output", type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--probes", type=int, default=10)
    parser.add_argument("--passes", type=int, default=2)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--dimensions", type=int, default=64)
    parser.add_argument("--scale", type=float, default=0.01)
    args = parser.parse_args()
    plan = Plan(**{key: getattr(args, key) for key in Plan.model_fields})
    if args.output.exists():
        parser.error("Choose a new output path")
    study = run_study(plan)
    with args.output.open("x", encoding="utf-8") as output:
        output.write(study.model_dump_json(indent=2))
    if args.baseline:
        baseline = Study.model_validate_json(args.baseline.read_bytes())
        baseline.require_match(study)
        print("Baseline:", json.dumps(baseline.summary(), indent=2))
    print(study.skipped or json.dumps(study.summary(), indent=2))
    if any(a.status == "failed" for batch in study.passes for a in batch):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
