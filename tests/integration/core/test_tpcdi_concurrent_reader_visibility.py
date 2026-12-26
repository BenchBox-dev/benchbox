from __future__ import annotations

import functools
import os
import re
import shutil
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest

from benchbox.core.tpcdi import phases
from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tpcdi.etl import apply, staging as staging_module
from benchbox.core.tpcdi.etl.ingest_spec import parse_ingest_spec
from benchbox.core.tpcdi.etl.render import render_sql
from benchbox.core.tpcdi.etl.staging import ETL_DIR
from benchbox.core.tpcdi.hooks import TPCDIHooks, TPCDIRuntime
from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.core.tpcdi.schema import TABLES
from benchbox.utils.clock import mono_time
from tests.utilities.optional_engines import require_pyspark

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
    pytest.mark.resource_heavy,
    pytest.mark.tpcdi,
]

DATAFRAME_ENGINES = ["polars", "datafusion", "pandas", "dask", "pyspark"]

SCALE = 0.01
BATCH = 2
MINIMUM_OVERLAPPING_READS = 20
EXCHANGE_READS = 8_000
EXCHANGE_READERS = 4
PARK_TIMEOUT_SECONDS = 120

CURRENT_ROWS = "sum(CASE WHEN iscurrent THEN 1 ELSE 0 END)"
FINGERPRINTS = {
    "dimcustomer": ("count(*)", "max(batchid)", CURRENT_ROWS, "count(enddate)"),
    "dimaccount": ("count(*)", "max(batchid)", CURRENT_ROWS, "count(enddate)"),
    "prospect": ("count(*)", "max(batchid)", "sum(sk_updatedateid)"),
    "dimtrade": ("count(*)", "max(batchid)", "count(sk_closedateid)", "sum(coalesce(sk_closedateid, 0))"),
    "factcashbalances": ("count(*)", "max(batchid)", "sum(cash)"),
    "factholdings": ("count(*)", "max(batchid)", "sum(currentholding)"),
    "factwatches": (
        "count(*)",
        "max(batchid)",
        "count(sk_dateid_dateremoved)",
        "sum(coalesce(sk_dateid_dateremoved, 0))",
    ),
    "factmarkethistory": ("count(*)", "max(batchid)"),
}
DEPENDENCIES = (
    ("dimaccount", "sk_customerid", "dimcustomer"),
    ("dimtrade", "sk_customerid", "dimcustomer"),
    ("dimtrade", "sk_accountid", "dimaccount"),
    ("factcashbalances", "sk_customerid", "dimcustomer"),
    ("factcashbalances", "sk_accountid", "dimaccount"),
    ("factholdings", "sk_customerid", "dimcustomer"),
    ("factholdings", "sk_accountid", "dimaccount"),
    ("factwatches", "sk_customerid", "dimcustomer"),
)
SERVERS = {
    "postgresql": {"host": "localhost", "port": 5432, "username": "benchbox", "password": "benchbox"},
    "cedardb": {"host": "localhost", "port": 5435, "username": "benchbox", "password": "Benchbox1!"},
}
SERVER_DATABASE = "tpcdi_reader_visibility"
MARKER = "reader-marker"
MARKER_INSERT = (
    f"INSERT INTO dimessages SELECT messagedateandtime, batchid, '{MARKER}', messagetext, messagetype, messagedata "
    "FROM dimessages LIMIT 1"
)
State = tuple[tuple[Any, ...], ...]
Query = Callable[[str], tuple[Any, ...]]


@pytest.fixture(autouse=True)
def own_spark_environment(spark_runtime_environment):
    return None


def read_state(query: Query) -> State:
    states = {table: query(f"SELECT {', '.join(FINGERPRINTS[table])} FROM {table}") for table in reversed(FINGERPRINTS)}
    return tuple(states[table] for table in FINGERPRINTS)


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
    spell: Callable[[str], str] = str

    def query(self, sql: str) -> tuple[Any, ...]:
        (row,) = self.hooks.execute(self.session, self.spell(sql)).fetchall()
        return tuple(row)

    def unlocked_query(self, sql: str) -> tuple[Any, ...]:
        (row,) = getattr(self.session, "client", self.session).execute(sql).fetchall()
        return tuple(row)

    def read(self) -> State:
        return read_state(self.query)

    def write(self, staging: Path) -> Callable[[], None]:
        return lambda: phases.run_incremental_update(
            self.hooks.writer_session(self.connection),
            staging,
            BATCH,
            runtime=replace(self.runtime, visibility_active=True),
        )


SHAPE_CHECKED_PLATFORMS = frozenset(
    {
        "clickhouse-local",
        "clickhouse-server",
        "databend",
        "datafusion",
        "duckdb",
        "ducklake",
        "gizmosql",
        "hardcharger",
        "velox",
    }
)
PREPARING_PLATFORMS = frozenset({"duckdb", "ducklake", "gizmosql", "hardcharger"})
PREPARED_TABLE = "DimAccount"


def table_shapes(hooks: TPCDIHooks, session: Any) -> dict[str, list[tuple[Any, ...]]]:
    if hooks.platform not in SHAPE_CHECKED_PLATFORMS:
        return {}
    spell = str.lower if hooks.platform.startswith("clickhouse") else str
    return {
        table: [tuple(row) for row in hooks.execute(session, f"DESCRIBE {spell(table)}").fetchall()] for table in TABLES
    }


@contextmanager
def loaded_warehouse(
    hooks: TPCDIHooks, connection: Any, staging: Path, *, spell: Callable[[str], str] = str
) -> Iterator[Warehouse]:
    profile = profile_for(hooks.platform)
    assert profile is not None
    runtime = TPCDIRuntime(profile, hooks)
    phases.run_initialization(connection, runtime=runtime)
    phases.run_historical_load(hooks.writer_session(connection), staging, runtime=runtime)
    session = hooks.visibility_session(connection)
    try:
        before = table_shapes(hooks, session)
        prepare = hooks.platform in PREPARING_PLATFORMS
        if prepare:
            hooks.execute(session, f"PREPARE shape_probe AS SELECT * FROM {PREPARED_TABLE}")
        yield Warehouse(hooks, connection, runtime, session, spell)
        after = table_shapes(hooks, session)
        changed = [
            (table, old[:3], new[:3])
            for table in before
            for old, new in zip(before[table], after[table], strict=True)
            if old != new
        ]
        assert not changed, f"{len(changed)} columns changed: {changed[:12]}"
        if prepare:
            assert hooks.execute(session, "EXECUTE shape_probe").fetchall()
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

    adapter = DuckDBAdapter(database_path=str(tmp_path / "tpcdi.duckdb"))
    return adapter.tpcdi_hooks(), adapter.create_connection()


@pytest.fixture(scope="module")
def trino_staging() -> Iterator[Path]:
    mounted = os.environ.get("BENCHBOX_DATA_DIR")
    if not mounted:
        if os.environ.get("BENCHBOX_REQUIRE_TRINO"):
            pytest.fail("BENCHBOX_DATA_DIR must name the directory mounted into the Trino server")
        pytest.skip("BENCHBOX_DATA_DIR does not name a directory mounted into a Trino server")
    output = Path(mounted) / f"tpcdi-reader-{uuid.uuid4().hex}"
    output.mkdir()
    try:
        yield TPCDIBenchmark(scale_factor=SCALE, output_dir=output).generate_source_data().output_dir
    finally:
        shutil.rmtree(output, ignore_errors=True)


