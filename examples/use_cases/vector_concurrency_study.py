from __future__ import annotations

import argparse
import json
import threading
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from importlib.metadata import version
from math import isclose
from pathlib import Path
from typing import Any, Literal, Self

import duckdb
from pydantic import (
    Field,
    NonNegativeFloat,
    NonNegativeInt,
    PositiveFloat,
    PositiveInt,
    ValidationError,
    model_validator,
)

from benchbox.core.results.metrics import percentile_ms
from benchbox.core.vector_search.ann import AnnProbe, load_vss, select_probe
from benchbox.core.vector_search.generator import NUM_QUERY_VECTORS
from benchbox.core.vector_search.oracle import exact_neighbors
from benchbox.core.vector_search.queries import duckdb_candidate
from benchbox.core.vector_search.workload import QUERIES
from benchbox.utils.clock import elapsed_seconds, mono_time
from examples.use_cases.vector_probe_study import Plan, Record

THREADS = 2
MIN_PROBES = 20
MAX_TIMEOUT_SECONDS = 600
GRACE_SECONDS = 5.0
EPSILON = 1e-9
SCORE_TOLERANCE = 1e-4
OPERATOR = "HNSW_INDEX_SCAN"
TABLE = "main.benchbox_vector_ann"
TEMP_TABLE = "temp.main.benchbox_vector_ann"
INDEX = "benchbox_vector_hnsw"
_K = QUERIES["Q5"].k


class Query(Record):
    worker: NonNegativeInt
    probe: PositiveInt
    status: Literal["success", "failed", "cancelled"]
    start_s: NonNegativeFloat
    end_s: NonNegativeFloat
    operator: Literal["HNSW_INDEX_SCAN"] | None = None
    ids: list[int] | None = None
    recall_at_10: float | None = Field(default=None, ge=0, le=1)
    reason: str | None = None

    @model_validator(mode="after")
    def check_status(self) -> Self:
        if self.end_s < self.start_s:
            raise ValueError("Query interval ends before it starts")
        measured = (self.operator, self.ids, self.recall_at_10)
        if self.status == "success":
            if (
                self.reason
                or any(value is None for value in measured)
                or len(self.ids or []) != _K
                or len(set(self.ids or [])) != _K
            ):
                raise ValueError("Successful queries carry a plan, ten distinct neighbors and recall, and no reason")
        elif not self.reason or any(value is not None for value in measured):
            raise ValueError("Unsuccessful queries carry only a reason")
        return self

    @property
    def latency_ms(self) -> float:
        return (self.end_s - self.start_s) * 1000


class Worker(Record):
    worker: NonNegativeInt
    threads: PositiveInt | None
    visible_rows: NonNegativeInt | None
    index_visible: bool
    warmup: NonNegativeInt
    offered: NonNegativeInt
    start_s: NonNegativeFloat | None
    end_s: NonNegativeFloat | None
    setup_error: str | None

    @model_validator(mode="after")
    def check_window(self) -> Self:
        if (self.start_s is None) != (self.end_s is None) or (self.start_s is None and self.setup_error is None):
            raise ValueError("A worker carries both interval ends or a setup error")
        if self.start_s is not None and self.end_s < self.start_s:
            raise ValueError("Worker interval ends before it starts")
        return self


def concurrency(queries: Sequence[Query]) -> tuple[int, float]:
    events = sorted(
        [(q.start_s, 1) for q in queries] + [(q.end_s, -1) for q in queries],
        key=lambda event: (event[0], event[1]),
    )
    active = peak = 0
    concurrent = 0.0
    previous = 0.0
    for moment, delta in events:
        if active >= 2:
            concurrent += moment - previous
        active += delta
        peak = max(peak, active)
        previous = moment
    return peak, concurrent


def worker_overlap(members: Sequence[Worker]) -> float:
    windows = [(m.start_s, m.end_s) for m in members if m.start_s is not None and m.end_s is not None]
    if len(windows) < 2:
        return 0.0
    return max(0.0, min(end for _, end in windows) - max(start for start, _ in windows))


