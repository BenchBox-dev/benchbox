from __future__ import annotations

import argparse
import json
import math
import os
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from statistics import fmean
from typing import Iterator, Literal, Self

import duckdb
from pydantic import NonNegativeFloat, PositiveFloat, model_validator

from benchbox.core.vector_search.ann import AnnProbe, load_vss, select_probe
from benchbox.core.vector_search.oracle import exact_neighbors
from benchbox.core.vector_search.queries import duckdb_candidate
from benchbox.core.vector_search.workload import QUERIES
from benchbox.utils.clock import elapsed_seconds, mono_time
from examples.use_cases.vector_probe_study import Record
from examples.use_cases.vector_study_inputs import synthetic

Connection = duckdb.DuckDBPyConnection
State = dict[int, tuple[list[float], str]]
WRITES = ("insert", "replace", "metadata", "delete")
MIXES = {"read": 1, "write": 0, "balanced": 1, "read-heavy": 3}
KEY = -1


class Operation(Record):
    kind: Literal["read", "insert", "replace", "metadata", "delete"]
    checkpoint: int
    latency_ms: PositiveFloat
    commit_ms: PositiveFloat | None = None
    visibility_upper_ms: NonNegativeFloat | None = None
    reference: list[int]
    neighbors: list[int]

    @model_validator(mode="after")
    def check(self) -> Self:
        if any(len(ids) != 10 or len(set(ids)) != 10 for ids in (self.reference, self.neighbors)):
            raise ValueError("Each snapshot requires ten distinct neighbors")
        if self.kind == "read":
            if self.commit_ms is not None or self.visibility_upper_ms is not None:
                raise ValueError("Read cannot record a write commit")
            if self.reference[0] == KEY and KEY not in self.neighbors:
                raise ValueError("In-flight read lost the previously committed probe vector")
        elif self.commit_ms is None or self.visibility_upper_ms is None:
            raise ValueError("Missing commit or fresh transaction evidence")
        if self.kind in {"insert", "replace", "metadata"} and (self.reference[0] != KEY or KEY not in self.neighbors):
            raise ValueError("The committed probe vector was not retrieved by HNSW")
        if self.kind == "delete" and (KEY in self.reference or KEY in self.neighbors):
            raise ValueError("Deleted neighbor remained visible")
        return self

    @property
    def recall(self) -> float:
        return len(set(self.reference).intersection(self.neighbors)) / 10


def schedule(name: str) -> list[tuple[int, str]]:
    return [
        (i, kind)
        for i, write in enumerate(WRITES, 1)
        for kind in (["read"] * MIXES[name] + ([] if name == "read" else [write]))
    ]


class Trial(Record):
    name: Literal["read", "write", "balanced", "read-heavy"]
    wall_ms: PositiveFloat
    index_build_ms: PositiveFloat
    operations: list[Operation]

    @model_validator(mode="after")
    def check(self) -> Self:
        if [(op.checkpoint, op.kind) for op in self.operations] != schedule(self.name):
            raise ValueError("Incomplete or out-of-order transaction schedule")
        return self

    def summary(self) -> dict:
        requested = Counter(kind for _, kind in schedule(self.name))
        engine_ms = math.fsum(op.latency_ms for op in self.operations)
        return {
            "clients": 1 if self.name in ("read", "write") else 2,
            "requested": dict(requested),
            "completed": dict(Counter(op.kind for op in self.operations)),
            "unexpected_failures": sum(requested.values()) - len(self.operations),
            "engine_ms": engine_ms,
            "operations_per_engine_second": len(self.operations) * 1000 / engine_ms,
            "by_operation": {
                kind: {
                    "per_engine_second": count * 1000 / engine_ms,
                    "mean_latency_ms": fmean(op.latency_ms for op in self.operations if op.kind == kind),
                    "mean_snapshot_recall": fmean(op.recall for op in self.operations if op.kind == kind),
                }
                for kind, count in requested.items()
            },
            "max_visibility_upper_ms": max(
                (op.visibility_upper_ms for op in self.operations if op.visibility_upper_ms is not None), default=None
            ),
        }