def trino_engine() -> tuple[TPCDIHooks, Any]:
    trino = pytest.importorskip("trino")
    from benchbox.platforms.trino import TrinoAdapter

    probe = trino.dbapi.connect(host="localhost", port=18080, user="benchbox", catalog="iceberg")
    try:
        probe.cursor().execute("SELECT 1").fetchall()
    except (trino.exceptions.TrinoConnectionError, trino.exceptions.HttpError) as error:
        if os.environ.get("BENCHBOX_REQUIRE_TRINO"):
            raise
        pytest.skip(f"no trino server: {error}")
    finally:
        probe.close()
    adapter = TrinoAdapter(port=18080, catalog="iceberg", schema="tpcdi_reader", source_catalog="hive")
    return adapter.tpcdi_hooks(), adapter.create_connection()


def ducklake_engine(tmp_path: Path) -> tuple[TPCDIHooks, Any]:
    pytest.importorskip("duckdb")
    from benchbox.platforms.ducklake import DuckLakeAdapter

    adapter = DuckLakeAdapter(
        metadata_path=str(tmp_path / "lake.ducklake"),
        data_path=str(tmp_path / "lake_data"),
    )
    return adapter.tpcdi_hooks(), adapter.create_connection()


def hardcharger_engine() -> tuple[TPCDIHooks, Any]:
    from benchbox.core.tpcdi.ci_cells import CI_PLATFORM_OPTIONS
    from benchbox.platforms.hardcharger import HardchargerAdapter

    options = dict(option.split("=", 1) for option in CI_PLATFORM_OPTIONS["hardcharger"])
    adapter = HardchargerAdapter(**options)
    try:
        connection = adapter.create_connection()
    except Exception as error:
        if os.environ.get("BENCHBOX_REQUIRE_HARDCHARGER"):
            raise
        pytest.skip(f"no Hardcharger server: {error}")
    return adapter.tpcdi_hooks(), connection


def gizmosql_engine() -> tuple[TPCDIHooks, Any]:
    from benchbox.core.tpcdi.ci_cells import CI_PLATFORM_OPTIONS
    from benchbox.platforms.gizmosql import GizmoSQLAdapter

    options = dict(option.split("=", 1) for option in CI_PLATFORM_OPTIONS["gizmosql"])
    adapter = GizmoSQLAdapter(**options)
    try:
        connection = adapter.create_connection()
    except Exception as error:
        if os.environ.get("BENCHBOX_REQUIRE_GIZMOSQL"):
            raise
        pytest.skip(f"no GizmoSQL server: {error}")
    return adapter.tpcdi_hooks(), connection


def server_engine(platform: str) -> tuple[TPCDIHooks, Any]:
    psycopg = pytest.importorskip("psycopg")
    from benchbox.core.platform_registry import PlatformRegistry

    server = SERVERS[platform]
    try:
        admin = psycopg.connect(
            host=server["host"],
            port=server["port"],
            user=server["username"],
            password=server["password"],
            dbname="benchbox_test",
            autocommit=True,
            connect_timeout=5,
        )
    except psycopg.OperationalError as error:
        if os.environ.get(f"BENCHBOX_REQUIRE_{platform.upper()}"):
            raise
        pytest.skip(f"no {platform} server: {error}")
    with admin:
        admin.execute(f"DROP DATABASE IF EXISTS {SERVER_DATABASE} WITH (FORCE)")
        admin.execute(f"CREATE DATABASE {SERVER_DATABASE}")
    adapter_class = PlatformRegistry.get_adapter_class(platform)
    adapter = adapter_class(**server, database=SERVER_DATABASE)
    adapter.skip_database_management = True
    return adapter.tpcdi_hooks(), adapter.create_connection()


class RecorderReentered(BaseException):
    pass


class Recorder:
    def __init__(self, query: Query, insert_marker: Callable[[], None] | None = None) -> None:
        self.query = query
        self.insert_marker = insert_marker
        self.snapshots: list[tuple[str, dict[str, tuple[Any, ...]]]] = []
        self.problems: list[str] = []
        self.markers = 0
        self.recording = False

    def __call__(self, where: str) -> None:
        if self.recording:
            raise RecorderReentered(f"{where}: the recorder's own query started another reader pass")
        self.recording = True
        try:
            self.record(where)
        finally:
            self.recording = False

    def record(self, where: str) -> None:
        states = {}
        for table in reversed(FINGERPRINTS):
            try:
                states[table] = self.query(f"SELECT {', '.join(FINGERPRINTS[table])} FROM {table}")
            except Exception as error:
                self.problems.append(f"{where}: {table} is unreadable: {error}")
        for child, column, parent in DEPENDENCIES:
            try:
                (orphans,) = self.query(
                    f"SELECT count(*) FROM {child} WHERE {column} NOT IN (SELECT {column} FROM {parent})"
                )
            except Exception as error:
                self.problems.append(f"{where}: {child} cannot be checked against {parent}: {error}")
                continue
            if orphans:
                self.problems.append(f"{where}: {orphans} {child} rows have no {parent} row for {column}")
        self.snapshots.append((where, states))
        if self.insert_marker is not None:
            try:
                self.insert_marker()
                self.markers += 1
            except Exception as error:
                self.problems.append(f"{where}: a row cannot be added to dimessages: {error}")

    def assert_every_read_followed_the_specification(self) -> None:
        assert not self.problems, "\n".join(self.problems[:20])
        before = self.snapshots[0][1]
        after = self.snapshots[-1][1]
        for table in FINGERPRINTS:
            assert after[table] != before[table], f"the batch did not change {table}"
            assert after[table][0] >= before[table][0], f"{table} lost rows"
            sides = []
            for where, states in self.snapshots:
                assert states[table] in (before[table], after[table]), f"{where}: {table} is partly applied"
                sides.append(states[table] == after[table])
            assert sides == sorted(sides), f"{table} showed rows and then lost them"
        if self.insert_marker is not None:
            (kept,) = self.query(f"SELECT count(*) FROM dimessages WHERE messagesource = '{MARKER}'")
            assert kept == self.markers, f"{self.markers - kept} of {self.markers} rows added by the reader were lost"


def test_a_recorder_that_reads_through_itself_fails_at_once():
    recorder = Recorder(lambda sql: recorder("inside a publication"))

    with pytest.raises(RecorderReentered):
        recorder("before publishing")


def record_between_steps(recorder: Recorder, monkeypatch: pytest.MonkeyPatch) -> None:
    run_prepared = staging_module.run_prepared

    def recorded(connection: Any, prepared: Any, runtime: Any, parameters: Any, **kwargs: Any) -> float:
        seconds = run_prepared(connection, prepared, runtime, parameters, **kwargs)
        recorder(f"between steps, after {kwargs['sql'].split(maxsplit=4)[:4]}")
        return seconds

    monkeypatch.setattr(staging_module, "run_prepared", recorded)


def record_inside_publication(
    hooks: TPCDIHooks, recorder: Recorder, targets: list[tuple[Any, str]], monkeypatch: pytest.MonkeyPatch
) -> list[str]:
    publish = hooks.publish
    inside: list[str] = []
    active = [False]

    def recorded_publish(connection: Any, swaps: Any) -> None:
        recorder(f"before publishing {list(swaps)}")
        active[0] = True
        try:
            publish(connection, swaps)
        finally:
            active[0] = False
        recorder(f"after publishing {list(swaps)}")

    def recorded(call: Callable[..., Any], name: str) -> Callable[..., Any]:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            result = call(*args, **kwargs)
            if active[0]:
                inside.append(name)
                recorder(f"inside publication, after {name}")
            return result

        return wrapper

    monkeypatch.setattr(hooks, "publish", recorded_publish)
    for target, name in targets:
        monkeypatch.setattr(target, name, recorded(getattr(target, name), name))
    return inside


