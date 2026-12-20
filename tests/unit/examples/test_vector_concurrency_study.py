import os
import threading

import duckdb
import pytest
from pydantic import ValidationError

from benchbox.core.vector_search.ann import ann_index
from examples.use_cases import vector_concurrency_study as study_module
from examples.use_cases.vector_concurrency_study import (
    Cell,
    Query,
    Reference,
    Study,
    Worker,
    build_cell,
    make_spec,
    run_cell,
    shared_index,
)
from examples.use_cases.vector_probe_study import Plan

pytestmark = [pytest.mark.unit, pytest.mark.fast]

PLAN = Plan(probes=20, passes=1, seed=7, dimensions=64, scale=0.001)
ROWS = 300


def load_inputs(conn):
    conn.execute("SELECT setseed(0.42)")
    conn.execute(
        "CREATE TABLE vectors AS SELECT i::BIGINT AS id, "
        "list_transform(range(64), lambda x: random())::FLOAT[64] AS embedding, 'category_01' AS category "
        f"FROM range({ROWS}) t(i)"
    )
    conn.execute(
        "CREATE TABLE vector_queries AS SELECT q::INTEGER AS query_id, "
        "list_transform(range(64), lambda x: random())::FLOAT[64] AS query_vector FROM range(1, 101) t(q)"
    )
    return "test-identity"


class Recording:
    def __init__(self, conn):
        self.conn = conn
        self.cursors = []

    def cursor(self):
        cursor = self.conn.cursor()
        self.cursors.append(cursor)
        return cursor

    def __getattr__(self, name):
        return getattr(self.conn, name)


def closed(cursor):
    try:
        cursor.execute("SELECT 1")
    except duckdb.Error:
        return True
    return False


@pytest.fixture
def conn():
    config = {"threads": 2}
    if directory := os.environ.get("DUCKDB_EXTENSION_DIRECTORY"):
        config["extension_directory"] = directory
    connection = duckdb.connect(config=config)
    try:
        connection.execute("LOAD vss")
    except duckdb.Error:
        connection.close()
        pytest.skip("DuckDB VSS is not available")
    load_inputs(connection)
    yield connection
    connection.close()


@pytest.fixture
def spec(conn):
    return make_spec(conn, PLAN, timeout_s=30)


@pytest.mark.parametrize("workers", [1, 2])
def test_run_cell_reconciles_every_offered_probe_with_independent_references(conn, spec, workers):
    recording = Recording(conn)
    with shared_index(conn):
        cell = run_cell(recording, spec, workers)
    assert cell.status == "complete"
    assert cell.offered == cell.planned == len(cell.queries) == len(spec.work)
    assert cell.undispatched == 0
    assert sorted(q.probe for q in cell.queries) == sorted(spec.work)
    assert len(recording.cursors) == workers
    assert all(closed(cursor) for cursor in recording.cursors)
    assert all(m.threads == 2 and m.visible_rows == ROWS and m.index_visible and m.warmup for m in cell.members)
    assert cell.fingerprint_before == cell.fingerprint_after
    for query in cell.queries:
        assert query.operator == "HNSW_INDEX_SCAN"
        assert query.recall_at_10 == len(set(query.ids) & set(spec.references[query.probe])) / 10
    assert cell.wall_s == pytest.approx(max(m.end_s for m in cell.members))


def test_cell_in_a_temp_table_index_is_invisible_to_worker_cursors(conn):
    with ann_index(conn):
        spec = make_spec(conn, PLAN, timeout_s=30, shared=False)
        cell = run_cell(conn, spec, 2)
    assert cell.status == "failed"
    assert cell.offered == 0 and cell.queries == []
    assert all(m.setup_error and not m.index_visible and m.start_s is None for m in cell.members)


def test_a_failing_probe_is_recorded_and_the_cell_still_reconciles(conn, spec, monkeypatch):
    real = study_module.select_probe
    poisoned = spec.work[3]

    def flaky(cursor, candidate, probe):
        if probe == poisoned:
            raise ValueError("boom")
        real(cursor, candidate, probe)

    monkeypatch.setattr(study_module, "select_probe", flaky)
    recording = Recording(conn)
    with shared_index(conn):
        cell = run_cell(recording, spec, 2)
    assert cell.status == "failed"
    assert [q.probe for q in cell.queries if q.status == "failed"] == [poisoned]
    assert cell.offered == len(cell.queries) == cell.planned
    assert all(closed(cursor) for cursor in recording.cursors)


def test_timeout_interrupts_inflight_queries_and_cleans_connections(conn, spec, monkeypatch):
    real = study_module.select_probe
    measured = set(spec.work)

    def slow(cursor, candidate, probe):
        real(cursor, candidate, probe)
        if probe in measured:
            cursor.execute("SELECT sum(hash(a.range + b.range)) FROM range(1000000) a, range(1000000) b").fetchall()

    monkeypatch.setattr(study_module, "select_probe", slow)
    recording = Recording(conn)
    bounded = make_spec(conn, PLAN, timeout_s=0.5)
    with shared_index(conn):
        cell = run_cell(recording, bounded, 2, grace_s=10)
    assert cell.status == "timeout" and cell.timed_out
    assert [q.status for q in cell.queries] == ["cancelled", "cancelled"]
    assert cell.offered == 2 and cell.undispatched == cell.planned - 2
    assert all(closed(cursor) for cursor in recording.cursors)