class Report(Record):
    kind: Literal["duckdb-vector-mutations-v1"] = "duckdb-vector-mutations-v1"
    protocol: Literal["interleaved-read-before-commit-next-snapshot-cosine-10"] = (
        "interleaved-read-before-commit-next-snapshot-cosine-10"
    )
    data_identity: str
    engine: str
    extension: str
    controls: list[str]
    trials: list[Trial]

    @model_validator(mode="after")
    def check(self) -> Self:
        if [t.name for t in self.trials] != list(MIXES) or self.controls != [
            "rollback",
            "failed-write",
            "conflict",
            "cancel",
        ]:
            raise ValueError("Incomplete mutation study or failure controls")
        return self


@contextmanager
def transaction(conn: Connection) -> Iterator[None]:
    conn.begin()
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()


def _visible(conn: Connection, state: State) -> None:
    rows = conn.execute("SELECT id, embedding, category FROM benchbox_vector_ann").fetchall()
    if (
        len(rows) != len(state)
        or any(state.get(k) != (list(v), cat) for k, v, cat in rows)
        or len({r[0] for r in rows}) != len(state)
    ):
        raise ValueError("Fresh transaction disagrees with committed vectors")
    eligible = conn.execute("SELECT id FROM benchbox_vector_ann WHERE category='category_01'").fetchall()
    if {r[0] for r in eligible} != {k for k, (_, cat) in state.items() if cat == "category_01"}:
        raise ValueError("Stale category filter")


def lookup(conn: Connection, state: State, probe: int, vector: list[float]) -> tuple[float, list[int], list[int]]:
    candidate = duckdb_candidate(shared=True)
    select_probe(conn, candidate, probe)
    start = mono_time()
    rows = conn.execute(candidate).fetchall()
    duration = elapsed_seconds(start) * 1000
    truth = exact_neighbors(QUERIES["Q5"], ((k, v, c) for k, (v, c) in state.items()), vector)
    ids = truth.unambiguous_ids()
    AnnProbe(candidate, ids).score(rows)
    for key, score in rows:
        if key not in truth.scores or not math.isclose(score, truth.scores[key], abs_tol=2e-6, rel_tol=2e-6):
            raise ValueError("Stale index returned a missing ID or outdated score")
    return duration, ids, [row[0] for row in rows]


def _mutate(writer: Connection, kind: str, probes: dict[int, list[float]]) -> tuple[list[float], str] | None:
    if kind == "insert":
        writer.execute("INSERT INTO benchbox_vector_ann VALUES (?, ?, 'category_01')", [KEY, probes[1]])
        return probes[1], "category_01"
    if kind == "replace":
        writer.execute("UPDATE benchbox_vector_ann SET embedding=? WHERE id=?", [probes[2], KEY])
        return probes[2], "category_01"
    if kind == "metadata":
        writer.execute("UPDATE benchbox_vector_ann SET category='category_02' WHERE id=?", [KEY])
        return probes[2], "category_02"
    if kind != "delete":
        raise ValueError("Unsupported mutation")
    writer.execute("DELETE FROM benchbox_vector_ann WHERE id=?", [KEY])
    return None


def _controls(reader: Connection, writer: Connection, state: State, probes: dict[int, list[float]]) -> list[str]:
    controls = []
    writer.begin()
    _mutate(writer, "insert", probes)
    writer.rollback()
    _visible(reader, state)
    controls.append("rollback")
    try:
        with transaction(writer):
            writer.execute("INSERT INTO benchbox_vector_ann VALUES (?,NULL,'invalid')", [KEY])
    except duckdb.ConstraintException:
        controls.append("failed-write")
    first = min(state)
    writer.begin()
    try:
        writer.execute("UPDATE benchbox_vector_ann SET category='locked' WHERE id=?", [first])
        with transaction(reader):
            reader.execute("UPDATE benchbox_vector_ann SET category='conflict' WHERE id=?", [first])
    except duckdb.TransactionException:
        controls.append("conflict")
    finally:
        writer.rollback()
    try:
        with transaction(writer):
            _mutate(writer, "insert", probes)
            raise InterruptedError("Cancel before commit")
    except InterruptedError:
        controls.append("cancel")
    _visible(reader, state)
    lookup(reader, state, 1, probes[1])
    return controls