class Cell(Record):
    workers: Literal[1, 2]
    planned: PositiveInt
    offered: NonNegativeInt
    undispatched: NonNegativeInt
    timed_out: bool
    status: Literal["complete", "failed", "timeout"]
    wall_s: NonNegativeFloat | None
    overlap_s: NonNegativeFloat
    concurrent_s: NonNegativeFloat
    max_in_flight: NonNegativeInt
    fingerprint_before: str = Field(min_length=1)
    fingerprint_after: str = Field(min_length=1)
    members: list[Worker]
    queries: list[Query]

    @model_validator(mode="after")
    def check_reconciliation(self) -> Self:
        if [m.worker for m in self.members] != list(range(self.workers)):
            raise ValueError("Expected one record per worker in order")
        if self.offered != sum(m.offered for m in self.members) or self.planned != self.offered + self.undispatched:
            raise ValueError("Offered work does not reconcile with the plan")
        if self.offered != len(self.queries):
            raise ValueError("Every offered probe must have a recorded outcome")
        completed = Counter(q.worker for q in self.queries)
        if set(completed) - set(range(self.workers)):
            raise ValueError("Query from an unknown worker")
        for member in self.members:
            if member.offered != completed[member.worker]:
                raise ValueError(f"Worker {member.worker} offered work does not reconcile")
        for query in self.queries:
            member = self.members[query.worker]
            if (
                member.start_s is None
                or query.start_s < member.start_s - EPSILON
                or query.end_s > member.end_s + EPSILON
            ):
                raise ValueError("Query lies outside its worker interval")
        starts = [m.start_s for m in self.members if m.start_s is not None]
        ends = [m.end_s for m in self.members if m.end_s is not None]
        if starts and not isclose(min(starts), 0.0, abs_tol=EPSILON):
            raise ValueError("Intervals must be offsets from the first measured start")
        wall = max(ends) if ends else None
        if (wall is None) != (self.wall_s is None) or (
            wall is not None and not isclose(wall, self.wall_s, abs_tol=EPSILON)
        ):
            raise ValueError("Wall time must span the actual worker intervals, not their sum")
        peak, concurrent = concurrency(self.queries)
        if (
            peak != self.max_in_flight
            or not isclose(concurrent, self.concurrent_s, abs_tol=EPSILON)
            or not isclose(worker_overlap(self.members), self.overlap_s, abs_tol=EPSILON)
        ):
            raise ValueError("Recorded overlap does not match the measured intervals")
        clean = (
            not self.timed_out
            and not self.undispatched
            and self.wall_s is not None
            and all(m.setup_error is None for m in self.members)
            and all(q.status == "success" for q in self.queries)
        )
        if self.status != ("complete" if clean else "timeout" if self.timed_out else "failed"):
            raise ValueError("Cell status does not match its evidence")
        return self


class Reference(Record):
    probe: PositiveInt
    ids: list[int]

    @model_validator(mode="after")
    def check_ids(self) -> Self:
        if len(self.ids) != _K or len(set(self.ids)) != _K:
            raise ValueError("References carry ten distinct exact neighbors")
        return self


