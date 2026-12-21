from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest

from benchbox.core.tpcdi import phases
from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tpcdi.etl import apply
from benchbox.core.tpcdi.hooks import TPCDIHooks, TPCDIRuntime
from benchbox.core.tpcdi.platform_profile import profile_for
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
PARK_TIMEOUT_SECONDS = 120

CURRENT_ROWS = "sum(CASE WHEN iscurrent THEN 1 ELSE 0 END)"
FINGERPRINTS = {
    "dimcustomer": ("count(*)", "max(batchid)", CURRENT_ROWS, "count(enddate)"),
    "dimaccount": ("count(*)", "max(batchid)", CURRENT_ROWS, "count(enddate)"),
    "prospect": ("count(*)", "max(batchid)", "sum(sk_updatedateid)"),
    "dimtrade": ("count(*)", "max(batchid)", "count(sk_closedateid)", "sum(coalesce(sk_closedateid, 0))"),
    "factwatches": (
        "count(*)",
        "max(batchid)",
        "count(sk_dateid_dateremoved)",
        "sum(coalesce(sk_dateid_dateremoved, 0))",
    ),
}
State = tuple[tuple[Any, ...], ...]


def read_sql() -> str:
    columns, sources = [], []
    for table, expressions in FINGERPRINTS.items():
        names = [f"{table}_{index}" for index in range(len(expressions))]
        columns.extend(f"{table}_state.{name}" for name in names)
        projection = ", ".join(f"{expression} AS {name}" for expression, name in zip(expressions, names, strict=True))
        sources.append(f"(SELECT {projection} FROM {table}) AS {table}_state")
    return f"SELECT {', '.join(columns)} FROM {', '.join(sources)}"


READ_SQL = read_sql()


def split(row: tuple[Any, ...]) -> State:
    groups, offset = [], 0
    for expressions in FINGERPRINTS.values():
        groups.append(tuple(row[offset : offset + len(expressions)]))
        offset += len(expressions)
    return tuple(groups)


@dataclass(frozen=True)
class Read:
    started: float
    finished: float
    state: State
    parked: bool


class Park:
    def __init__(self) -> None:
        self.parked = threading.Event()
        self.released = threading.Semaphore(0)
        self.arrivals = 0

    def arrive(self) -> None:
        self.arrivals += 1
        self.parked.set()
        if not self.released.acquire(timeout=PARK_TIMEOUT_SECONDS):
            raise TimeoutError("the reader never released the parked write")


@dataclass(frozen=True)
class Observation:
    reads: tuple[Read, ...]
    window: tuple[float, float]
    before: State
    after: State
    arrivals: int

    @property
    def overlapping(self) -> list[Read]:
        start, end = self.window
        return [read for read in self.reads if start <= read.started and read.finished <= end]

    def published(self, state: State) -> int:
        count = 0
        for observed, old, new in zip(state, self.before, self.after, strict=True):
            assert observed in (old, new), (
                f"a read saw rows that neither the state before nor the state after the step contains: "
                f"{state} (before {self.before}, after {self.after})"
            )
            count += observed == new
        return count


def run_reads(
    write: Callable[[], None], read: Callable[[], State], park: Park | None, minimum_parked_reads: int
) -> tuple[list[Read], tuple[float, float], list[BaseException]]:
    window: list[float] = []
    failures: list[BaseException] = []

    def target() -> None:
        try:
            window.append(mono_time())
            write()
        except BaseException as error:
            failures.append(error)
        finally:
            window.append(mono_time())

    reads: list[Read] = []

    def record(parked: bool) -> None:
        started = mono_time()
        state = read()
        reads.append(Read(started, mono_time(), state, parked))

    writer = threading.Thread(target=target)
    writer.start()
    first_park = True
    while writer.is_alive():
        if park is not None and park.parked.is_set():
            for _ in range(minimum_parked_reads if first_park else 1):
                record(True)
            first_park = False
            park.parked.clear()
            park.released.release()
        else:
            record(False)
    writer.join()
    return reads, (window[0], window[1]), failures


def observe(
    write: Callable[[], None],
    read: Callable[[], State],
    park: Park | None,
    *,
    minimum_parked_reads: int = MINIMUM_OVERLAPPING_READS,
) -> Observation:
    before = read()
    reads, window, failures = run_reads(write, read, park, minimum_parked_reads)
    assert not failures, failures
    return Observation(tuple(reads), window, before, read(), park.arrivals if park else 0)