def _read(reader: Connection, state: State, checkpoint: int, probes: dict[int, list[float]]) -> Operation:
    probe = 1 if checkpoint <= 2 else 2
    latency, ids, found = lookup(reader, state, probe, probes[probe])
    return Operation(kind="read", checkpoint=checkpoint, latency_ms=latency, reference=ids, neighbors=found)


def trial(db: Connection, name: str, initial: State, probes: dict[int, list[float]]) -> tuple[Trial, list[str]]:
    state = initial.copy()
    db.execute("CREATE TABLE benchbox_vector_ann(id BIGINT, embedding FLOAT[64] NOT NULL, category VARCHAR NOT NULL)")
    try:
        db.execute("INSERT INTO benchbox_vector_ann SELECT id, embedding, category FROM vectors")
        start = mono_time()
        db.execute(
            "CREATE INDEX benchbox_vector_hnsw ON benchbox_vector_ann USING HNSW(embedding) WITH (metric='cosine')"
        )
        build_ms = elapsed_seconds(start) * 1000
        operations = []
        with db.cursor() as reader, db.cursor() as writer:
            _visible(reader, state)
            controls = []
            start = mono_time()
            for checkpoint, kind in enumerate(WRITES, 1):
                if name == "read":
                    operations.append(_read(reader, state, checkpoint, probes))
                    continue
                with transaction(writer):
                    before = mono_time()
                    change = _mutate(writer, kind, probes)
                    dml = elapsed_seconds(before) * 1000
                    for _ in range(MIXES[name]):
                        operations.append(_read(reader, state, checkpoint, probes))
                    _visible(reader, state)
                    commit = mono_time()
                committed = mono_time()
                if change is None:
                    del state[KEY]
                else:
                    state[KEY] = change
                with transaction(reader):
                    _visible(reader, state)
                    lag = elapsed_seconds(committed) * 1000
                    check_probe = 1 if kind == "insert" else 2
                    _, ids, found = lookup(reader, state, check_probe, probes[check_probe])
                operations.append(
                    Operation(
                        kind=kind,
                        checkpoint=checkpoint,
                        latency_ms=dml + (committed - commit) * 1000,
                        commit_ms=(committed - commit) * 1000,
                        visibility_upper_ms=lag,
                        reference=ids,
                        neighbors=found,
                    )
                )
            elapsed = elapsed_seconds(start) * 1000
            _visible(reader, initial)
            if name == "read":
                controls = _controls(reader, writer, state, probes)
            return Trial(name=name, wall_ms=elapsed, index_build_ms=build_ms, operations=operations), controls
    finally:
        db.execute("DROP TABLE benchbox_vector_ann")


def run() -> Report:
    config: dict[str, str | int] = {"threads": 2}
    if directory := os.environ.get("DUCKDB_EXTENSION_DIRECTORY"):
        config["extension_directory"] = directory
    with duckdb.connect(config=config) as db:
        load_vss(db)
        identity = synthetic(db)
        initial = {
            i: (list(v), cat) for i, v, cat in db.execute("SELECT id, embedding, category FROM vectors").fetchall()
        }
        probes = {
            i: list(v)
            for i, v in db.execute(
                "SELECT query_id,query_vector FROM vector_queries WHERE query_id IN (1,2)"
            ).fetchall()
        }
        if KEY in initial:
            raise ValueError("Reserved study ID already exists")
        cells = [trial(db, name, initial, probes) for name in MIXES]
        return Report(
            data_identity=identity,
            engine=duckdb.__version__,
            extension=db.execute(
                "SELECT extension_version FROM duckdb_extensions() WHERE extension_name='vss'"
            ).fetchone()[0],
            controls=cells[0][1],
            trials=[t for t, _ in cells],
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Check visibility of isolated HNSW writes at commit boundaries")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Choose a new output file")
    report = run()
    with args.output.open("x", encoding="utf-8") as out:
        out.write(report.model_dump_json(indent=2))
    restored = Report.model_validate_json(args.output.read_bytes())
    print(json.dumps({t.name: t.summary() for t in restored.trials}, indent=2))


if __name__ == "__main__":
    main()