class Study(Record):
    kind: Literal["vector-concurrency-v1"]
    protocol: Literal["closed-loop-shared-immutable-duckdb-hnsw-owned-cursors"]
    reference_source: Literal["benchbox.core.vector_search.oracle.exact_neighbors"]
    operator: Literal["HNSW_INDEX_SCAN"]
    plan: Plan
    timeout_s: PositiveFloat = Field(le=MAX_TIMEOUT_SECONDS)
    threads: Literal[2]
    data_identity: str = Field(min_length=1)
    sql_identity: str = Field(min_length=1)
    vectors: PositiveInt
    benchbox_version: str
    duckdb_version: str
    vss_version: str | None
    copy_ms: PositiveFloat
    build_ms: PositiveFloat
    warmup_probes: list[PositiveInt] = Field(min_length=1)
    references: list[Reference]
    cells: list[Cell]

    @property
    def work(self) -> list[int]:
        return [probe for order in self.plan.orders() for probe in order]

    @model_validator(mode="after")
    def check_study(self) -> Self:
        if self.plan.probes < MIN_PROBES or self.plan.dimensions != 64 or self.plan.scale != 0.001:
            raise ValueError(f"Expected at least {MIN_PROBES} probes at scale 0.001 and 64 dimensions")
        cohort = self.plan.orders()[0]
        references = {r.probe: r.ids for r in self.references}
        if sorted(references) != sorted(cohort) or len(references) != len(self.references):
            raise ValueError("Expected one exact reference per distinct probe")
        if [c.workers for c in self.cells] != [1, 2]:
            raise ValueError("Expected a one-worker and a two-worker cell, in that order")
        work = Counter(self.work)
        fingerprints = {fp for c in self.cells for fp in (c.fingerprint_before, c.fingerprint_after)}
        if len(fingerprints) != 1:
            raise ValueError("The shared table changed or differs between cells")
        for cell in self.cells:
            if cell.planned != sum(work.values()):
                raise ValueError("Cells must carry matched work budgets")
            for member in cell.members:
                if member.threads not in (None, self.threads):
                    raise ValueError("Every worker must observe the shared thread budget")
            observed = Counter(q.probe for q in cell.queries)
            if observed - work:
                raise ValueError("Cell executed probes outside the plan")
            for query in cell.queries:
                if query.status == "success":
                    expected = references[query.probe]
                    recall = len(set(query.ids or []) & set(expected)) / _K
                    if not isclose(recall, query.recall_at_10 or 0.0, abs_tol=EPSILON):
                        raise ValueError("Recall does not match the independent exact reference")
            if cell.status != "complete":
                continue
            if observed != work:
                raise ValueError("A complete cell must execute exactly the planned probes")
            if any(
                m.threads != self.threads or m.visible_rows != self.vectors or not m.index_visible for m in cell.members
            ):
                raise ValueError("Workers must see the shared rows and index")
            if cell.workers == 1 and cell.max_in_flight != 1:
                raise ValueError("The one-worker cell must never overlap itself")
            if cell.workers == 2 and (cell.max_in_flight != 2 or cell.concurrent_s <= 0 or cell.overlap_s <= 0):
                raise ValueError("The two-worker cell was serialized: no overlapping query intervals")
        return self

    def summary(self) -> dict[str, Any]:
        cells = {str(cell.workers): summarize_cell(cell) for cell in self.cells}
        scaling = None
        if all(cell.status == "complete" for cell in self.cells):
            one, two = (cells[key]["throughput_qps"] for key in ("1", "2"))
            scaling = {"speedup": two / one, "efficiency": two / one / 2}
        return {
            "threads": self.threads,
            "distinct_probes": len(self.plan.orders()[0]),
            "planned": len(self.work),
            "cells": cells,
            "scaling": scaling,
        }


def summarize_cell(cell: Cell) -> dict[str, Any]:
    ok = [q for q in cell.queries if q.status == "success"]
    latencies = [q.latency_ms for q in ok]
    wall = cell.wall_s
    per_worker = []
    for member in cell.members:
        own = [q for q in cell.queries if q.worker == member.worker]
        busy = sum(q.end_s - q.start_s for q in own)
        per_worker.append(
            {
                "worker": member.worker,
                "offered": member.offered,
                "completed": len(own),
                "succeeded": sum(q.status == "success" for q in own),
                "busy_s": busy,
                "utilization": busy / wall if wall else None,
                "setup_error": member.setup_error,
            }
        )
    completed = [w["completed"] for w in per_worker]
    return {
        "status": cell.status,
        "offered": cell.offered,
        "completed": len(cell.queries),
        "succeeded": len(ok),
        "failed": sum(q.status == "failed" for q in cell.queries),
        "cancelled": sum(q.status == "cancelled" for q in cell.queries),
        "undispatched": cell.undispatched,
        "wall_s": wall,
        "throughput_qps": len(ok) / wall if wall else None,
        "overlap_s": cell.overlap_s,
        "concurrent_s": cell.concurrent_s,
        "max_in_flight": cell.max_in_flight,
        "mean_recall_at_10": sum(q.recall_at_10 or 0.0 for q in ok) / len(ok) if ok else None,
        "p50_ms": percentile_ms(latencies, 0.5) if latencies else None,
        "p95_ms": percentile_ms(latencies, 0.95) if len(latencies) >= 20 else None,
        "p99_ms": percentile_ms(latencies, 0.99) if len(latencies) >= 100 else None,
        "fairness_min_over_max": min(completed) / max(completed) if max(completed) else None,
        "workers": per_worker,
    }