def record_batch(warehouse: Warehouse, staging: Path, recorder: Recorder) -> None:
    recorder("before the batch")
    warehouse.write(staging)()
    recorder("after the batch")
    recorder.assert_every_read_followed_the_specification()


def test_datafusion_reader_without_the_harness_lock_follows_the_specification(staging, monkeypatch):
    hooks, connection = datafusion()
    from datafusion.catalog import Catalog, Schema

    with loaded_warehouse(hooks, connection, staging) as warehouse:
        recorder = Recorder(warehouse.unlocked_query, lambda: warehouse.session.execute(MARKER_INSERT))
        record_between_steps(recorder, monkeypatch)
        targets = [
            (connection, "deregister_table"),
            (connection, "register_table"),
            (connection, "execute"),
            (Schema, "register_table"),
            (Catalog, "register_schema"),
        ]
        inside = record_inside_publication(hooks, recorder, targets, monkeypatch)
        record_batch(warehouse, staging, recorder)
    assert inside


def test_clickhouse_local_reader_without_the_harness_lock_follows_the_specification(staging, tmp_path, monkeypatch):
    hooks, connection = clickhouse_local(tmp_path)
    try:
        with loaded_warehouse(hooks, connection, staging) as warehouse:
            recorder = Recorder(warehouse.unlocked_query, lambda: warehouse.session.client.execute(MARKER_INSERT))
            record_between_steps(recorder, monkeypatch)
            inside = record_inside_publication(hooks, recorder, [(connection, "execute")], monkeypatch)
            record_batch(warehouse, staging, recorder)
    finally:
        connection.close()
    assert inside


def test_duckdb_reader_inside_each_transaction_follows_the_specification(staging, tmp_path, monkeypatch):
    hooks, connection = duckdb_engine(tmp_path)
    try:
        with loaded_warehouse(hooks, connection, staging) as warehouse:
            recorder = Recorder(warehouse.unlocked_query, lambda: warehouse.session.execute(MARKER_INSERT))
            record_between_steps(recorder, monkeypatch)
            execute = hooks.execute

            def recorded_execute(target: Any, sql: str, parameters: Any = None) -> Any:
                result = execute(target, sql, parameters)
                if sql.lstrip().upper().startswith(("UPDATE", "INSERT")):
                    recorder(f"inside a step, after {sql.split(maxsplit=3)[:3]}")
                return result

            monkeypatch.setattr(hooks, "execute", recorded_execute)
            record_batch(warehouse, staging, recorder)
    finally:
        connection.close()


@pytest.mark.parametrize("platform", sorted(SERVERS))
def test_server_reader_inside_each_transaction_follows_the_specification(platform, staging, monkeypatch):
    hooks, connection = server_engine(platform)
    try:
        with loaded_warehouse(hooks, connection, staging) as warehouse:
            recorder = Recorder(warehouse.unlocked_query, lambda: warehouse.session.execute(MARKER_INSERT))
            record_between_steps(recorder, monkeypatch)
            execute = hooks.execute

            def recorded_execute(target: Any, sql: str, parameters: Any = None) -> Any:
                result = execute(target, sql, parameters)
                if target is not warehouse.session and sql.lstrip().upper().startswith(("UPDATE", "INSERT")):
                    recorder(f"inside a step, after {sql.split(maxsplit=3)[:3]}")
                return result

            monkeypatch.setattr(hooks, "execute", recorded_execute)
            record_batch(warehouse, staging, recorder)
    finally:
        connection.close()


def dataframe_context(engine: str) -> Any:
    pytest.importorskip(engine)
    if engine == "polars":
        from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

        return PolarsDataFrameAdapter().create_context()
    if engine == "pandas":
        from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter

        return PandasDataFrameAdapter().create_etl_context()
    if engine == "dask":
        from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter

        return DaskDataFrameAdapter().create_etl_context()
    if engine == "pyspark":
        require_pyspark()
        from benchbox.platforms.dataframe.pyspark_df import PySparkDataFrameAdapter

        return PySparkDataFrameAdapter().create_context()
    from benchbox.platforms.dataframe.datafusion_df import DataFusionDataFrameAdapter

    return DataFusionDataFrameAdapter().create_context()


@contextmanager
def delta_warehouse(engine: str, staging: Path, root: Path) -> Iterator[tuple[Any, Query]]:
    pytest.importorskip("deltalake")
    pytest.importorskip("duckdb")
    from benchbox.core.tpcdi.dataframe.power import PowerRun

    context = dataframe_context(engine)
    run = PowerRun(context, staging, root)
    session = None
    try:
        run.initialize()
        run.historical()
        session = run.session.visibility_session()

        def query(sql: str) -> tuple[Any, ...]:
            (row,) = session.execute(sql).fetchall()
            return tuple(row)

        yield run, query
    finally:
        if session is not None:
            session.close()
        run.close()
        if engine == "dask":
            context.adapter.close()


@pytest.mark.parametrize("engine", DATAFRAME_ENGINES)
def test_delta_reader_between_table_commits_follows_the_specification(engine, staging, tmp_path, monkeypatch):
    with delta_warehouse(engine, staging, tmp_path / "delta") as (run, query):
        recorder = Recorder(query)
        write = run.delta.write

        def recorded_write(table: str, frame: Any, *, append: bool = False) -> None:
            write(table, frame, append=append)
            recorder(f"after committing {table}")

        monkeypatch.setattr(run.delta, "write", recorded_write)
        recorder("before the batch")
        run.incremental(BATCH)
        recorder("after the batch")
    recorder.assert_every_read_followed_the_specification()


def test_datafusion_reader_sees_each_step_only_before_or_after_a_shadow_swap(staging, monkeypatch, capsys):
    hooks, connection = datafusion()
    park = Park()
    with loaded_warehouse(hooks, connection, staging) as warehouse:
        park_before_publication(hooks, park, monkeypatch)
        observation = observe(warehouse.write(staging), warehouse.read, park)
    report(capsys, "datafusion", observation, assert_each_step_is_seen_only_before_or_after(observation))


def test_clickhouse_local_reader_sees_each_step_only_before_or_after_a_shadow_swap(
    staging, tmp_path, monkeypatch, capsys
):
    hooks, connection = clickhouse_local(tmp_path)
    park = Park()
    try:
        with loaded_warehouse(hooks, connection, staging) as warehouse:
            park_before_publication(hooks, park, monkeypatch)
            observation = observe(warehouse.write(staging), warehouse.read, park)
    finally:
        connection.close()
    report(capsys, "clickhouse-local", observation, assert_each_step_is_seen_only_before_or_after(observation))


def test_duckdb_reader_sees_each_step_only_before_or_after_a_transaction(staging, tmp_path, monkeypatch, capsys):
    hooks, connection = duckdb_engine(tmp_path)
    park = Park()
    try:
        with loaded_warehouse(hooks, connection, staging) as warehouse:
            park_before_commit(hooks, park, monkeypatch)
            observation = observe(warehouse.write(staging), warehouse.read, park)
    finally:
        connection.close()
    report(capsys, "duckdb", observation, assert_each_step_is_seen_only_before_or_after(observation))


@pytest.mark.parametrize("platform", sorted(SERVERS))
def test_server_reader_sees_each_step_only_before_or_after_a_transaction(platform, staging, monkeypatch, capsys):
    hooks, connection = server_engine(platform)
    park = Park()
    try:
        with loaded_warehouse(hooks, connection, staging) as warehouse:
            park_before_commit(hooks, park, monkeypatch)
            observation = observe(warehouse.write(staging), warehouse.read, park)
    finally:
        connection.close()
    report(capsys, platform, observation, assert_each_step_is_seen_only_before_or_after(observation))


