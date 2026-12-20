from __future__ import annotations

import argparse
import gzip
import json
import math
import os
import struct
from collections.abc import Sequence
from dataclasses import dataclass, replace
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from statistics import fmean
from typing import Any, Literal, Self

import duckdb
from pydantic import ConfigDict, Field, PositiveFloat, PositiveInt, model_validator

from benchbox.core.query_catalog_base import QuerySkippedError
from benchbox.core.vector_search.ann import AnnProbe, ann_index, load_vss, select_probe, verify_exact_scan
from benchbox.core.vector_search.metrics import recall_at_k
from benchbox.core.vector_search.oracle import ExactNeighbors, exact_neighbors
from benchbox.core.vector_search.queries import VectorSearchQueryManager, exact_cosine_query
from benchbox.core.vector_search.workload import QUERIES
from examples.use_cases.vector_probe_study import (
    Attempt as ProbeAttempt,
    Measurement as ProbeMeasurement,
    Record,
    summarize,
    timed_lookup,
)

K = QUERIES["Q5"].k
SHA256 = r"^[0-9a-f]{64}$"


class Frozen(Record):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, frozen=True)


class CorpusError(ValueError):
    pass


class Spec(Frozen):
    source_id: str = Field(min_length=1)
    format: Literal["word2vec-text-gzip"]
    sha256: str = Field(pattern=SHA256)
    rows: PositiveInt
    dimensions: PositiveInt
    corpus_rows: PositiveInt
    probes: PositiveInt

    @model_validator(mode="after")
    def check_sizes(self) -> Self:
        if self.corpus_rows + self.probes > self.rows or self.corpus_rows < K:
            raise ValueError("Corpus and probe rows must fit in the source and cover recall@10")
        return self


APPROVED = Spec(
    source_id="gensim-data/glove-wiki-gigaword-50",
    format="word2vec-text-gzip",
    sha256="5c55f98957aa9fed8d2ac5fb1dcff57af3b23c5a3ee7af3f7945f8d49198eb24",
    rows=400000,
    dimensions=50,
    corpus_rows=2000,
    probes=20,
)


class Preprocessing(Frozen):
    version: Literal["glove-float32-cosine-v1"]
    numeric: Literal["float32"]
    normalization: Literal["none"]
    metric: Literal["cosine"]
    tokens: Literal["discarded"]
    ids: Literal["file-row-ordinal"]


PREPROCESSING = Preprocessing(
    version="glove-float32-cosine-v1",
    numeric="float32",
    normalization="none",
    metric="cosine",
    tokens="discarded",
    ids="file-row-ordinal",
)


class Split(Frozen):
    rule: Literal["first-rows-corpus-next-distinct-probes-v1"]
    corpus_rows: PositiveInt
    probe_rows: tuple[PositiveInt, ...] = Field(min_length=1)
    skipped_duplicate_rows: tuple[PositiveInt, ...]
    corpus_sha256: str = Field(pattern=SHA256)
    probe_sha256: str = Field(pattern=SHA256)

    @model_validator(mode="after")
    def check_disjoint(self) -> Self:
        scanned = (*self.probe_rows, *self.skipped_duplicate_rows)
        expected = range(self.corpus_rows + 1, self.probe_rows[-1] + 1)
        if (
            list(self.probe_rows) != sorted(set(self.probe_rows))
            or list(self.skipped_duplicate_rows) != sorted(set(self.skipped_duplicate_rows))
            or sorted(scanned) != list(expected)
        ):
            raise ValueError("Probe rows must follow the corpus without overlap or gaps")
        return self


class Validation(Frozen):
    archive_sha256_verified: Literal[True]
    rows_validated: PositiveInt
    oracle: Literal["double-precision-cosine-v1"]
    oracle_tolerance: float = Field(gt=0)


class Plan(Record):
    passes: int = Field(ge=1, le=10)
    seed: int

    def orders(self, probes: int) -> list[list[int]]:
        cohort = list(range(1, probes + 1))
        return [
            cohort,
            *(
                sorted(cohort, key=lambda i, p=p: sha256(f"{self.seed}:{p}:{i}".encode()).digest())
                for p in range(1, self.passes)
            ),
        ]


class Measurement(ProbeMeasurement):
    exact_recall_at_10: float = Field(ge=1.0, le=1.0)