@dataclass(frozen=True)
class Spec:
    candidate: str
    table: str
    index: str
    expected_rows: int
    threads: int
    work: tuple[int, ...]
    warmup: tuple[int, ...]
    references: dict[int, list[int]]
    scores: dict[int, dict[int, float]]
    timeout_s: float


@dataclass
class _Raw:
    probe: int
    status: Literal["success", "failed", "cancelled"]
    start: float
    end: float
    ids: list[int] | None = None
    recall: float | None = None
    reason: str | None = None


@dataclass
class _Slot:
    cursor: Any
    raw: list[_Raw] = field(default_factory=list)
    threads: int | None = None
    visible_rows: int | None = None
    index_visible: bool = False
    warmup: int = 0
    offered: int = 0
    start: float | None = None
    end: float | None = None
    error: str | None = None


@dataclass
class _Context:
    spec: Spec
    barrier: threading.Barrier
    stop: threading.Event
    lock: threading.Lock = field(default_factory=threading.Lock)
    cursor: int = 0

    def take(self, slot: _Slot) -> int | None:
        with self.lock:
            if self.stop.is_set() or self.cursor >= len(self.spec.work):
                return None
            probe = self.spec.work[self.cursor]
            self.cursor += 1
            slot.offered += 1
            return probe


def make_spec(conn: duckdb.DuckDBPyConnection, plan: Plan, timeout_s: float, *, shared: bool = True) -> Spec:
    cohort = plan.orders()[0]
    work = tuple(probe for order in plan.orders() for probe in order)
    chosen = set(cohort)
    warmup = tuple([i for i in range(1, NUM_QUERY_VECTORS + 1) if i not in chosen][:2] or cohort[:2])
    probes = dict(conn.execute("SELECT query_id, query_vector FROM vector_queries ORDER BY query_id").fetchall())
    if missing := sorted((chosen | set(warmup)) - set(probes)):
        raise ValueError(f"Missing probe vectors: {missing}")
    vectors = conn.execute("SELECT id, embedding, category FROM vectors ORDER BY id").fetchall()
    truth = {probe: exact_neighbors(QUERIES["Q5"], vectors, probes[probe]) for probe in cohort}
    return Spec(
        candidate=duckdb_candidate(shared=shared),
        table=TABLE if shared else TEMP_TABLE,
        index=INDEX,
        expected_rows=len(vectors),
        threads=int(conn.execute("SELECT current_setting('threads')").fetchone()[0]),
        work=work,
        warmup=warmup,
        references={probe: neighbors.unambiguous_ids() for probe, neighbors in truth.items()},
        scores={probe: neighbors.scores for probe, neighbors in truth.items()},
        timeout_s=timeout_s,
    )


@contextmanager
def shared_index(conn: duckdb.DuckDBPyConnection) -> Iterator[tuple[float, float]]:
    start = mono_time()
    conn.execute(f"CREATE TABLE {TABLE} AS SELECT id, embedding FROM vectors")
    try:
        copy_seconds = elapsed_seconds(start)
        start = mono_time()
        conn.execute(f"CREATE INDEX {INDEX} ON {TABLE} USING HNSW (embedding) WITH (metric = 'cosine')")
        yield copy_seconds, elapsed_seconds(start)
    finally:
        conn.execute(f"DROP TABLE {TABLE}")


def fingerprint(conn: duckdb.DuckDBPyConnection, table: str) -> str:
    ((rows, digest),) = conn.execute(f"SELECT count(*), bit_xor(hash(id, embedding)) FROM {table}").fetchall()
    return f"{rows}:{digest}"


def _check_scores(rows: Sequence[Sequence[Any]], scores: dict[int, float]) -> None:
    for row_id, score in rows:
        if row_id not in scores or not isclose(float(score), scores[row_id], abs_tol=SCORE_TOLERANCE):
            raise ValueError(f"Neighbor {row_id} disagrees with the exact reference")


def _measure(spec: Spec, cursor: Any, stop: threading.Event, probe: int) -> _Raw:
    start = mono_time()
    try:
        select_probe(cursor, spec.candidate, probe)
        start = mono_time()
        rows = cursor.execute(spec.candidate).fetchall()
        end = mono_time()
        recall = AnnProbe(spec.candidate, spec.references[probe]).score(rows)
        _check_scores(rows, spec.scores[probe])
    except Exception as exc:
        cancelled = stop.is_set() and isinstance(exc, duckdb.InterruptException)
        return _Raw(
            probe, "cancelled" if cancelled else "failed", start, mono_time(), reason=f"{type(exc).__name__}: {exc}"
        )
    return _Raw(probe, "success", start, end, [row[0] for row in rows], recall)