@pytest.mark.parametrize("engine", DATAFRAME_ENGINES)
def test_delta_reader_sees_each_step_only_before_or_after_a_commit(engine, staging, tmp_path, monkeypatch, capsys):
    park = Park()
    with delta_warehouse(engine, staging, tmp_path / "delta") as (run, query):
        write = run.delta.write
        commits = {"active": False}

        def parked_write(table: str, frame: Any, *, append: bool = False) -> None:
            if commits["active"]:
                park.arrive()
            write(table, frame, append=append)

        monkeypatch.setattr(run.delta, "write", parked_write)

        def incremental() -> None:
            commits["active"] = True
            run.incremental(BATCH)

        observation = observe(incremental, lambda: read_state(query), park)
    report(capsys, f"{engine}-delta", observation, assert_each_step_is_seen_only_before_or_after(observation))


def assert_a_failed_publication_changes_nothing(warehouse: Warehouse, staging: Path) -> None:
    before = warehouse.read()
    with pytest.raises(RuntimeError, match="injected"):
        warehouse.write(staging)()
    assert warehouse.read() == before


def test_datafusion_failed_publication_leaves_the_state_unchanged(staging, monkeypatch):
    hooks, connection = datafusion()
    from datafusion.catalog import Catalog

    with loaded_warehouse(hooks, connection, staging) as warehouse:

        def fail(*args: Any) -> None:
            raise RuntimeError("injected publication failure")

        monkeypatch.setattr(Catalog, "register_schema", fail)
        assert_a_failed_publication_changes_nothing(warehouse, staging)


def test_clickhouse_local_failed_publication_leaves_the_state_unchanged(staging, tmp_path, monkeypatch):
    hooks, connection = clickhouse_local(tmp_path)
    try:
        with loaded_warehouse(hooks, connection, staging) as warehouse:
            execute = connection.execute
            failed: list[str] = []

            def exchange_fails_once(sql: str, *args: Any, **kwargs: Any) -> Any:
                if sql.startswith("EXCHANGE TABLES") and not failed:
                    failed.append(sql)
                    raise RuntimeError("injected publication failure")
                return execute(sql, *args, **kwargs)

            monkeypatch.setattr(connection, "execute", exchange_fails_once)
            assert_a_failed_publication_changes_nothing(warehouse, staging)
    finally:
        connection.close()


