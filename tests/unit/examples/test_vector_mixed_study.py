from __future__ import annotations

import os

import duckdb
import pytest

from benchbox.core.query_catalog_base import QuerySkippedError
from benchbox.core.vector_search.ann import load_vss
from examples.use_cases import vector_mixed_study as mixed

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_reader_never_observes_cancelled_write():
    with duckdb.connect() as db, db.cursor() as reader:
        db.execute("CREATE TABLE benchbox_vector_ann(id INT, embedding FLOAT[2], category VARCHAR)")
        with pytest.raises(InterruptedError), mixed.transaction(db):
            mixed._mutate(db, "insert", {1: [1, 0]})
            mixed._visible(reader, {})
            raise InterruptedError
        mixed._visible(reader, {})
        with mixed.transaction(db):
            mixed._mutate(db, "insert", {1: [1, 0]})
        with pytest.raises(ValueError, match="disagrees"):
            mixed._visible(reader, {})
        mixed._visible(reader, {-1: ([1, 0], "category_01")})


@pytest.mark.parametrize("kind", ["insert", "replace", "metadata"])
def test_missing_committed_probe_fails_even_when_the_other_nine_neighbors_match(kind):
    with pytest.raises(ValueError, match="not retrieved"):
        mixed.Operation(
            kind=kind,
            checkpoint=1,
            latency_ms=1,
            commit_ms=0.4,
            visibility_upper_ms=2,
            reference=[-1, *range(9)],
            neighbors=list(range(10)),
        )


def test_stale_deleted_neighbor_is_not_just_a_recall_miss():
    with pytest.raises(ValueError, match="Deleted neighbor"):
        mixed.Operation(
            kind="delete",
            checkpoint=4,
            latency_ms=1,
            commit_ms=0.5,
            visibility_upper_ms=2,
            reference=list(range(10)),
            neighbors=list(range(-1, 9)),
        )


@pytest.mark.parametrize("checkpoint", [2, 3, 4])
def test_inflight_read_must_retain_previous_committed_match(checkpoint):
    with pytest.raises(ValueError, match="previously committed"):
        mixed.Operation(
            kind="read",
            checkpoint=checkpoint,
            latency_ms=1,
            reference=[mixed.KEY, *range(9)],
            neighbors=list(range(10)),
        )


def test_incomplete_work_is_never_ranked_as_a_read_only_run():
    op = mixed.Operation(
        kind="read", checkpoint=1, latency_ms=1, reference=list(range(10)), neighbors=list(range(1, 11))
    )
    with pytest.raises(ValueError, match="Incomplete"):
        mixed.Trial(name="read", wall_ms=20, index_build_ms=100, operations=[op] * 4)
    trial = mixed.Trial(
        name="read",
        wall_ms=20,
        index_build_ms=100,
        operations=[op.model_copy(update={"checkpoint": i}) for i in range(1, 5)],
    )
    summary = trial.summary()
    assert summary["engine_ms"] == 4
    assert summary["operations_per_engine_second"] == 1000
    assert summary["by_operation"]["read"]["per_engine_second"] == 1000
    assert summary["by_operation"]["read"]["mean_snapshot_recall"] == 0.9
    assert summary["max_visibility_upper_ms"] is None


def test_mixed_rates_exclude_validation_and_count_commit_once():
    operations = []
    for checkpoint, kind in mixed.schedule("balanced"):
        write = kind != "read"
        ids = [mixed.KEY, *range(9)] if kind in ("insert", "replace", "metadata") else list(range(10))
        operations.append(
            mixed.Operation(
                kind=kind,
                checkpoint=checkpoint,
                latency_ms=3 if write else 1,
                commit_ms=1 if write else None,
                visibility_upper_ms=25 if write else None,
                reference=ids,
                neighbors=ids,
            )
        )
    trial = mixed.Trial(name="balanced", wall_ms=250, index_build_ms=300, operations=operations)
    summary = trial.summary()
    assert summary["engine_ms"] == 16
    assert summary["operations_per_engine_second"] == 500
    assert summary["by_operation"]["read"]["per_engine_second"] == 250
    assert summary["by_operation"]["insert"]["per_engine_second"] == 62.5