def _prepare(ctx: _Context, slot: _Slot) -> None:
    spec = ctx.spec
    slot.threads = int(slot.cursor.execute("SELECT current_setting('threads')").fetchone()[0])
    slot.visible_rows = slot.cursor.execute(f"SELECT count(*) FROM {spec.table}").fetchone()[0]
    slot.index_visible = (
        slot.cursor.execute("SELECT count(*) FROM duckdb_indexes() WHERE index_name = ?", [spec.index]).fetchone()[0]
        == 1
    )
    if slot.threads != spec.threads or slot.visible_rows != spec.expected_rows or not slot.index_visible:
        raise ValueError("Worker cursor does not see the shared rows, index and thread budget")
    for probe in spec.warmup:
        select_probe(slot.cursor, spec.candidate, probe)
        slot.cursor.execute(spec.candidate).fetchall()
        slot.warmup += 1


def _work(ctx: _Context, slot: _Slot) -> None:
    try:
        _prepare(ctx, slot)
        ctx.barrier.wait(ctx.spec.timeout_s)
    except threading.BrokenBarrierError:
        slot.error = slot.error or "Measured phase never started: another worker failed or the barrier timed out"
        return
    except Exception as exc:
        slot.error = f"{type(exc).__name__}: {exc}"
        ctx.barrier.abort()
        return
    slot.start = mono_time()
    try:
        while (probe := ctx.take(slot)) is not None:
            slot.raw.append(_measure(ctx.spec, slot.cursor, ctx.stop, probe))
    finally:
        slot.end = mono_time()


def _join(threads: Sequence[threading.Thread], deadline: float) -> None:
    for thread in threads:
        thread.join(max(0.0, deadline - mono_time()))


def build_cell(
    *,
    workers: Literal[1, 2],
    planned: int,
    undispatched: int,
    timed_out: bool,
    members: list[Worker],
    queries: list[Query],
    fingerprint_before: str,
    fingerprint_after: str,
) -> Cell:
    ends = [m.end_s for m in members if m.end_s is not None]
    peak, concurrent = concurrency(queries)
    clean = (
        not timed_out
        and not undispatched
        and bool(ends)
        and all(m.setup_error is None for m in members)
        and all(q.status == "success" for q in queries)
    )
    return Cell(
        workers=workers,
        planned=planned,
        offered=sum(m.offered for m in members),
        undispatched=undispatched,
        timed_out=timed_out,
        status="complete" if clean else "timeout" if timed_out else "failed",
        wall_s=max(ends) if ends else None,
        overlap_s=worker_overlap(members),
        concurrent_s=concurrent,
        max_in_flight=peak,
        fingerprint_before=fingerprint_before,
        fingerprint_after=fingerprint_after,
        members=members,
        queries=queries,
    )


