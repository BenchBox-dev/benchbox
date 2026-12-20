from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest

from benchbox.core.tpcdi import phases
from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tpcdi.hooks import TPCDIHooks, TPCDIRuntime
from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.core.tpcdi.sources.staging import NATIVE_PROVIDER
from benchbox.utils.clock import mono_time

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
    pytest.mark.resource_heavy,
    pytest.mark.tpcdi,
]

SCALE = 0.01
BATCH = 2
MINIMUM_OVERLAPPING_READS = 20
PAUSE_BEFORE_PUBLICATION = 0.3
PAUSE_INSIDE_PUBLICATION = 0.05
PAUSE_BEFORE_COMMIT = 0.3

ATOMIC_TABLES = ("dimcustomer", "dimaccount", "prospect", "dimtrade", "factwatches")
READ_SQL = "SELECT " + ", ".join(
    f"(SELECT count(*) FROM {table}), (SELECT max(batchid) FROM {table})" for table in ATOMIC_TABLES
)
State = tuple[tuple[Any, ...], ...]


@dataclass(frozen=True)
class Engine:
    hooks: TPCDIHooks
    connection: Any
    allow_third_party_extensions: bool
    slow_the_write: Callable[[pytest.MonkeyPatch], None]


@pytest.fixture(scope="module")
def staging(tmp_path_factory) -> Path:
    output = tmp_path_factory.mktemp("native-sf0.01")
    result = TPCDIBenchmark(scale_factor=SCALE, output_dir=output).generate_source_data()
    assert result.provider == NATIVE_PROVIDER
    return result.output_dir


def read_state(hooks: TPCDIHooks, session: Any) -> State:
    (row,) = hooks.execute(session, READ_SQL).fetchall()
    return tuple((row[index], row[index + 1]) for index in range(0, len(row), 2))


def after_states(state: State, before: State, after: State) -> int:
    sides = []
    for observed, old, new in zip(state, before, after, strict=True):
        assert observed in (old, new), (
            f"a read saw rows that no committed batch contains: {state} (before {before}, after {after})"
        )
        sides.append(observed == new)
    published = sum(sides)
    assert sides == [True] * published + [False] * (len(sides) - published), (
        f"a read saw a partly applied batch: {state}"
    )
    return published