def assert_each_step_is_seen_only_before_or_after(observation: Observation) -> list[int]:
    assert all(old != new for old, new in zip(observation.before, observation.after, strict=True)), (
        observation.before,
        observation.after,
    )
    overlapping = observation.overlapping
    assert len(overlapping) >= MINIMUM_OVERLAPPING_READS, f"only {len(overlapping)} reads overlapped the write"
    published = [observation.published(read.state) for read in overlapping]
    steps = len(observation.before)
    first_park = [read for read in overlapping if read.parked][:MINIMUM_OVERLAPPING_READS]
    assert len(first_park) == MINIMUM_OVERLAPPING_READS
    assert all(read.state == observation.before for read in first_park)
    assert published == sorted(published)
    prefix_shaped = [
        [state == new for state, new in zip(read.state, observation.after, strict=True)] for read in overlapping
    ]
    for sides in prefix_shaped:
        done = sum(sides)
        assert sides == [True] * done + [False] * (steps - done), f"a read saw steps applied out of order: {sides}"
    return published


def report(capsys: Any, engine: str, observation: Observation, published: list[int]) -> None:
    steps = len(observation.before)
    mixed = sorted({count for count in published if 0 < count < steps})
    with capsys.disabled():
        print(
            f"\n{engine}: {len(observation.overlapping)} reads overlapped the write "
            f"({sum(read.parked for read in observation.overlapping)} while the write was parked before a "
            f"publication); "
            f"{observation.arrivals} publications; steps applied seen by reads: {sorted(set(published))}; "
            f"mixed-step read of one batch observed: {bool(mixed)}"
        )


@pytest.fixture(scope="module")
def staging(tmp_path_factory) -> Path:
    output = tmp_path_factory.mktemp("native-sf0.01")
    result = TPCDIBenchmark(scale_factor=SCALE, output_dir=output).generate_source_data()
    return result.output_dir


@dataclass(frozen=True)
class Warehouse:
    hooks: TPCDIHooks
    connection: Any
    runtime: TPCDIRuntime
    session: Any

    def read(self) -> State:
        (row,) = self.hooks.execute(self.session, READ_SQL).fetchall()
        return split(tuple(row))

    def write(self, staging: Path) -> Callable[[], None]:
        return lambda: phases.run_incremental_update(
            self.hooks.writer_session(self.connection),
            staging,
            BATCH,
            runtime=replace(self.runtime, visibility_active=True),
        )


@contextmanager
def loaded_warehouse(hooks: TPCDIHooks, connection: Any, staging: Path, *, extensions: bool) -> Iterator[Warehouse]:
    profile = profile_for(hooks.platform)
    assert profile is not None
    runtime = TPCDIRuntime(profile, hooks)
    phases.run_initialization(connection, runtime=runtime)
    phases.run_historical_load(
        hooks.writer_session(connection), staging, allow_third_party_extensions=extensions, runtime=runtime
    )
    session = hooks.visibility_session(connection)
    try:
        yield Warehouse(hooks, connection, runtime, session)
    finally:
        if hasattr(session, "close"):
            session.close()


def park_before_publication(hooks: TPCDIHooks, park: Park, monkeypatch: pytest.MonkeyPatch) -> None:
    publish = hooks.publish

    def parked_publish(connection: Any, swaps: Any) -> None:
        park.arrive()
        publish(connection, swaps)

    monkeypatch.setattr(hooks, "publish", parked_publish)


def park_before_commit(hooks: TPCDIHooks, park: Park, monkeypatch: pytest.MonkeyPatch) -> None:
    execute = hooks.execute

    def parked_execute(connection: Any, sql: str, parameters: Any = None) -> Any:
        if sql.strip().upper().startswith("COMMIT"):
            park.arrive()
        return execute(connection, sql, parameters)

    monkeypatch.setattr(hooks, "execute", parked_execute)


def datafusion() -> tuple[TPCDIHooks, Any]:
    pytest.importorskip("datafusion")
    from benchbox.platforms.datafusion import DataFusionAdapter

    adapter = DataFusionAdapter()
    return adapter.tpcdi_hooks(), adapter.create_connection()


def clickhouse_local(tmp_path: Path) -> tuple[TPCDIHooks, Any]:
    pytest.importorskip("chdb")
    from benchbox.platforms.clickhouse_local import ClickHouseLocalAdapter

    adapter = ClickHouseLocalAdapter(database_path=str(tmp_path / "db"))
    return adapter.tpcdi_hooks(), adapter.create_connection()


def duckdb_engine(tmp_path: Path) -> tuple[TPCDIHooks, Any]:
    pytest.importorskip("duckdb")
    from benchbox.platforms.duckdb import DuckDBAdapter

    adapter = DuckDBAdapter(database_path=str(tmp_path / "tpcdi.duckdb"), allow_third_party_extensions=True)
    return adapter.tpcdi_hooks(), adapter.create_connection()


def test_datafusion_reader_sees_each_step_only_before_or_after_a_shadow_swap(staging, monkeypatch, capsys):
    hooks, connection = datafusion()
    park = Park()
    with loaded_warehouse(hooks, connection, staging, extensions=False) as warehouse:
        park_before_publication(hooks, park, monkeypatch)
        observation = observe(warehouse.write(staging), warehouse.read, park)
    report(capsys, "datafusion", observation, assert_each_step_is_seen_only_before_or_after(observation))