def test_metadata_and_vector_replacement_become_visible_only_after_commit():
    with duckdb.connect() as db, db.cursor() as reader:
        db.execute("CREATE TABLE benchbox_vector_ann(id INT, embedding FLOAT[2], category VARCHAR)")
        probes = {1: [1, 0], 2: [0, 1]}
        state = {}
        for kind in mixed.WRITES:
            with mixed.transaction(db):
                mixed._mutate(db, kind, probes)
                mixed._visible(reader, state)
            if kind == "delete":
                state.clear()
            else:
                state[-1] = (
                    probes[1 if kind == "insert" else 2],
                    "category_02" if kind == "metadata" else "category_01",
                )
            with mixed.transaction(reader):
                mixed._visible(reader, state)
        assert reader.execute("SELECT count(*) FROM benchbox_vector_ann").fetchone() == (0,)


def test_write_conflict_and_failed_insert_restore_original_metadata(monkeypatch):
    with duckdb.connect() as writer, writer.cursor() as reader:
        writer.execute("CREATE TABLE benchbox_vector_ann(id INT, embedding FLOAT[2] NOT NULL, category VARCHAR)")
        writer.execute("INSERT INTO benchbox_vector_ann VALUES (7,[1,0],'original')")
        seen = []

        def check_final_snapshot(client, state, probe, vector):
            mixed._visible(client, state)
            seen.append((probe, vector))

        monkeypatch.setattr(mixed, "lookup", check_final_snapshot)
        outcomes = mixed._controls(reader, writer, {7: ([1, 0], "original")}, {1: [0, 1]})
        assert outcomes == ["rollback", "failed-write", "conflict", "cancel"]
        assert seen == [(1, [0, 1])]
        assert reader.execute("SELECT id, category FROM benchbox_vector_ann").fetchall() == [(7, "original")]


def test_indexed_transaction_schedule_restarts_from_unchanged_inputs():
    import random

    config = (
        {"extension_directory": os.environ["DUCKDB_EXTENSION_DIRECTORY"]}
        if "DUCKDB_EXTENSION_DIRECTORY" in os.environ
        else {}
    )
    with duckdb.connect(config=config) as db:
        try:
            load_vss(db)
        except QuerySkippedError as exc:
            pytest.skip(str(exc))
        rng = random.Random(42)
        db.execute(
            "CREATE TABLE vectors AS SELECT row_number() OVER () AS id, v::FLOAT[64] AS embedding, "
            "'original' AS category FROM (SELECT unnest(?) AS v)",
            [[[rng.uniform(-1, 1) for _ in range(64)] for _ in range(256)]],
        )
        db.execute(
            "CREATE TABLE vector_queries AS SELECT id AS query_id, embedding AS query_vector FROM vectors WHERE id<=2"
        )
        db.execute("DELETE FROM vectors WHERE id<=2")
        state = {i: (list(v), c) for i, v, c in db.execute("SELECT * FROM vectors").fetchall()}
        probes = {i: list(v) for i, v in db.execute("SELECT * FROM vector_queries").fetchall()}
        for name in ("balanced", "read-heavy"):
            trial, _ = mixed.trial(db, name, state, probes)
            restored = mixed.Trial.model_validate_json(trial.model_dump_json())
            assert restored.summary()["completed"]["read"] == (4 if name == "balanced" else 12)
            assert restored.summary()["max_visibility_upper_ms"] is not None
            writes = [op for op in restored.operations if op.kind != "read"]
            assert [mixed.KEY in op.neighbors for op in writes] == [True, True, True, False]
            assert db.execute("SELECT count(*) FROM vectors").fetchone() == (254,)


def test_failed_measurement_removes_the_experimental_copy(monkeypatch):
    config = (
        {"extension_directory": os.environ["DUCKDB_EXTENSION_DIRECTORY"]}
        if "DUCKDB_EXTENSION_DIRECTORY" in os.environ
        else {}
    )
    with duckdb.connect(config=config) as db:
        try:
            load_vss(db)
        except QuerySkippedError as exc:
            pytest.skip(str(exc))
        db.execute(
            "CREATE TABLE vectors AS SELECT 1 id, array_resize([1],64,0)::FLOAT[64] embedding,'original' category"
        )

        def interrupted(*args):
            raise InterruptedError

        monkeypatch.setattr(mixed, "_read", interrupted)
        with pytest.raises(InterruptedError):
            mixed.trial(db, "balanced", {1: ([1] + [0] * 63, "original")}, {1: [0, 1] + [0] * 62})
        assert db.execute("SELECT id, category FROM vectors").fetchall() == [(1, "original")]
        assert (
            db.execute("SELECT table_name FROM duckdb_tables() WHERE table_name='benchbox_vector_ann'").fetchall() == []
        )