def run_with_concurrent_reader(engine: Engine, staging: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[int, int, int]:
    hooks, connection = engine.hooks, engine.connection
    profile = profile_for(hooks.platform)
    assert profile is not None
    runtime = TPCDIRuntime(profile, hooks)
    phases.run_initialization(connection, runtime=runtime)
    phases.run_historical_load(
        hooks.writer_session(connection),
        staging,
        allow_third_party_extensions=engine.allow_third_party_extensions,
        runtime=runtime,
    )
    session = hooks.visibility_session(connection)
    window: list[float] = []
    failures: list[BaseException] = []

    def write() -> None:
        try:
            window.append(mono_time())
            phases.run_incremental_update(
                hooks.writer_session(connection), staging, BATCH, runtime=replace(runtime, visibility_active=True)
            )
        except BaseException as error:
            failures.append(error)
        finally:
            window.append(mono_time())

    try:
        before = read_state(hooks, session)
        engine.slow_the_write(monkeypatch)
        writer = threading.Thread(target=write)
        reads: list[tuple[float, float, State]] = []
        writer.start()
        while writer.is_alive():
            started = mono_time()
            state = read_state(hooks, session)
            reads.append((started, mono_time(), state))
        writer.join()
        assert not failures, failures
        after = read_state(hooks, session)
    finally:
        if hasattr(session, "close"):
            session.close()

    assert all(old != new for old, new in zip(before, after, strict=True)), (before, after)
    start, end = window
    overlapping = [state for began, finished, state in reads if start <= began and finished <= end]
    published = [after_states(state, before, after) for state in overlapping]
    assert len(overlapping) >= MINIMUM_OVERLAPPING_READS, f"only {len(overlapping)} reads overlapped the write"
    assert published == sorted(published)
    assert published[0] == 0
    return len(overlapping), len(set(published)), len(reads)


def pause_before_publication(hooks: TPCDIHooks, monkeypatch: pytest.MonkeyPatch) -> None:
    publish = hooks.publish

    def slow_publish(connection: Any, swaps: Any) -> None:
        time.sleep(PAUSE_BEFORE_PUBLICATION)
        publish(connection, swaps)

    monkeypatch.setattr(hooks, "publish", slow_publish)


def test_datafusion_reader_sees_only_committed_batches_while_a_shadow_swap_is_in_progress(staging, monkeypatch, capsys):
    pytest.importorskip("datafusion")
    from benchbox.platforms.datafusion import DataFusionAdapter

    adapter = DataFusionAdapter()
    connection = adapter.create_connection()
    hooks = adapter.tpcdi_hooks()

    def slow(monkeypatch: pytest.MonkeyPatch) -> None:
        pause_before_publication(hooks, monkeypatch)
        deregister = connection.deregister_table

        def deregister_slowly(table: str) -> None:
            deregister(table)
            time.sleep(PAUSE_INSIDE_PUBLICATION)

        monkeypatch.setattr(connection, "deregister_table", deregister_slowly)

    overlapping, distinct, total = run_with_concurrent_reader(
        Engine(hooks, connection, False, slow), staging, monkeypatch
    )
    with capsys.disabled():
        print(
            f"\ndatafusion: {overlapping} reads overlapped the write, {distinct} states observed, {total} reads in all"
        )


def test_clickhouse_local_reader_sees_only_committed_batches_while_a_shadow_swap_is_in_progress(
    staging, tmp_path, monkeypatch, capsys
):
    pytest.importorskip("chdb")
    from benchbox.platforms.clickhouse_local import ClickHouseLocalAdapter

    adapter = ClickHouseLocalAdapter(database_path=str(tmp_path / "db"))
    connection = adapter.create_connection()
    hooks = adapter.tpcdi_hooks()

    def slow(monkeypatch: pytest.MonkeyPatch) -> None:
        pause_before_publication(hooks, monkeypatch)
        execute = connection.execute

        def execute_slowly(sql: str, *args: Any, **kwargs: Any) -> Any:
            result = execute(sql, *args, **kwargs)
            if sql.startswith("EXCHANGE TABLES"):
                time.sleep(PAUSE_INSIDE_PUBLICATION)
            return result

        monkeypatch.setattr(connection, "execute", execute_slowly)

    try:
        overlapping, distinct, total = run_with_concurrent_reader(
            Engine(hooks, connection, False, slow), staging, monkeypatch
        )
    finally:
        connection.close()
    with capsys.disabled():
        print(
            f"\nclickhouse-local: {overlapping} reads overlapped the write, {distinct} states observed, {total} reads in all"
        )


def test_duckdb_reader_sees_only_committed_batches_while_a_transaction_is_in_progress(
    staging, tmp_path, monkeypatch, capsys
):
    pytest.importorskip("duckdb")
    from benchbox.platforms.duckdb import DuckDBAdapter

    adapter = DuckDBAdapter(database_path=str(tmp_path / "tpcdi.duckdb"), allow_third_party_extensions=True)
    connection = adapter.create_connection()
    hooks = adapter.tpcdi_hooks()

    def slow(monkeypatch: pytest.MonkeyPatch) -> None:
        execute = hooks.execute

        def execute_slowly(connection: Any, sql: str, parameters: Any = None) -> Any:
            if sql.strip().upper().startswith("COMMIT"):
                time.sleep(PAUSE_BEFORE_COMMIT)
            return execute(connection, sql, parameters)

        monkeypatch.setattr(hooks, "execute", execute_slowly)

    try:
        overlapping, distinct, total = run_with_concurrent_reader(
            Engine(hooks, connection, True, slow), staging, monkeypatch
        )
    finally:
        connection.close()
    with capsys.disabled():
        print(f"\nduckdb: {overlapping} reads overlapped the write, {distinct} states observed, {total} reads in all")