def run_cell(
    conn: duckdb.DuckDBPyConnection, spec: Spec, workers: Literal[1, 2], *, grace_s: float = GRACE_SECONDS
) -> Cell:
    before = fingerprint(conn, spec.table)
    ctx = _Context(spec, threading.Barrier(workers), threading.Event())
    slots: list[_Slot] = []
    started: dict[int, threading.Thread] = {}
    timed_out = False
    try:
        slots.extend(_Slot(conn.cursor()) for _ in range(workers))
        for index, slot in enumerate(slots):
            thread = threading.Thread(
                target=_work, args=(ctx, slot), name=f"vector-concurrency-{workers}-{index}", daemon=True
            )
            thread.start()
            started[index] = thread
        _join(list(started.values()), mono_time() + spec.timeout_s)
        timed_out = any(thread.is_alive() for thread in started.values())
    finally:
        ctx.stop.set()
        alive = [i for i, thread in started.items() if thread.is_alive()]
        if alive:
            ctx.barrier.abort()
            for index in alive:
                slots[index].cursor.interrupt()
            _join([started[i] for i in alive], mono_time() + grace_s)
        stuck = [i for i, thread in started.items() if thread.is_alive()]
        for index, slot in enumerate(slots):
            if index not in stuck:
                slot.cursor.close()
    if stuck:
        raise RuntimeError(f"Workers {stuck} did not stop after cancellation; no evidence was recorded")

    snapshots = [slot.raw for slot in slots]
    origin = min((slot.start for slot in slots if slot.start is not None), default=0.0)

    def offset(value: float | None) -> float | None:
        return None if value is None else max(0.0, value - origin)

    members = [
        Worker(
            worker=i,
            threads=slot.threads,
            visible_rows=slot.visible_rows,
            index_visible=slot.index_visible,
            warmup=slot.warmup,
            offered=slot.offered,
            start_s=offset(slot.start),
            end_s=offset(slot.end),
            setup_error=slot.error,
        )
        for i, slot in enumerate(slots)
    ]
    queries = [
        Query(
            worker=i,
            probe=raw.probe,
            status=raw.status,
            start_s=offset(raw.start),
            end_s=offset(raw.end),
            operator=OPERATOR if raw.status == "success" else None,
            ids=raw.ids,
            recall_at_10=raw.recall,
            reason=raw.reason,
        )
        for i, raws in enumerate(snapshots)
        for raw in raws
    ]
    return build_cell(
        workers=workers,
        planned=len(spec.work),
        undispatched=len(spec.work) - ctx.cursor,
        timed_out=timed_out,
        members=members,
        queries=queries,
        fingerprint_before=before,
        fingerprint_after=fingerprint(conn, spec.table),
    )


def run_study(
    plan: Plan,
    timeout_s: float,
    load_inputs: Callable[[duckdb.DuckDBPyConnection], str],
    *,
    grace_s: float = GRACE_SECONDS,
) -> Study:
    with duckdb.connect(config={"threads": THREADS}) as conn:
        identity = load_inputs(conn)
        spec = make_spec(conn, plan, timeout_s)
        load_vss(conn)
        with shared_index(conn) as (copy, build):
            cells = [run_cell(conn, spec, workers, grace_s=grace_s) for workers in (1, 2)]
        return Study(
            kind="vector-concurrency-v1",
            protocol="closed-loop-shared-immutable-duckdb-hnsw-owned-cursors",
            reference_source="benchbox.core.vector_search.oracle.exact_neighbors",
            operator=OPERATOR,
            plan=plan,
            timeout_s=timeout_s,
            threads=spec.threads,
            data_identity=identity,
            sql_identity=sha256(spec.candidate.encode()).hexdigest(),
            vectors=spec.expected_rows,
            benchbox_version=version("benchbox"),
            duckdb_version=duckdb.__version__,
            vss_version=conn.execute(
                "SELECT extension_version FROM duckdb_extensions() WHERE extension_name='vss'"
            ).fetchone()[0],
            copy_ms=copy * 1000,
            build_ms=build * 1000,
            warmup_probes=list(spec.warmup),
            references=[Reference(probe=probe, ids=ids) for probe, ids in sorted(spec.references.items())],
            cells=cells,
        )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Compare one and two closed-loop workers on a shared immutable DuckDB HNSW index"
    )
    parser.add_argument("output", type=Path)
    parser.add_argument("--probes", type=int, default=MIN_PROBES)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--timeout", type=float, default=120.0, help="seconds allowed per cell")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Choose a new output path")
    try:
        plan = Plan(probes=args.probes, passes=args.rounds, seed=args.seed, dimensions=64, scale=0.001)
    except ValidationError as exc:
        parser.error(str(exc))
    if plan.probes < MIN_PROBES or not 0 < args.timeout <= MAX_TIMEOUT_SECONDS:
        parser.error(f"Use at least {MIN_PROBES} probes and a timeout up to {MAX_TIMEOUT_SECONDS} seconds")

    from examples.use_cases.vector_study_inputs import synthetic

    try:
        study = run_study(plan, args.timeout, synthetic)
    except ValidationError as exc:
        raise SystemExit(f"Rejected study evidence: {exc}") from exc
    with args.output.open("x", encoding="utf-8") as output:
        output.write(study.model_dump_json(indent=2))
    Study.model_validate_json(args.output.read_bytes())
    print(json.dumps(study.summary(), indent=2))
    if any(cell.status != "complete" for cell in study.cells):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