class Attempt(ProbeAttempt):
    measurement: Measurement | None = None


class Study(Record):
    kind: Literal["vector-corpus-v1"]
    protocol: Literal["paired-exact-then-hnsw-one-connection"]
    spec: Spec
    preprocessing: Preprocessing
    split: Split
    validation: Validation
    plan: Plan
    sql_identity: str = Field(pattern=SHA256)
    archive_bytes: PositiveInt
    benchbox_version: str
    duckdb_version: str
    vss_version: str | None
    threads: PositiveInt
    copy_ms: PositiveFloat | None
    build_ms: PositiveFloat | None
    passes: list[list[Attempt]]
    skipped: str | None

    @model_validator(mode="after")
    def check_consistency(self) -> Self:
        if (
            self.split.corpus_rows != self.spec.corpus_rows
            or len(self.split.probe_rows) != self.spec.probes
            or self.validation.rows_validated != self.spec.rows
        ):
            raise ValueError("Split and validation must match the source specification")
        if self.skipped:
            if self.passes or self.copy_ms is not None or self.build_ms is not None:
                raise ValueError("Skipped study cannot carry timings")
        elif (
            self.copy_ms is None
            or self.build_ms is None
            or [[a.probe for a in batch] for batch in self.passes] != self.plan.orders(self.spec.probes)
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
        cohort = self.plan.orders(self.spec.probes)[0]
        attempts = [a for batch in self.passes for a in batch]
        by_probe: dict[int, list[Measurement]] = {i: [] for i in cohort}
        for attempt in attempts:
            if attempt.measurement is not None:
                by_probe[attempt.probe].append(attempt.measurement)
        first = [a.measurement for a in self.passes[0] if a.measurement] if self.passes else []
        repeats = [a.measurement for batch in self.passes[1:] for a in batch if a.measurement]
        return {
            "requested": self.spec.probes * self.plan.passes,
            "attempts": len(attempts),
            "successes": len(first) + len(repeats),
            "missing_probes": [i for i, samples in by_probe.items() if len(samples) < self.plan.passes],
            "first_pass": measured(first, distinct=True),
            "repeats": measured(repeats),
            "per_probe": {i: measured(samples) for i, samples in by_probe.items()},
        }


def measured(samples: list[Measurement], *, distinct: bool = False) -> dict[str, Any] | None:
    result = summarize(samples, distinct=distinct)
    if result is not None:
        result["exact_recall_at_10"] = fmean(s.exact_recall_at_10 for s in samples)
    return result


@dataclass(frozen=True)
class Corpus:
    vectors: list[list[float]]
    probes: list[list[float]]
    split: Split
    archive_bytes: int


def file_digest(path: Path) -> tuple[str, int]:
    digest, size = sha256(), 0
    with path.open("rb") as stream:
        while block := stream.read(1 << 20):
            digest.update(block)
            size += len(block)
    return digest.hexdigest(), size


def parse_row(line: bytes, ordinal: int, dimensions: int) -> tuple[bytes, list[float]]:
    parts = line.rstrip(b"\n").rsplit(b" ", dimensions)
    if len(parts) != dimensions + 1 or not parts[0]:
        raise CorpusError(f"Malformed row {ordinal}")
    try:
        values = [float(part) for part in parts[1:]]
    except ValueError:
        raise CorpusError(f"Malformed row {ordinal}") from None
    if not all(map(math.isfinite, values)):
        raise CorpusError(f"Nonfinite value in row {ordinal}")
    return parts[0], values


def to_float32(values: list[float], ordinal: int) -> tuple[bytes, list[float]]:
    try:
        packed = struct.pack(f"<{len(values)}f", *values)
    except OverflowError:
        raise CorpusError(f"Value outside float32 range in row {ordinal}") from None
    native = list(struct.unpack(f"<{len(values)}f", packed))
    if not math.hypot(*native):
        raise CorpusError(f"Zero-norm vector in row {ordinal}")
    return packed, native


def load_corpus(archive: Path, spec: Spec) -> Corpus:
    digest, size = file_digest(archive)
    if digest != spec.sha256:
        raise CorpusError("Archive SHA-256 does not match the approved source")
    vectors: list[list[float]] = []
    probes: list[list[float]] = []
    skipped: list[int] = []
    probe_rows: list[int] = []
    seen_vectors: set[bytes] = set()
    seen_tokens: set[bytes] = set()
    corpus_hash, probe_hash = sha256(), sha256()
    count = 0
    try:
        with gzip.open(archive, "rb") as stream:
            if stream.readline().rstrip(b"\r\n") != f"{spec.rows} {spec.dimensions}".encode():
                raise CorpusError("Header does not match the approved row and dimension counts")
            for count, line in enumerate(stream, 1):
                token, values = parse_row(line, count, spec.dimensions)
                if len(probes) == spec.probes:
                    continue
                packed, native = to_float32(values, count)
                if token in seen_tokens:
                    raise CorpusError(f"Duplicate token in row {count}")
                seen_tokens.add(token)
                if count <= spec.corpus_rows:
                    if packed in seen_vectors:
                        raise CorpusError(f"Duplicate vector in corpus row {count}")
                    seen_vectors.add(packed)
                    corpus_hash.update(packed)
                    vectors.append(native)
                elif packed in seen_vectors:
                    skipped.append(count)
                else:
                    seen_vectors.add(packed)
                    probe_hash.update(packed)
                    probes.append(native)
                    probe_rows.append(count)
    except (EOFError, OSError, UnicodeError):
        raise CorpusError("Archive is not a readable gzip stream") from None
    if count != spec.rows:
        raise CorpusError("Row count does not match the approved header")
    if len(probes) != spec.probes:
        raise CorpusError("Source ended before enough distinct held-out probes were found")
    split = Split(
        rule="first-rows-corpus-next-distinct-probes-v1",
        corpus_rows=spec.corpus_rows,
        probe_rows=tuple(probe_rows),
        skipped_duplicate_rows=tuple(skipped),
        corpus_sha256=corpus_hash.hexdigest(),
        probe_sha256=probe_hash.hexdigest(),
    )
    return Corpus(vectors, probes, split, size)


def load_tables(conn: duckdb.DuckDBPyConnection, corpus: Corpus, dimensions: int) -> None:
    conn.execute(f"CREATE TABLE vectors (id BIGINT PRIMARY KEY, embedding REAL[{dimensions}] NOT NULL)")
    conn.execute(
        f"CREATE TABLE vector_queries (query_id INTEGER PRIMARY KEY, query_vector REAL[{dimensions}] NOT NULL)"
    )
    cast = f"?::REAL[{dimensions}]"
    conn.executemany(f"INSERT INTO vectors VALUES (?, {cast})", list(enumerate(corpus.vectors, 1)))
    conn.executemany(f"INSERT INTO vector_queries VALUES (?, {cast})", list(enumerate(corpus.probes, 1)))
    stored = conn.execute("SELECT embedding FROM vectors ORDER BY id").fetchall()
    queries = conn.execute("SELECT query_vector FROM vector_queries ORDER BY query_id").fetchall()
    if [list(r[0]) for r in stored] != corpus.vectors or [list(r[0]) for r in queries] != corpus.probes:
        raise CorpusError("DuckDB tables do not match the validated vectors")


def oracles(corpus: Corpus) -> dict[int, ExactNeighbors]:
    rows = [(i, vector, "") for i, vector in enumerate(corpus.vectors, 1)]
    return {
        i: exact_neighbors(replace(QUERIES["Q1"], probe_id=i), rows, probe) for i, probe in enumerate(corpus.probes, 1)
    }


def verify_scores(oracle: ExactNeighbors, rows: Sequence[Sequence[Any]]) -> None:
    for row_id, score in rows:
        if row_id not in oracle.scores or not math.isclose(
            float(score), oracle.scores[row_id], abs_tol=oracle.tolerance, rel_tol=oracle.tolerance
        ):
            raise ValueError(f"Indexed neighbor {row_id} disagrees with the oracle")


def measure(conn: duckdb.DuckDBPyConnection, candidate: str, probe: int, oracle: ExactNeighbors) -> Attempt:
    exact = exact_cosine_query(probe)
    try:
        expected = oracle.unambiguous_ids()
        verify_exact_scan(conn, exact)
        select_probe(conn, candidate, probe)
        reference, exact_ms = timed_lookup(conn, exact)
        oracle.verify(reference)
        exact_recall = recall_at_k(expected, [row[0] for row in reference], K)
        rows, indexed_ms = timed_lookup(conn, candidate)
        recall = AnnProbe(candidate, expected).score(rows)
        verify_scores(oracle, rows)
        measurement = Measurement(
            operator="HNSW_INDEX_SCAN",
            exact_ms=exact_ms,
            indexed_ms=indexed_ms,
            recall_at_10=recall,
            exact_recall_at_10=exact_recall,
        )
    except QuerySkippedError as exc:
        return Attempt(probe=probe, status="skipped", reason=str(exc))
    except (ValueError, duckdb.Error) as exc:
        return Attempt(probe=probe, status="failed", reason=str(exc))
    return Attempt(probe=probe, status="success", measurement=measurement)


def run_study(archive: Path, plan: Plan, spec: Spec = APPROVED) -> Study:
    corpus = load_corpus(archive, spec)
    expected = oracles(corpus)
    candidate = VectorSearchQueryManager().get_query("Q5", dialect="duckdb")
    config: dict[str, str | int] = {"threads": 1}
    if directory := os.environ.get("DUCKDB_EXTENSION_DIRECTORY"):
        config["extension_directory"] = directory
    with duckdb.connect(config=config) as conn:
        load_tables(conn, corpus, spec.dimensions)
        batches: list[list[Attempt]] = []
        skipped = copy_ms = build_ms = None
        try:
            load_vss(conn)
            with ann_index(conn) as (copy, build):
                copy_ms, build_ms = copy * 1000, build * 1000
                batches = [
                    [measure(conn, candidate, probe, expected[probe]) for probe in order]
                    for order in plan.orders(spec.probes)
                ]
        except QuerySkippedError as exc:
            skipped = str(exc)
        return Study(
            kind="vector-corpus-v1",
            protocol="paired-exact-then-hnsw-one-connection",
            spec=spec,
            preprocessing=PREPROCESSING,
            split=corpus.split,
            validation=Validation(
                archive_sha256_verified=True,
                rows_validated=spec.rows,
                oracle="double-precision-cosine-v1",
                oracle_tolerance=next(iter(expected.values())).tolerance,
            ),
            plan=plan,
            sql_identity=sha256((exact_cosine_query(1) + candidate).encode()).hexdigest(),
            archive_bytes=corpus.archive_bytes,
            benchbox_version=version("benchbox"),
            duckdb_version=duckdb.__version__,
            vss_version=conn.execute(
                "SELECT extension_version FROM duckdb_extensions() WHERE extension_name='vss'"
            ).fetchall()[0][0],
            threads=conn.execute("SELECT current_setting('threads')").fetchall()[0][0],
            copy_ms=copy_ms,
            build_ms=build_ms,
            passes=batches,
            skipped=skipped,
        )


def load_study(path: Path, spec: Spec = APPROVED) -> Study:
    study = Study.model_validate_json(path.read_bytes())
    if study.spec != spec or study.preprocessing != PREPROCESSING:
        raise ValueError("Study does not describe the approved source and preprocessing")
    return study


def export_study(study: Study, output: Path) -> Study:
    text = study.model_dump_json(indent=2)
    if Study.model_validate_json(text) != study:
        raise ValueError("Study does not survive a strict reload")
    with output.open("x", encoding="utf-8") as stream:
        stream.write(text)
    reloaded = load_study(output, study.spec)
    if reloaded != study:
        raise ValueError("Exported study differs from the measured study")
    return reloaded


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Measure exact and HNSW recall on the approved GloVe 50d corpus using the supplied offline archive"
    )
    parser.add_argument("output", type=Path)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--passes", type=int, default=2)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Choose a new output path")
    if not args.archive.is_file():
        parser.error("Archive must be an existing file")
    plan = Plan(passes=args.passes, seed=args.seed)
    try:
        study = run_study(args.archive, plan)
    except CorpusError as exc:
        parser.error(str(exc))
    export_study(study, args.output)
    if args.baseline:
        baseline = load_study(args.baseline)
        baseline.require_match(study)
        print("Baseline:", json.dumps(baseline.summary(), indent=2))
    print(study.skipped or json.dumps(study.summary(), indent=2))
    if study.skipped or any(a.status != "success" for batch in study.passes for a in batch):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