def test_clickhouse_local_reader_sees_each_step_only_before_or_after_a_shadow_swap(
    staging, tmp_path, monkeypatch, capsys
):
    hooks, connection = clickhouse_local(tmp_path)
    park = Park()
    try:
        with loaded_warehouse(hooks, connection, staging, extensions=False) as warehouse:
            park_before_publication(hooks, park, monkeypatch)
            observation = observe(warehouse.write(staging), warehouse.read, park)
    finally:
        connection.close()
    report(capsys, "clickhouse-local", observation, assert_each_step_is_seen_only_before_or_after(observation))


def test_duckdb_reader_sees_each_step_only_before_or_after_a_transaction(staging, tmp_path, monkeypatch, capsys):
    hooks, connection = duckdb_engine(tmp_path)
    park = Park()
    try:
        with loaded_warehouse(hooks, connection, staging, extensions=True) as warehouse:
            park_before_commit(hooks, park, monkeypatch)
            observation = observe(warehouse.write(staging), warehouse.read, park)
    finally:
        connection.close()
    report(capsys, "duckdb", observation, assert_each_step_is_seen_only_before_or_after(observation))


def failing_write(warehouse: Warehouse, staging: Path) -> None:
    with pytest.raises(RuntimeError, match="injected"):
        warehouse.write(staging)()


def test_datafusion_failed_publication_leaves_the_state_unchanged(staging, monkeypatch):
    hooks, connection = datafusion()
    with loaded_warehouse(hooks, connection, staging, extensions=False) as warehouse:
        before = warehouse.read()
        register = connection.register_table
        failed = []

        def register_once_then_fail(name: str, provider: Any) -> None:
            if not failed:
                failed.append(name)
                raise RuntimeError("injected publication failure")
            register(name, provider)

        monkeypatch.setattr(connection, "register_table", register_once_then_fail)
        failing_write(warehouse, staging)
        assert failed
        assert warehouse.read() == before


def test_clickhouse_local_failed_publication_leaves_the_state_unchanged(staging, tmp_path, monkeypatch):
    hooks, connection = clickhouse_local(tmp_path)
    try:
        with loaded_warehouse(hooks, connection, staging, extensions=False) as warehouse:
            before = warehouse.read()
            execute = connection.execute
            failed = []

            def exchange_fails_once(sql: str, *args: Any, **kwargs: Any) -> Any:
                if sql.startswith("EXCHANGE TABLES") and not failed:
                    failed.append(sql)
                    raise RuntimeError("injected publication failure")
                return execute(sql, *args, **kwargs)

            monkeypatch.setattr(connection, "execute", exchange_fails_once)
            failing_write(warehouse, staging)
            assert failed
            assert warehouse.read() == before
    finally:
        connection.close()


def test_duckdb_failed_transaction_leaves_the_state_unchanged(staging, tmp_path, monkeypatch):
    hooks, connection = duckdb_engine(tmp_path)
    try:
        with loaded_warehouse(hooks, connection, staging, extensions=True) as warehouse:
            before = warehouse.read()
            failed = []

            def fail(*args: Any, **kwargs: Any) -> None:
                failed.append(True)
                raise RuntimeError("injected statement failure")

            monkeypatch.setattr(apply, "execute_statements", fail)
            failing_write(warehouse, staging)
            assert failed
            assert warehouse.read() == before
    finally:
        connection.close()


def test_polars_delta_reader_mix_of_tables_from_one_batch_is_reported(staging, tmp_path, monkeypatch, capsys):
    pytest.importorskip("polars")
    pytest.importorskip("deltalake")
    pytest.importorskip("duckdb")
    from benchbox.core.tpcdi.dataframe.power import PowerRun

    run = PowerRun(staging, tmp_path / "delta")
    park = Park()
    try:
        run.initialize()
        run.historical()
        session = run.session.visibility_session()

        def read() -> State:
            (row,) = session.execute(READ_SQL).fetchall()
            return split(tuple(row))

        write = run.delta.write
        commits = {"active": False}

        def parked_write(table: str, frame: Any, *, append: bool = False) -> None:
            write(table, frame, append=append)
            if commits["active"]:
                park.arrive()

        monkeypatch.setattr(run.delta, "write", parked_write)

        def incremental() -> None:
            commits["active"] = True
            run.incremental(BATCH)

        observation = observe(incremental, read, park, minimum_parked_reads=1)
        session.close()
    finally:
        run.close()
    overlapping = observation.overlapping
    published = [observation.published(read.state) for read in overlapping]
    steps = len(observation.before)
    mixed = sorted({count for count in published if 0 < count < steps})
    with capsys.disabled():
        print(
            f"\npolars-delta: {len(overlapping)} reads overlapped the commit, {observation.arrivals} table commits; "
            f"tables new in a read: {sorted(set(published))}; mixed-table read of one batch observed: {bool(mixed)}"
        )