def assert_a_failed_append_changes_nothing(
    warehouse: Warehouse, staging: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hooks = warehouse.hooks
    publish, execute = hooks.publish, hooks.execute
    states: list[State] = []

    def alerts() -> int:
        query = "SELECT count(*) FROM DImessages WHERE MessageType = 'Alert'"
        return execute(warehouse.connection, query).fetchone()[0]

    published_alerts = [alerts()]

    def failing_append(connection: Any, sql: str, parameters: Any = None) -> Any:
        if sql.lower().startswith("insert into dimessages select"):
            raise RuntimeError("injected publication failure")
        return execute(connection, sql, parameters)

    def publish_with_a_failing_append(connection: Any, swaps: Any) -> None:
        if "dimessages" not in {table.lower() for table in swaps}:
            publish(connection, swaps)
            published_alerts.append(alerts())
            return None
        states.append(warehouse.read())
        monkeypatch.setattr(hooks, "execute", failing_append)
        publish(connection, swaps)

    monkeypatch.setattr(hooks, "publish", publish_with_a_failing_append)
    with pytest.raises(RuntimeError, match="injected"):
        warehouse.write(staging)()
    assert warehouse.read() == states[0]
    assert alerts() == published_alerts[-1]


def fail_in_the_third_atomic_step(monkeypatch: pytest.MonkeyPatch) -> None:
    execute_statements = apply.execute_statements
    calls: list[int] = []

    def failing(*args: Any) -> None:
        execute_statements(*args)
        calls.append(len(calls))
        if len(calls) == 3:
            raise RuntimeError("injected mid-batch failure")

    monkeypatch.setattr(apply, "execute_statements", failing)


def assert_only_the_first_steps_remain(recorder: Recorder, published: int) -> None:
    assert not recorder.problems, recorder.problems
    before, after = recorder.snapshots[0][1], recorder.snapshots[-1][1]
    changed = [table for table in FINGERPRINTS if after[table] != before[table]]
    assert changed == list(FINGERPRINTS)[:published]
    assert all(after[table][0] >= before[table][0] for table in FINGERPRINTS)


def fail_mid_batch(warehouse: Warehouse, staging: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = Recorder(warehouse.query)
    recorder("before the batch")
    fail_in_the_third_atomic_step(monkeypatch)
    with pytest.raises(RuntimeError, match="injected"):
        warehouse.write(staging)()
    recorder("after the failure")
    assert_only_the_first_steps_remain(recorder, 2)
    assert warehouse.query("SELECT max(batchid) FROM dimessages WHERE messagetype = 'PCR'") == (BATCH - 1,)


def test_datafusion_mid_batch_failure_keeps_the_committed_steps(staging, monkeypatch):
    hooks, connection = datafusion()
    with loaded_warehouse(hooks, connection, staging) as warehouse:
        fail_mid_batch(warehouse, staging, monkeypatch)


def test_clickhouse_local_mid_batch_failure_keeps_the_committed_steps(staging, tmp_path, monkeypatch):
    hooks, connection = clickhouse_local(tmp_path)
    try:
        with loaded_warehouse(hooks, connection, staging) as warehouse:
            fail_mid_batch(warehouse, staging, monkeypatch)
    finally:
        connection.close()


def test_duckdb_mid_batch_failure_keeps_the_committed_steps(staging, tmp_path, monkeypatch):
    hooks, connection = duckdb_engine(tmp_path)
    try:
        with loaded_warehouse(hooks, connection, staging) as warehouse:
            fail_mid_batch(warehouse, staging, monkeypatch)
    finally:
        connection.close()


@pytest.mark.parametrize("platform", sorted(SERVERS))
def test_server_mid_batch_failure_keeps_the_committed_steps(platform, staging, monkeypatch):
    hooks, connection = server_engine(platform)
    try:
        with loaded_warehouse(hooks, connection, staging) as warehouse:
            fail_mid_batch(warehouse, staging, monkeypatch)
    finally:
        connection.close()


@pytest.mark.parametrize("platform", sorted(SERVERS))
def test_server_without_autocommit_hides_the_load_from_another_session(platform, monkeypatch):
    hooks, connection = server_engine(platform)
    profile = profile_for(platform)
    assert profile is not None
    monkeypatch.setattr(type(hooks), "_autocommit", staticmethod(lambda opened: opened))
    try:
        phases.run_initialization(connection, runtime=TPCDIRuntime(profile, hooks))
        other = hooks.visibility_session(connection)
        try:
            with pytest.raises(Exception, match="dimcustomer"):
                hooks.execute(other, "SELECT count(*) FROM dimcustomer")
        finally:
            other.close()
    finally:
        connection.close()


@pytest.mark.parametrize("engine", DATAFRAME_ENGINES)
def test_delta_mid_batch_failure_keeps_the_committed_tables(engine, staging, tmp_path, monkeypatch):
    with delta_warehouse(engine, staging, tmp_path / "delta") as (run, query):
        recorder = Recorder(query)
        recorder("before the batch")
        write = run.delta.write
        calls: list[str] = []

        def failing_write(table: str, frame: Any, *, append: bool = False) -> None:
            if calls:
                raise RuntimeError("injected mid-batch failure")
            calls.append(table)
            write(table, frame, append=append)

        monkeypatch.setattr(run.delta, "write", failing_write)
        with pytest.raises(RuntimeError, match="injected"):
            run.incremental(BATCH)
        recorder("after the failure")
    assert_only_the_first_steps_remain(recorder, 1)


@dataclass(frozen=True)
class MySqlWireEngine:
    hooks: TPCDIHooks
    connection: Any
    reader: Any
    open_reader: Callable[[], Any]

    def spell(self, sql: str) -> str:
        with self.reader.cursor() as cursor:
            cursor.execute("SHOW TABLES")
            names = {name.lower(): name for (name,) in cursor.fetchall()}
        return re.sub(
            r"\b(FROM|JOIN|INTO)(\s+)(\w+)",
            lambda match: match[1] + match[2] + names.get(match[3].lower(), match[3]),
            sql,
            flags=re.I,
        )

    def execute(self, sql: str) -> Any:
        cursor = self.reader.cursor()
        cursor.execute(self.spell(sql))
        return cursor

    def query(self, sql: str) -> tuple[Any, ...]:
        (row,) = self.execute(sql).fetchall()
        return tuple(row)

    @contextmanager
    def warehouse(self, staging: Path) -> Iterator[Warehouse]:
        with loaded_warehouse(self.hooks, self.connection, staging, spell=self.spell) as warehouse:
            yield warehouse


@pytest.fixture(
    params=[
        pytest.param("starrocks", marks=pytest.mark.live_starrocks),
        pytest.param("doris", marks=pytest.mark.live_doris),
    ]
)
def mysql_wire(request) -> Iterator[MySqlWireEngine]:
    pymysql = pytest.importorskip("pymysql")
    from benchbox.platforms.doris import DorisAdapter
    from benchbox.platforms.starrocks import StarRocksAdapter
    from tests.integration.platforms.conftest import skip_unless_docker_service

    database = f"tpcdi_reader_{uuid.uuid4().hex[:8]}"
    if request.param == "starrocks":
        port = int(os.getenv("STARROCKS_HOST_PORT", "19030"))
        http_port = int(os.getenv("STARROCKS_HTTP_PORT", "18040"))
        if not os.environ.get("BENCHBOX_REQUIRE_STARROCKS"):
            skip_unless_docker_service("localhost", port, platform="StarRocks")
        adapter = StarRocksAdapter(host="localhost", port=port, http_port=http_port, database=database)
    else:
        port = int(os.getenv("DORIS_HOST_PORT", "19031"))
        if not os.environ.get("BENCHBOX_REQUIRE_DORIS"):
            skip_unless_docker_service("localhost", port, platform="Doris")
        adapter = DorisAdapter(
            host="localhost",
            port=port,
            http_port=int(os.getenv("DORIS_HTTP_PORT", "18030")),
            be_http_port=int(os.getenv("DORIS_BE_HTTP_PORT", "18040")),
            database=database,
        )
    connection = adapter.create_connection()
    open_reader = functools.partial(
        pymysql.connect,
        host="localhost",
        port=port,
        user="root",
        password="",
        database=adapter.database,
        autocommit=True,
    )
    reader = open_reader()
    try:
        yield MySqlWireEngine(adapter.tpcdi_hooks(), connection, reader, open_reader)
    finally:
        reader.close()
        connection.close()
        adapter.drop_database()


def create_version(mysql_wire: MySqlWireEngine, table: str, version: int) -> None:
    mysql_wire.hooks.execute(
        mysql_wire.connection,
        f"CREATE TABLE {table} PROPERTIES('replication_num' = '1') AS SELECT {version} AS x",
    )
    for _ in range(version - 1):
        mysql_wire.hooks.execute(mysql_wire.connection, f"INSERT INTO {table} VALUES ({version})")
    assert mysql_wire.query(f"SELECT count(*), min(x), max(x) FROM {table}") == (version, version, version)


def test_mysql_wire_table_overwrite_never_hides_or_mixes_the_table_for_other_connections(mysql_wire):
    hooks, connection = mysql_wire.hooks, mysql_wire.connection
    for table, version in (("exchanged", 1), ("exchanged_one", 1), ("exchanged_two", 2)):
        create_version(mysql_wire, table, version)
    statements = [
        hooks.overwrite_statement(connection, "exchanged", source) for source in ("exchanged_two", "exchanged_one")
    ]
    reads: list[list[Any]] = [[] for _ in range(EXCHANGE_READERS)]
    stop = threading.Event()

    def read(results: list[Any]) -> None:
        reader = mysql_wire.open_reader()
        try:
            while not stop.is_set():
                try:
                    with reader.cursor() as cursor:
                        cursor.execute("SELECT count(*), min(x), max(x) FROM exchanged")
                        results.append(cursor.fetchone())
                except Exception as error:
                    results.append(("error", time.strftime("%H:%M:%S UTC", time.gmtime()), *error.args))
        finally:
            reader.close()

    readers = [threading.Thread(target=read, args=(results,)) for results in reads]
    for reader in readers:
        reader.start()
    try:
        published = 0
        while sum(map(len, reads)) < EXCHANGE_READS and all(reader.is_alive() for reader in readers):
            hooks.execute(connection, statements[published % 2])
            published += 1
    finally:
        stop.set()
        for reader in readers:
            reader.join()

    total = sum(map(len, reads))
    failures = [read for results in reads for read in results if read not in ((1, 1, 1), (2, 2, 2))]
    assert total >= EXCHANGE_READS
    assert not failures, f"{len(failures)} of {total} reads failed, first five: {failures[:5]!r}"


@pytest.mark.parametrize("failing_write", range(4), ids=["first", "second", "third", "message_append"])
def test_mysql_wire_publication_that_fails_at_any_write_restores_every_table(mysql_wire, monkeypatch, failing_write):
    hooks, connection = mysql_wire.hooks, mysql_wire.connection
    tables = ("first_target", "second_target", "third_target", "dimessages")
    for table in tables:
        create_version(mysql_wire, table, 1)
        create_version(mysql_wire, f"{table}__shadow", 2)
    execute = hooks.execute
    writes: list[str] = []

    def failing_execute(connection: Any, sql: str, parameters: Any = None) -> Any:
        if not sql.startswith("INSERT"):
            return execute(connection, sql, parameters)
        writes.append(sql)
        if len(writes) != failing_write + 1:
            return execute(connection, sql, parameters)
        if "__shadow" in sql and sql.startswith("INSERT OVERWRITE"):
            execute(connection, sql, parameters)
        raise RuntimeError("injected publication failure")

    monkeypatch.setattr(hooks, "execute", failing_execute)
    with pytest.raises(RuntimeError, match="injected"):
        hooks.publish(connection, {table: f"{table}__shadow" for table in tables})

    for table in tables:
        assert mysql_wire.query(f"SELECT count(*), min(x), max(x) FROM {table}") == (1, 1, 1), table
    with mysql_wire.reader.cursor() as cursor:
        cursor.execute("SHOW TABLES")
        assert not [name for (name,) in cursor.fetchall() if name.endswith("__previous")]


def test_mysql_wire_reader_on_a_separate_connection_follows_the_specification(mysql_wire, staging, monkeypatch):
    with mysql_wire.warehouse(staging) as warehouse:
        recorder = Recorder(mysql_wire.query, lambda: mysql_wire.execute(MARKER_INSERT))
        record_between_steps(recorder, monkeypatch)
        inside = record_inside_publication(mysql_wire.hooks, recorder, [(mysql_wire.hooks, "execute")], monkeypatch)
        record_batch(warehouse, staging, recorder)
    assert inside


def test_mysql_wire_reader_sees_each_step_only_before_or_after_a_table_exchange(
    mysql_wire, staging, monkeypatch, capsys
):
    park = Park()
    with mysql_wire.warehouse(staging) as warehouse:
        park_before_publication(mysql_wire.hooks, park, monkeypatch)
        observation = observe(warehouse.write(staging), lambda: read_state(mysql_wire.query), park)
    report(capsys, mysql_wire.hooks.platform, observation, assert_each_step_is_seen_only_before_or_after(observation))


def test_mysql_wire_failed_publication_leaves_the_state_unchanged(mysql_wire, staging, monkeypatch):
    with mysql_wire.warehouse(staging) as warehouse:
        assert_a_failed_append_changes_nothing(warehouse, staging, monkeypatch)


def test_mysql_wire_mid_batch_failure_keeps_the_committed_steps(mysql_wire, staging, monkeypatch):
    with mysql_wire.warehouse(staging) as warehouse:
        fail_mid_batch(warehouse, staging, monkeypatch)


def trino_definitions(hooks: TPCDIHooks, connection: Any, tables: Any) -> dict[str, str]:
    return {table: hooks.execute(connection, f"SHOW CREATE TABLE {table}").fetchone()[0] for table in tables}


def test_trino_publication_keeps_the_table_definition():
    hooks, connection = trino_engine()
    hooks.drop_table(connection, "DimTrade_next")
    hooks.execute(connection, "CREATE OR REPLACE TABLE DimTrade (TradeID BIGINT NOT NULL, Status VARCHAR NOT NULL)")
    try:
        hooks.execute(connection, "INSERT INTO DimTrade VALUES (1, 'a')")
        definitions = trino_definitions(hooks, connection, ["DimTrade"])
        hooks.clone_table(connection, "DimTrade", "DimTrade_next")
        hooks.execute(connection, "INSERT INTO DimTrade_next VALUES (2, 'b')")
        hooks.publish(connection, {"DimTrade": "DimTrade_next"})
        found = hooks.execute(connection, "SELECT TradeID, Status FROM DimTrade ORDER BY TradeID").fetchall()
        assert [tuple(row) for row in found] == [(1, "a"), (2, "b")]
        assert trino_definitions(hooks, connection, ["DimTrade"]) == definitions
    finally:
        hooks.drop_table(connection, "DimTrade_next")
        hooks.drop_table(connection, "DimTrade")


def test_trino_reader_sees_each_step_only_before_or_after_a_replacement(trino_staging, monkeypatch, capsys):
    hooks, connection = trino_engine()
    park = Park()
    with loaded_warehouse(hooks, connection, trino_staging) as warehouse:
        assert warehouse.session.connection is not connection
        definitions = trino_definitions(hooks, connection, FINGERPRINTS)
        park_before_publication(hooks, park, monkeypatch)
        observation = observe(warehouse.write(trino_staging), warehouse.read, park)
        assert trino_definitions(hooks, connection, FINGERPRINTS) == definitions
    report(capsys, "trino", observation, assert_each_step_is_seen_only_before_or_after(observation))


def test_trino_reader_follows_the_specification_between_replacements(trino_staging, monkeypatch):
    hooks, connection = trino_engine()
    with loaded_warehouse(hooks, connection, trino_staging) as warehouse:

        def query(sql: str) -> tuple[Any, ...]:
            cursor = warehouse.session.connection.cursor()
            cursor.execute(sql)
            rows = cursor.fetchall()
            return tuple(rows[0]) if rows else ()

        recorder = Recorder(query, lambda: query(MARKER_INSERT))
        record_between_steps(recorder, monkeypatch)
        inside = record_inside_publication(hooks, recorder, [(hooks, "execute")], monkeypatch)
        record_batch(warehouse, trino_staging, recorder)
    assert inside


def test_trino_failed_publication_leaves_the_state_unchanged(trino_staging, monkeypatch):
    hooks, connection = trino_engine()
    with loaded_warehouse(hooks, connection, trino_staging) as warehouse:
        assert_a_failed_append_changes_nothing(warehouse, trino_staging, monkeypatch)


def test_trino_mid_batch_failure_keeps_the_committed_steps(trino_staging, monkeypatch):
    hooks, connection = trino_engine()
    with loaded_warehouse(hooks, connection, trino_staging) as warehouse:
        fail_mid_batch(warehouse, trino_staging, monkeypatch)


PYSPARK_TIMEOUT_SECONDS = 1800


def pyspark_engine(monkeypatch: pytest.MonkeyPatch) -> tuple[TPCDIHooks, Any]:
    if not os.environ.get("BENCHBOX_REQUIRE_PYSPARK"):
        pytest.skip("set BENCHBOX_REQUIRE_PYSPARK=1 with the Delta Lake jar in PYSPARK_SUBMIT_ARGS")
    from benchbox.platforms.pyspark.sql_adapter import PySparkSQLAdapter

    monkeypatch.setenv("SPARK_AUTH_SOCKET_TIMEOUT", "15")
    monkeypatch.setenv("SPARK_BUFFER_SIZE", "65536")
    adapter = PySparkSQLAdapter(table_format="delta")
    return adapter.tpcdi_hooks(), adapter.create_connection()


def spark_schemas(connection: Any) -> dict[str, Any]:
    return {table: connection.table(table).schema.jsonValue() for table in FINGERPRINTS}


def pyspark_reader(connection: Any) -> Query:
    session = connection.newSession()
    session.catalog.setCurrentDatabase(connection.catalog.currentDatabase())

    def query(sql: str) -> tuple[Any, ...]:
        rows = session.sql(sql).collect()
        return tuple(rows[0]) if rows else ()

    return query


@pytest.mark.timeout(PYSPARK_TIMEOUT_SECONDS)
def test_pyspark_sql_reader_sees_each_step_only_before_or_after_a_replacement(staging, monkeypatch, capsys):
    hooks, connection = pyspark_engine(monkeypatch)
    park = Park()
    with loaded_warehouse(hooks, connection, staging) as warehouse:
        query = pyspark_reader(connection)
        schemas = spark_schemas(connection)
        park_before_publication(hooks, park, monkeypatch)
        observation = observe(warehouse.write(staging), lambda: read_state(query), park)
        assert spark_schemas(connection) == schemas
    report(capsys, "pyspark", observation, assert_each_step_is_seen_only_before_or_after(observation))


def test_pyspark_sql_publication_keeps_the_schema_for_an_earlier_query(monkeypatch):
    hooks, connection = pyspark_engine(monkeypatch)
    hooks.execute(
        connection,
        "CREATE OR REPLACE TABLE DimTrade (TradeID BIGINT NOT NULL, Status VARCHAR(10) NOT NULL) USING delta",
    )
    try:
        hooks.execute(connection, "INSERT INTO DimTrade VALUES (1, 'a')")
        schema = connection.table("DimTrade").schema.jsonValue()
        hooks.clone_table(connection, "DimTrade", "DimTrade_next")
        hooks.execute(connection, "INSERT INTO DimTrade_next VALUES (2, 'b')")
        earlier = connection.sql("SELECT count(*), max(Status) FROM DimTrade")
        hooks.publish(connection, {"DimTrade": "DimTrade_next"})
        assert tuple(earlier.collect()[0]) == (2, "b")
        assert connection.table("DimTrade").schema.jsonValue() == schema
    finally:
        hooks.drop_table(connection, "DimTrade_next")
        hooks.drop_table(connection, "DimTrade")


@pytest.mark.timeout(PYSPARK_TIMEOUT_SECONDS)
def test_pyspark_sql_reader_follows_the_specification_between_replacements(staging, monkeypatch, capsys):
    hooks, connection = pyspark_engine(monkeypatch)
    with loaded_warehouse(hooks, connection, staging) as warehouse:
        query = pyspark_reader(connection)
        recorder = Recorder(query, lambda: query(MARKER_INSERT))
        record_between_steps(recorder, monkeypatch)
        inside = record_inside_publication(hooks, recorder, [(hooks, "execute")], monkeypatch)
        record_batch(warehouse, staging, recorder)
    with capsys.disabled():
        print(f"\npyspark: {len(recorder.snapshots)} reader passes, {len(inside)} inside publications")
    assert inside


@pytest.mark.timeout(PYSPARK_TIMEOUT_SECONDS)
def test_pyspark_sql_failed_publication_leaves_the_state_unchanged(staging, monkeypatch):
    hooks, connection = pyspark_engine(monkeypatch)
    with loaded_warehouse(hooks, connection, staging) as warehouse:
        assert_a_failed_append_changes_nothing(warehouse, staging, monkeypatch)


def test_pyspark_sql_keeps_a_spring_gap_wall_time_outside_utc(tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        hooks, connection = pyspark_engine(monkeypatch)
        connection.conf.set("spark.sql.session.timeZone", "America/New_York")
        spec = parse_ingest_spec((ETL_DIR / "ingest" / "trade_history.sql").read_text(encoding="utf-8"))
        source = tmp_path / "TradeHistory.txt"
        source.write_text(spec.delimiter.join(("1", "2024-03-10 02:30:00", "CMPT")) + "\n", encoding="utf-8")
        hooks.load_files(connection, "tpcdi_spring_gap", spec, [str(source)])
        try:
            found = hooks.execute(connection, "SELECT CAST(th_dts AS STRING) FROM tpcdi_spring_gap").fetchone()
        finally:
            hooks.drop_table(connection, "tpcdi_spring_gap")
    finally:
        monkeypatch.undo()
        time.tzset()
    assert found == ("2024-03-10 02:30:00",)


def test_pyspark_sql_keeps_same_day_finwire_records_in_order_across_a_spring_gap(monkeypatch):
    hooks, connection = pyspark_engine(monkeypatch)
    connection.conf.set("spark.sql.session.timeZone", "America/New_York")
    (statement,) = render_sql(
        "SELECT CAST(rects AS VARCHAR) FROM (SELECT CAST(strptime(line, '%Y%m%d-%H%M%S') AS TIMESTAMP) AS rects "
        "FROM (VALUES ('20240310-030000'), ('20240310-023000')) AS finwire(line)) AS parsed ORDER BY rects",
        profile_for("pyspark"),
    )
    assert hooks.execute(connection, statement).fetchall() == [("2024-03-10 02:30:00",), ("2024-03-10 03:00:00",)]


def clickhouse_server_engine(platform: str) -> tuple[TPCDIHooks, Any]:
    from benchbox.platforms.clickhouse_server import ClickHouseServerAdapter

    adapter = ClickHouseServerAdapter(password="benchbox", database=SERVER_DATABASE)
    try:
        connection = adapter.create_connection()
    except Exception as error:
        if os.environ.get("BENCHBOX_REQUIRE_CLICKHOUSE_SERVER"):
            raise
        pytest.skip(f"no {platform} server: {error}")
    return adapter.tpcdi_hooks(), connection


@pytest.mark.parametrize("platform", ["clickhouse-server"])
def test_server_reader_sees_each_step_only_before_or_after_a_shadow_swap(platform, staging, monkeypatch, capsys):
    hooks, connection = clickhouse_server_engine(platform)
    park = Park()
    try:
        with loaded_warehouse(hooks, connection, staging) as warehouse:
            park_before_publication(hooks, park, monkeypatch)
            observation = observe(warehouse.write(staging), warehouse.read, park)
    finally:
        connection.close()
    report(capsys, platform, observation, assert_each_step_is_seen_only_before_or_after(observation))


@pytest.mark.parametrize("platform", ["clickhouse-server"])
def test_server_reader_without_the_harness_lock_follows_the_specification_across_swaps(platform, staging, monkeypatch):
    hooks, connection = clickhouse_server_engine(platform)
    try:
        with loaded_warehouse(hooks, connection, staging) as warehouse:
            recorder = Recorder(warehouse.unlocked_query, lambda: warehouse.session.client.execute(MARKER_INSERT))
            record_between_steps(recorder, monkeypatch)
            inside = record_inside_publication(hooks, recorder, [(connection, "execute")], monkeypatch)
            record_batch(warehouse, staging, recorder)
    finally:
        connection.close()
    assert inside


def databend_engine() -> tuple[TPCDIHooks, Any]:
    from benchbox.core.tpcdi.ci_cells import CI_PLATFORM_OPTIONS
    from benchbox.platforms.databend.adapter import DatabendAdapter

    options = dict(option.split("=", 1) for option in CI_PLATFORM_OPTIONS["databend"])
    try:
        adapter = DatabendAdapter(**options, database="tpcdi_reader_visibility")
        connection = adapter.create_connection()
    except Exception as error:
        if os.environ.get("BENCHBOX_REQUIRE_DATABEND"):
            raise
        pytest.skip(f"no Databend server: {error}")
    return adapter.tpcdi_hooks(), connection


def velox_engine(monkeypatch: pytest.MonkeyPatch) -> tuple[TPCDIHooks, Any]:
    if not os.environ.get("BENCHBOX_REQUIRE_VELOX"):
        pytest.skip("set BENCHBOX_REQUIRE_VELOX=1 with a Delta-enabled Velox Connect server")
    from benchbox.platforms import get_platform_adapter

    monkeypatch.setenv("SPARK_CONNECT_MODE_ENABLED", "1")
    adapter = get_platform_adapter("velox:remote", table_format="delta", benchmark="tpcdi", scale_factor=0.01)
    return adapter.tpcdi_hooks(), adapter.create_connection()


def velox_reader(hooks: TPCDIHooks, connection: Any) -> Query:
    session = hooks.visibility_session(connection).connection

    def query(sql: str) -> tuple[Any, ...]:
        rows = session.sql(sql).collect()
        return tuple(rows[0]) if rows else ()

    return query


@pytest.mark.timeout(PYSPARK_TIMEOUT_SECONDS)
def test_velox_reader_sees_each_step_only_before_or_after_a_replacement(staging, monkeypatch, capsys):
    hooks, connection = velox_engine(monkeypatch)
    park = Park()
    with loaded_warehouse(hooks, connection, staging) as warehouse:
        query = velox_reader(hooks, connection)
        park_before_publication(hooks, park, monkeypatch)
        observation = observe(warehouse.write(staging), lambda: read_state(query), park)
    report(capsys, "velox", observation, assert_each_step_is_seen_only_before_or_after(observation))


@pytest.mark.timeout(PYSPARK_TIMEOUT_SECONDS)
def test_velox_reader_follows_the_specification_between_replacements(staging, monkeypatch, capsys):
    hooks, connection = velox_engine(monkeypatch)
    with loaded_warehouse(hooks, connection, staging) as warehouse:
        query = velox_reader(hooks, connection)
        recorder = Recorder(query, lambda: query(MARKER_INSERT))
        record_between_steps(recorder, monkeypatch)
        inside = record_inside_publication(hooks, recorder, [(hooks, "execute")], monkeypatch)
        record_batch(warehouse, staging, recorder)
    with capsys.disabled():
        print(f"\nvelox: {len(recorder.snapshots)} reader passes, {len(inside)} inside publications")
    assert inside


@pytest.mark.timeout(PYSPARK_TIMEOUT_SECONDS)
def test_velox_failed_publication_leaves_the_state_unchanged(staging, monkeypatch):
    hooks, connection = velox_engine(monkeypatch)
    with loaded_warehouse(hooks, connection, staging) as warehouse:
        assert_a_failed_append_changes_nothing(warehouse, staging, monkeypatch)


@pytest.mark.timeout(PYSPARK_TIMEOUT_SECONDS)
def test_velox_mid_batch_failure_keeps_the_committed_steps(staging, monkeypatch):
    hooks, connection = velox_engine(monkeypatch)
    with loaded_warehouse(hooks, connection, staging) as warehouse:
        fail_mid_batch(warehouse, staging, monkeypatch)


ADMITTED_ENGINES: dict[str, Callable[[Path], tuple[TPCDIHooks, Any]]] = {
    "clickhouse-server": lambda tmp_path: clickhouse_server_engine("clickhouse-server"),
    "databend": lambda tmp_path: databend_engine(),
    "ducklake": ducklake_engine,
    "gizmosql": lambda tmp_path: gizmosql_engine(),
    "hardcharger": lambda tmp_path: hardcharger_engine(),
}


@pytest.mark.parametrize("platform", sorted(ADMITTED_ENGINES))
def test_admitted_engine_mid_batch_failure_keeps_the_committed_steps(platform, staging, tmp_path, monkeypatch):
    hooks, connection = ADMITTED_ENGINES[platform](tmp_path)
    try:
        with loaded_warehouse(hooks, connection, staging) as warehouse:
            fail_mid_batch(warehouse, staging, monkeypatch)
    finally:
        connection.close()


@pytest.mark.parametrize("platform", ["clickhouse-server"])
def test_server_failed_exchange_leaves_the_state_unchanged(platform, staging, monkeypatch):
    hooks, connection = clickhouse_server_engine(platform)
    try:
        with loaded_warehouse(hooks, connection, staging) as warehouse:
            execute = connection.execute
            failed: list[str] = []

            def exchange_fails_once(sql: str, *args: Any, **kwargs: Any) -> Any:
                if sql.startswith("EXCHANGE TABLES") and not failed:
                    failed.append(sql)
                    raise RuntimeError("injected publication failure")
                return execute(sql, *args, **kwargs)

            monkeypatch.setattr(connection, "execute", exchange_fails_once)
            assert_a_failed_publication_changes_nothing(warehouse, staging)
    finally:
        connection.close()


def test_ducklake_reader_sees_each_step_only_before_or_after_a_transaction(staging, tmp_path, monkeypatch, capsys):
    hooks, connection = ducklake_engine(tmp_path)
    park = Park()
    try:
        with loaded_warehouse(hooks, connection, staging) as warehouse:
            park_before_commit(hooks, park, monkeypatch)
            observation = observe(warehouse.write(staging), warehouse.read, park)
    finally:
        connection.close()
    report(capsys, "ducklake", observation, assert_each_step_is_seen_only_before_or_after(observation))


@pytest.mark.parametrize("platform", ["gizmosql", "hardcharger"])
def test_admitted_server_reader_sees_each_step_only_before_or_after_a_transaction(
    platform, staging, tmp_path, monkeypatch, capsys
):
    hooks, connection = ADMITTED_ENGINES[platform](tmp_path)
    park = Park()
    try:
        with loaded_warehouse(hooks, connection, staging) as warehouse:
            park_before_commit(hooks, park, monkeypatch)
            observation = observe(warehouse.write(staging), warehouse.read, park)
    finally:
        connection.close()
    report(capsys, platform, observation, assert_each_step_is_seen_only_before_or_after(observation))


def test_databend_reader_sees_each_step_only_before_or_after_a_shadow_swap(staging, monkeypatch, capsys):
    hooks, connection = databend_engine()
    park = Park()
    try:
        with loaded_warehouse(hooks, connection, staging) as warehouse:
            park_before_publication(hooks, park, monkeypatch)
            observation = observe(warehouse.write(staging), warehouse.read, park)
    finally:
        connection.close()
    report(capsys, "databend", observation, assert_each_step_is_seen_only_before_or_after(observation))


def test_databend_reader_without_the_harness_lock_sees_parents_before_their_children(staging, monkeypatch):
    hooks, connection = databend_engine()
    try:
        with loaded_warehouse(hooks, connection, staging) as warehouse:

            def unlocked(sql: str) -> tuple[Any, ...]:
                (row,) = hooks._run(warehouse.session.connection, sql, None)
                return tuple(row)

            recorder = Recorder(unlocked, lambda: hooks._run(warehouse.session.connection, MARKER_INSERT, None))
            record_between_steps(recorder, monkeypatch)
            inside = record_inside_publication(hooks, recorder, [(hooks, "execute")], monkeypatch)
            record_batch(warehouse, staging, recorder)
    finally:
        connection.close()
    assert inside
    assert not recorder.problems, recorder.problems[:5]


@pytest.mark.parametrize(
    ("rows", "changes", "expected"),
    [
        (
            2,
            (
                "UPDATE Industry SET IN_SC_ID = '1' WHERE IN_ID = '1'",
                "UPDATE Industry SET IN_SC_ID = '2' WHERE IN_ID = '2'",
            ),
            (2, 2, 3),
        ),
        (
            2,
            ("DELETE FROM Industry WHERE IN_ID = '1'", "UPDATE Industry SET IN_SC_ID = '2' WHERE IN_ID = '2'"),
            (1, 1, 2),
        ),
        (
            2000,
            (
                "UPDATE Industry SET IN_SC_ID = '1' WHERE CAST(IN_ID AS INT) <= 2",
                "UPDATE Industry SET IN_SC_ID = '2' WHERE CAST(IN_ID AS INT) > 2",
            ),
            (2000, 2000, 3998),
        ),
    ],
    ids=["two-updates", "delete-then-update", "two-thousand-rows"],
)
def test_databend_two_changes_to_one_table_in_one_step(rows, changes, expected):
    hooks, connection = databend_engine()
    runtime = TPCDIRuntime(profile_for(hooks.platform), hooks, visibility_active=True)
    hooks.prepare_session(connection)
    hooks.execute(connection, "DROP TABLE IF EXISTS Industry")
    hooks.execute(connection, "CREATE TABLE Industry (IN_ID VARCHAR, IN_NAME VARCHAR, IN_SC_ID VARCHAR)")
    values = ", ".join(f"('{key}', 'name', '0')" for key in range(1, rows + 1))
    hooks.execute(connection, f"INSERT INTO Industry VALUES {values}")

    apply.run(connection, "; ".join(changes), [], runtime, {})

    (found,) = hooks.execute(
        connection, "SELECT count(*), count(DISTINCT IN_ID), sum(CAST(IN_SC_ID AS INT)) FROM Industry"
    ).fetchall()
    hooks.execute(connection, "DROP TABLE Industry")
    connection.close()
    assert tuple(int(value) for value in found) == expected


def test_databend_failed_publication_leaves_the_state_unchanged(staging, monkeypatch):
    hooks, connection = databend_engine()
    try:
        with loaded_warehouse(hooks, connection, staging) as warehouse:
            execute = hooks.execute
            failed: list[str] = []

            def swap_fails_once(session: Any, sql: str, parameters: Any = None) -> Any:
                if sql.startswith("ALTER TABLE") and not failed:
                    failed.append(sql)
                    raise RuntimeError("injected publication failure")
                return execute(session, sql, parameters)

            monkeypatch.setattr(hooks, "execute", swap_fails_once)
            assert_a_failed_publication_changes_nothing(warehouse, staging)
    finally:
        connection.close()