def test_workers_that_cannot_be_cancelled_raise_instead_of_exporting(conn, spec, monkeypatch):
    real = study_module.select_probe
    measured = set(spec.work)
    release = threading.Event()

    def stuck(cursor, candidate, probe):
        real(cursor, candidate, probe)
        if probe in measured:
            release.wait()

    monkeypatch.setattr(study_module, "select_probe", stuck)
    bounded = make_spec(conn, PLAN, timeout_s=0.3)
    try:
        with shared_index(conn), pytest.raises(RuntimeError, match="did not stop"):
            run_cell(conn, bounded, 2, grace_s=0.2)
    finally:
        release.set()
        for thread in threading.enumerate():
            if thread.name.startswith("vector-concurrency-"):
                thread.join(5)


def synthetic_cell(workers, *, serialized=False, planned=None, undispatched=0):
    work = PLAN.orders()[0]
    queries = []
    for index, probe in enumerate(work):
        worker = index % workers
        slot = index // workers
        start = slot * 0.01 + (0.005 * worker if serialized else 0.001 * worker)
        ids = list(range(probe * 100, probe * 100 + 9)) + [-1]
        queries.append(
            Query(
                worker=worker,
                probe=probe,
                status="success",
                start_s=start,
                end_s=start + 0.004,
                operator="HNSW_INDEX_SCAN",
                ids=ids,
                recall_at_10=0.9,
            )
        )
    members = []
    for worker in range(workers):
        own = [q for q in queries if q.worker == worker]
        members.append(
            Worker(
                worker=worker,
                threads=2,
                visible_rows=ROWS,
                index_visible=True,
                warmup=2,
                offered=len(own),
                start_s=0.0 if worker == 0 else min(q.start_s for q in own),
                end_s=max(q.end_s for q in own),
                setup_error=None,
            )
        )
    return build_cell(
        workers=workers,
        planned=planned or len(work),
        undispatched=undispatched,
        timed_out=False,
        members=members,
        queries=queries,
        fingerprint_before="300:1",
        fingerprint_after="300:1",
    )


def synthetic_study(**overrides):
    fields = {
        "kind": "vector-concurrency-v1",
        "protocol": "closed-loop-shared-immutable-duckdb-hnsw-owned-cursors",
        "reference_source": "benchbox.core.vector_search.oracle.exact_neighbors",
        "operator": "HNSW_INDEX_SCAN",
        "plan": PLAN,
        "timeout_s": 30,
        "threads": 2,
        "data_identity": "identity",
        "sql_identity": "sql",
        "vectors": ROWS,
        "benchbox_version": "0.6.0",
        "duckdb_version": "2.0.1",
        "vss_version": "local",
        "copy_ms": 1,
        "build_ms": 2,
        "warmup_probes": [99],
        "references": [Reference(probe=p, ids=list(range(p * 100, p * 100 + 10))) for p in PLAN.orders()[0]],
        "cells": [synthetic_cell(1), synthetic_cell(2)],
    }
    return Study(**{**fields, **overrides})


def test_valid_study_round_trips_and_summarizes_wall_clock_scaling():
    study = synthetic_study()
    restored = Study.model_validate_json(study.model_dump_json())
    summary = restored.summary()
    one, two = summary["cells"]["1"], summary["cells"]["2"]
    assert one["wall_s"] == pytest.approx(0.194)
    assert two["wall_s"] == pytest.approx(0.095)
    assert two["wall_s"] < one["wall_s"]
    assert summary["scaling"]["speedup"] == pytest.approx(0.194 / 0.095)
    assert two["fairness_min_over_max"] == 1.0
    assert one["p95_ms"] == pytest.approx(4.0)


def test_serialized_two_worker_cell_is_rejected():
    with pytest.raises(ValidationError, match="serialized"):
        synthetic_study(cells=[synthetic_cell(1), synthetic_cell(2, serialized=True)])


def test_wall_time_must_not_be_the_sum_of_worker_time():
    cell = synthetic_cell(2).model_dump()
    cell["wall_s"] = sum(m["end_s"] - m["start_s"] for m in cell["members"])
    with pytest.raises(ValidationError, match="not their sum"):
        Cell.model_validate(cell)


def test_unmatched_budgets_are_rejected():
    with pytest.raises(ValidationError, match="matched work budgets"):
        synthetic_study(cells=[synthetic_cell(1), synthetic_cell(2, planned=40, undispatched=20)])
    short = synthetic_cell(1).model_dump()
    short["members"][0]["threads"] = 1
    with pytest.raises(ValidationError, match="thread budget"):
        synthetic_study(cells=[Cell.model_validate(short), synthetic_cell(2)])


def test_recall_must_agree_with_the_independent_reference():
    wrong = [Reference(probe=p, ids=list(range(p * 100 + 5, p * 100 + 15))) for p in PLAN.orders()[0]]
    with pytest.raises(ValidationError, match="independent exact reference"):
        synthetic_study(references=wrong)


def test_unreconciled_offered_work_is_rejected():
    cell = synthetic_cell(2).model_dump()
    cell["offered"] += 1
    with pytest.raises(ValidationError):
        Cell.model_validate(cell)
