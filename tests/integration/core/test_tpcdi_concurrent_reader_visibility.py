from __future__ import annotations

import functools
import importlib
import importlib.util
import os
import re
import shutil
import socket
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
from tests.utilities.lakesail_server import ENDPOINT as LAKESAIL_ENDPOINT
from tests.utilities.optional_engines import pyspark_skip_reason

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
    pytest.mark.resource_heavy,
    pytest.mark.tpcdi,
    pytest.mark.usefixtures("local_spark_gateway", "spark_runtime_environment"),
]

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
    "pg-duckdb": {
        "host": "localhost",
        "port": 5432,
        "username": "postgres",
        "password": "benchbox",
        "admin_database": "benchbox",
    },
}
SERVER_DATABASE = "tpcdi_reader_visibility"
MARKER = "reader-marker"
MARKER_INSERT = (
    f"INSERT INTO dimessages SELECT messagedateandtime, batchid, '{MARKER}', messagetext, messagetype, messagedata "
    "FROM dimessages LIMIT 1"
)
MESSAGES = "SELECT count(*), max(CASE WHEN messagetype = 'PCR' THEN batchid END) FROM dimessages"
WORKING_TABLE = re.compile(r"__(shadow|typed|declared|previous)\b", re.I)
State = tuple[tuple[Any, ...], ...]
Query = Callable[[str], tuple[Any, ...]]


def read_state(query: Query) -> State:
    states = {table: query(f"SELECT {', '.join(FINGERPRINTS[table])} FROM {table}") for table in reversed(FINGERPRINTS)}
    return tuple(states[table] for table in FINGERPRINTS)


def committed_state(query: Query) -> State:
    return (*read_state(query), query(MESSAGES))


@dataclass(frozen=True)
class Read:
    statements: tuple[tuple[float, float], ...]
    state: State
    parked: bool

    @property
    def started(self) -> float:
        return self.statements[0][0]

    @property
    def finished(self) -> float:
        return self.statements[-1][1]


class Park:
    def __init__(self) -> None:
        self.parked = threading.Event()
        self.released = threading.Semaphore(0)
        self.abandoned = False
        self.arrivals = 0
        self.publications: list[tuple[float, float]] = []

    def publish(self, call: Callable[[], Any]) -> Any:
        self.arrivals += 1
        self.parked.set()
        if not self.abandoned and not self.released.acquire(timeout=PARK_TIMEOUT_SECONDS):
            raise TimeoutError("the reader never released the parked write")
        started = mono_time()
        try:
            return call()
        finally:
            self.publications.append((started, mono_time()))

    def release_with_the_next_statement(self, query: Query) -> Query:
        waiting = [self.released.release]

        def releasing(sql: str) -> tuple[Any, ...]:
            if waiting:
                waiting.pop()()
            return query(sql)

        return releasing

    def abandon(self) -> None:
        self.abandoned = True
        self.released.release()


@dataclass(frozen=True)
class Observation:
    reads: tuple[Read, ...]
    window: tuple[float, float]
    before: State
    after: State
    arrivals: int
    publications: tuple[tuple[float, float], ...]

    @property
    def overlapping(self) -> list[Read]:
        start, end = self.window
        return [read for read in self.reads if start <= read.started and read.finished <= end]

    @property
    def unparked_statements_per_publication(self) -> list[int]:
        unparked = [statement for read in self.reads if not read.parked for statement in read.statements]
        return [
            sum(started < end and finished > start for started, finished in unparked)
            for start, end in self.publications
        ]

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
    write: Callable[[], None], query: Query, park: Park | None, minimum_parked_reads: int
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

    def record(parked: bool, through: Query = query) -> None:
        statements: list[tuple[float, float]] = []

        def timed(sql: str) -> tuple[Any, ...]:
            started = mono_time()
            row = through(sql)
            statements.append((started, mono_time()))
            return row

        state = read_state(timed)
        reads.append(Read(tuple(statements), state, parked))

    writer = threading.Thread(target=target)
    writer.start()
    first_park = True
    try:
        while writer.is_alive():
            if park is not None and park.parked.is_set():
                for _ in range(minimum_parked_reads if first_park else 1):
                    record(True)
                first_park = False
                park.parked.clear()
                record(False, park.release_with_the_next_statement(query))
            else:
                record(False)
    finally:
        if park is not None:
            park.abandon()
        writer.join()
    return reads, (window[0], window[1]), failures


def observe(
    write: Callable[[], None],
    query: Query,
    park: Park | None,
    *,
    minimum_parked_reads: int = MINIMUM_OVERLAPPING_READS,
) -> Observation:
    before = read_state(query)
    reads, window, failures = run_reads(write, query, park, minimum_parked_reads)
    assert not failures, failures
    arrivals, publications = (park.arrivals, tuple(park.publications)) if park else (0, ())
    return Observation(tuple(reads), window, before, read_state(query), arrivals, publications)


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
    during = observation.unparked_statements_per_publication
    assert len(during) == observation.arrivals > 0
    assert all(during), f"no statement ran during some publications: {during}"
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
            f"{observation.arrivals} publications, statements running during each: "
            f"{observation.unparked_statements_per_publication}; steps applied seen by reads: {sorted(set(published))}; "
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

    def unlocked_query(self, sql: str) -> tuple[Any, ...]:
        (row,) = getattr(self.session, "client", self.session).execute(sql).fetchall()
        return tuple(row)

    def write(self, staging: Path) -> Callable[[], None]:
        return lambda: phases.run_incremental_update(
            self.hooks.writer_session(self.connection),
            staging,
            BATCH,
            runtime=replace(self.runtime, visibility_active=True),
        )


PREPARING_PLATFORMS = frozenset({"duckdb", "ducklake", "gizmosql", "hardcharger"})
PREPARED_TABLE = "DimAccount"


def table_shapes(hooks: TPCDIHooks, connection: Any, session: Any) -> dict[str, list[tuple[Any, ...]]]:
    def rows(target: Any, sql: str) -> list[tuple[Any, ...]]:
        return [tuple(row) for row in hooks.execute(target, sql).fetchall()]

    if hooks.platform == "trino":
        return {table: rows(connection, f"SHOW CREATE TABLE {table}") for table in (*FINGERPRINTS, "dimessages")}
    if hooks.platform == "pyspark":
        return {table: [(connection.table(table).schema.json(),)] for table in (*FINGERPRINTS, "dimessages")}
    if hooks.platform in SERVERS:
        return {
            table: rows(
                session,
                "SELECT column_name, data_type, is_nullable, character_maximum_length, numeric_precision, "
                "numeric_scale, datetime_precision FROM information_schema.columns "
                f"WHERE table_name = '{table.lower()}' AND table_schema = current_schema() ORDER BY ordinal_position",
            )
            for table in TABLES
        }
    spell = str.lower if hooks.platform.startswith("clickhouse") else str
    return {table: rows(session, f"DESCRIBE {spell(table)}") for table in TABLES}


def working_tables(hooks: TPCDIHooks, session: Any) -> list[str]:
    listing = (
        "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()"
        if hooks.platform in SERVERS
        else "SHOW TABLES"
    )
    names = [str(value) for row in hooks.execute(session, listing).fetchall() for value in row]
    assert names, "the engine listed no tables"
    return sorted(name for name in names if WORKING_TABLE.search(name))


@contextmanager
def loaded_warehouse(hooks: TPCDIHooks, connection: Any, staging: Path) -> Iterator[Warehouse]:
    profile = profile_for(hooks.platform)
    assert profile is not None
    runtime = TPCDIRuntime(profile, hooks)
    phases.run_initialization(connection, runtime=runtime)
    phases.run_historical_load(hooks.writer_session(connection), staging, runtime=runtime)
    session = hooks.visibility_session(connection)
    try:
        before = table_shapes(hooks, connection, session)
        assert all(before.values()), before
        prepare = hooks.platform in PREPARING_PLATFORMS
        if prepare:
            hooks.execute(session, f"PREPARE shape_probe AS SELECT * FROM {PREPARED_TABLE}")
        yield Warehouse(hooks, connection, runtime, session)
        after = table_shapes(hooks, connection, session)
        changed = [
            (table, old[:3], new[:3])
            for table in before
            for old, new in zip(before[table], after[table], strict=True)
            if old != new
        ]
        assert not changed, f"{len(changed)} columns changed: {changed[:12]}"
        assert not working_tables(hooks, session)
        if prepare:
            prepared = hooks.execute(session, "EXECUTE shape_probe").fetchall()
            fresh = hooks.execute(session, f"SELECT * FROM {PREPARED_TABLE}").fetchall()
            assert prepared and sorted(map(repr, prepared)) == sorted(map(repr, fresh))
    finally:
        if hasattr(session, "close"):
            session.close()


def park_before_publication(hooks: TPCDIHooks, park: Park, monkeypatch: pytest.MonkeyPatch) -> None:
    publish = hooks.publish

    def parked_publish(connection: Any, swaps: Any) -> None:
        park.publish(lambda: publish(connection, swaps))

    monkeypatch.setattr(hooks, "publish", parked_publish)


def park_before_commit(hooks: TPCDIHooks, park: Park, monkeypatch: pytest.MonkeyPatch) -> None:
    execute = hooks.execute

    def parked_execute(connection: Any, sql: str, parameters: Any = None) -> Any:
        if sql.strip().upper().startswith("COMMIT"):
            return park.publish(lambda: execute(connection, sql, parameters))
        return execute(connection, sql, parameters)

    monkeypatch.setattr(hooks, "execute", parked_execute)


def unavailable(platform: str, reason: str) -> None:
    if os.environ.get(f"BENCHBOX_REQUIRE_{platform.upper().replace('-', '_')}"):
        pytest.fail(reason)
    pytest.skip(reason)


def require_package(platform: str, module: str) -> None:
    if importlib.util.find_spec(module) is None:
        unavailable(platform, f"{module} is not installed")


def require_server(platform: str, host: str, port: int) -> None:
    try:
        socket.create_connection((host, port), timeout=2).close()
    except OSError as error:
        unavailable(platform, f"no {platform} server on {host}:{port}: {error}")


def datafusion() -> tuple[TPCDIHooks, Any]:
    require_package("datafusion", "datafusion")
    from benchbox.platforms.datafusion import DataFusionAdapter

    adapter = DataFusionAdapter()
    return adapter.tpcdi_hooks(), adapter.create_connection()


def clickhouse_local(tmp_path: Path) -> tuple[TPCDIHooks, Any]:
    require_package("clickhouse-local", "chdb")
    from benchbox.platforms.clickhouse_local import ClickHouseLocalAdapter

    adapter = ClickHouseLocalAdapter(database_path=str(tmp_path / "db"))
    return adapter.tpcdi_hooks(), adapter.create_connection()


def duckdb_engine(tmp_path: Path) -> tuple[TPCDIHooks, Any]:
    require_package("duckdb", "duckdb")
    from benchbox.platforms.duckdb import DuckDBAdapter

    adapter = DuckDBAdapter(database_path=str(tmp_path / "tpcdi.duckdb"))
    return adapter.tpcdi_hooks(), adapter.create_connection()


@pytest.fixture(scope="module")
def trino_staging() -> Iterator[Path]:
    mounted = os.environ.get("BENCHBOX_DATA_DIR")
    if not mounted:
        unavailable("trino", "BENCHBOX_DATA_DIR does not name a directory mounted into a Trino server")
    output = Path(mounted) / f"tpcdi-reader-{uuid.uuid4().hex}"
    output.mkdir()
    try:
        yield TPCDIBenchmark(scale_factor=SCALE, output_dir=output).generate_source_data().output_dir
    finally:
        shutil.rmtree(output, ignore_errors=True)


def trino_definitions(hooks: TPCDIHooks, connection: Any, tables: Any) -> dict[str, str]:
    return {table: hooks.execute(connection, f"SHOW CREATE TABLE {table}").fetchone()[0] for table in tables}


def trino_engine() -> tuple[TPCDIHooks, Any]:
    require_package("trino", "trino")
    require_server("trino", "localhost", 18080)
    from benchbox.platforms.trino import TrinoAdapter

    adapter = TrinoAdapter(port=18080, catalog="iceberg", schema="tpcdi_reader", source_catalog="hive")
    return adapter.tpcdi_hooks(), adapter.create_connection()


def ducklake_engine(tmp_path: Path) -> tuple[TPCDIHooks, Any]:
    require_package("ducklake", "duckdb")
    from benchbox.platforms.ducklake import DuckLakeAdapter

    adapter = DuckLakeAdapter(
        metadata_path=str(tmp_path / "lake.ducklake"),
        data_path=str(tmp_path / "lake_data"),
    )
    return adapter.tpcdi_hooks(), adapter.create_connection()


def ci_options(platform: str) -> dict[str, str]:
    from benchbox.core.tpcdi.ci_cells import CI_PLATFORM_OPTIONS

    return dict(option.split("=", 1) for option in CI_PLATFORM_OPTIONS[platform])


def hardcharger_engine() -> tuple[TPCDIHooks, Any]:
    options = ci_options("hardcharger")
    require_package("hardcharger", "adbc_driver_hardcharger")
    require_server("hardcharger", options["host"], int(options["port"]))
    from benchbox.platforms.hardcharger import HardchargerAdapter

    adapter = HardchargerAdapter(**options)
    return adapter.tpcdi_hooks(), adapter.create_connection()


def gizmosql_engine() -> tuple[TPCDIHooks, Any]:
    options = ci_options("gizmosql")
    require_package("gizmosql", "adbc_driver_gizmosql")
    require_server("gizmosql", options["host"], int(options["port"]))
    from benchbox.platforms.gizmosql import GizmoSQLAdapter

    adapter = GizmoSQLAdapter(**options)
    return adapter.tpcdi_hooks(), adapter.create_connection()


def server_engine(platform: str) -> tuple[TPCDIHooks, Any]:
    server = SERVERS[platform]
    require_package(platform, "psycopg")
    require_server(platform, server["host"], server["port"])
    import psycopg

    from benchbox.core.platform_registry import PlatformRegistry

    admin = psycopg.connect(
        host=server["host"],
        port=server["port"],
        user=server["username"],
        password=server["password"],
        dbname=server.get("admin_database", "benchbox_test"),
        autocommit=True,
        connect_timeout=5,
    )
    with admin:
        admin.execute(f"DROP DATABASE IF EXISTS {SERVER_DATABASE} WITH (FORCE)")
        admin.execute(f"CREATE DATABASE {SERVER_DATABASE}")
    adapter_class = PlatformRegistry.get_adapter_class(platform)
    adapter = adapter_class(**server, database=SERVER_DATABASE)
    adapter.skip_database_management = True
    return adapter.tpcdi_hooks(), adapter.create_connection()


def clickhouse_server_engine() -> tuple[TPCDIHooks, Any]:
    require_package("clickhouse-server", "clickhouse_driver")
    require_server("clickhouse-server", "localhost", 9000)
    from benchbox.platforms.clickhouse_server import ClickHouseServerAdapter

    adapter = ClickHouseServerAdapter(password="benchbox", database=SERVER_DATABASE)
    return adapter.tpcdi_hooks(), adapter.create_connection()


def databend_engine() -> tuple[TPCDIHooks, Any]:
    options = ci_options("databend")
    require_package("databend", "databend_driver")
    require_server("databend", options["host"], int(options["port"]))
    from benchbox.platforms.databend.adapter import DatabendAdapter

    adapter = DatabendAdapter(**options, database=SERVER_DATABASE)
    return adapter.tpcdi_hooks(), adapter.create_connection()


def pyspark_engine(monkeypatch: pytest.MonkeyPatch) -> tuple[TPCDIHooks, Any]:
    if not os.environ.get("BENCHBOX_REQUIRE_PYSPARK"):
        pytest.skip("set BENCHBOX_REQUIRE_PYSPARK=1 with the Delta Lake jar in PYSPARK_SUBMIT_ARGS")
    from benchbox.platforms.pyspark.sql_adapter import PySparkSQLAdapter

    monkeypatch.setenv("SPARK_AUTH_SOCKET_TIMEOUT", "15")
    monkeypatch.setenv("SPARK_BUFFER_SIZE", "65536")
    adapter = PySparkSQLAdapter(table_format="delta")
    return adapter.tpcdi_hooks(), adapter.create_connection()


def velox_engine(monkeypatch: pytest.MonkeyPatch) -> tuple[TPCDIHooks, Any]:
    if not os.environ.get("BENCHBOX_REQUIRE_VELOX"):
        pytest.skip("set BENCHBOX_REQUIRE_VELOX=1 with a Delta-enabled Velox Connect server")
    from benchbox.platforms import get_platform_adapter

    monkeypatch.setenv("SPARK_CONNECT_MODE_ENABLED", "1")
    adapter = get_platform_adapter("velox:remote", table_format="delta", database=SERVER_DATABASE)
    return adapter.tpcdi_hooks(), adapter.create_connection()


SPARK_ENGINES = {"pyspark_sql": pyspark_engine, "velox": velox_engine}


def pyspark_reader(connection: Any) -> Query:
    session = connection.newSession()
    session.catalog.setCurrentDatabase(connection.catalog.currentDatabase())
    return spark_query(session)


def spark_query(session: Any) -> Query:
    def query(sql: str) -> tuple[Any, ...]:
        rows = session.sql(sql).collect()
        return tuple(rows[0]) if rows else ()

    return query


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
def mysql_wire_engine(platform: str) -> Iterator[MySqlWireEngine]:
    require_package(platform, "pymysql")
    import pymysql

    from benchbox.platforms.doris import DorisAdapter
    from benchbox.platforms.starrocks import StarRocksAdapter

    database = f"tpcdi_reader_{uuid.uuid4().hex[:8]}"
    if platform == "starrocks":
        port = int(os.getenv("STARROCKS_HOST_PORT", "19030"))
        http_port = int(os.getenv("STARROCKS_HTTP_PORT", "18040"))
        require_server(platform, "localhost", port)
        adapter = StarRocksAdapter(host="localhost", port=port, http_port=http_port, database=database)
    else:
        port = int(os.getenv("DORIS_HOST_PORT", "19031"))
        require_server(platform, "localhost", port)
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


@pytest.fixture(
    params=[
        pytest.param("starrocks", marks=pytest.mark.live_starrocks),
        pytest.param("doris", marks=pytest.mark.live_doris),
    ]
)
def mysql_wire(request) -> Iterator[MySqlWireEngine]:
    with mysql_wire_engine(request.param) as opened:
        yield opened


class RecorderReentered(BaseException):
    pass


class Recorder:
    def __init__(self, query: Query, insert_marker: Callable[[], None] | None = None) -> None:
        self.query = query
        self.insert_marker = insert_marker
        self.snapshots: list[tuple[str, dict[str, tuple[Any, ...]]]] = []
        self.problems: list[str] = []
        self.markers = 0
        self.messages: list[int] = []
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
        try:
            self.messages.append(self.query("SELECT count(*) FROM dimessages")[0])
        except Exception as error:
            self.problems.append(f"{where}: dimessages is unreadable: {error}")
        if self.insert_marker is not None:
            try:
                self.insert_marker()
                self.markers += 1
            except Exception as error:
                self.problems.append(f"{where}: a row cannot be added to dimessages: {error}")

    def assert_every_read_followed_the_specification(self) -> None:
        assert not self.problems, "\n".join(self.problems[:20])
        assert self.messages == sorted(self.messages), f"dimessages lost rows: {self.messages}"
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


DATAFRAME_ADAPTERS = {
    "polars": ("polars_df", "PolarsDataFrameAdapter", "create_context"),
    "datafusion": ("datafusion_df", "DataFusionDataFrameAdapter", "create_context"),
    "pandas": ("pandas_df", "PandasDataFrameAdapter", "create_etl_context"),
    "dask": ("dask_df", "DaskDataFrameAdapter", "create_etl_context"),
    "pyspark": ("pyspark_df", "PySparkDataFrameAdapter", "create_context"),
    "lakesail": ("lakesail_df", "LakeSailDataFrameAdapter", "create_context"),
}
DATAFRAME_ENGINES = list(DATAFRAME_ADAPTERS)


def dataframe_context(engine: str) -> Any:
    if engine == "pyspark":
        if reason := pyspark_skip_reason():
            unavailable(engine, reason)
    elif engine == "lakesail":
        require_package(engine, "pyspark")
        require_server(engine, *LAKESAIL_ENDPOINT)
    else:
        require_package(engine, engine)
    module, adapter, factory = DATAFRAME_ADAPTERS[engine]
    adapter_class = getattr(importlib.import_module(f"benchbox.platforms.dataframe.{module}"), adapter)
    return getattr(adapter_class(), factory)()


def delta_shapes(run: Any) -> dict[str, str]:
    from deltalake import DeltaTable

    from benchbox.core.tpcdi.dataframe.delta_warehouse import DELTA_TABLES

    return {table: DeltaTable(str(run.delta.path(table))).schema().to_json() for table in DELTA_TABLES}


@contextmanager
def delta_warehouse(engine: str, staging: Path, root: Path) -> Iterator[tuple[Any, Query]]:
    require_package(engine, "deltalake")
    require_package(engine, "duckdb")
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

        before = delta_shapes(run)
        yield run, query
        assert delta_shapes(run) == before
    finally:
        if session is not None:
            session.close()
        run.close()
        if engine == "dask":
            context.adapter.close()


def assert_the_injected_failure_is_clean(write: Callable[[], None]) -> None:
    with pytest.raises(RuntimeError, match="injected") as failure:
        write()
    assert not getattr(failure.value, "__notes__", []), "cleanup after the failure also failed"


def assert_a_failed_publication_changes_nothing(
    warehouse: Warehouse, reader: Query, staging: Path, monkeypatch: pytest.MonkeyPatch
) -> State:
    publish = warehouse.hooks.publish
    states: list[State] = []

    def recorded_publish(connection: Any, swaps: Any) -> None:
        states.append(committed_state(reader))
        publish(connection, swaps)

    monkeypatch.setattr(warehouse.hooks, "publish", recorded_publish)
    assert_the_injected_failure_is_clean(warehouse.write(staging))
    assert committed_state(reader) == states[-1]
    return states[-1]


def assert_a_failed_append_changes_nothing(
    warehouse: Warehouse, reader: Query, staging: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    execute = warehouse.hooks.execute
    at_failure: list[State] = []

    def failing_append(connection: Any, sql: str, parameters: Any = None) -> Any:
        if sql.lower().startswith("insert into dimessages select"):
            at_failure.append(committed_state(reader))
            raise RuntimeError("injected publication failure")
        return execute(connection, sql, parameters)

    monkeypatch.setattr(warehouse.hooks, "execute", failing_append)
    before = assert_a_failed_publication_changes_nothing(warehouse, reader, staging, monkeypatch)
    assert at_failure and at_failure[0] != before, "the append failed before any table was published"


def fail_in_the_third_atomic_step(reader: Query, monkeypatch: pytest.MonkeyPatch) -> list[State]:
    execute_statements = apply.execute_statements
    states: list[State] = []

    def failing(*args: Any) -> None:
        states.append(committed_state(reader))
        execute_statements(*args)
        if len(states) == 3:
            raise RuntimeError("injected mid-batch failure")

    monkeypatch.setattr(apply, "execute_statements", failing)
    return states


def assert_only_the_first_steps_remain(recorder: Recorder, published: int) -> None:
    assert not recorder.problems, recorder.problems
    assert recorder.messages == sorted(recorder.messages), f"dimessages lost rows: {recorder.messages}"
    before, after = recorder.snapshots[0][1], recorder.snapshots[-1][1]
    changed = [table for table in FINGERPRINTS if after[table] != before[table]]
    assert changed == list(FINGERPRINTS)[:published]
    assert all(after[table][0] >= before[table][0] for table in FINGERPRINTS)


def fail_publication_at_catalog(
    warehouse: Warehouse, reader: Query, staging: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datafusion.catalog import Catalog

    def fail(*args: Any) -> None:
        raise RuntimeError("injected publication failure")

    monkeypatch.setattr(Catalog, "register_schema", fail)
    assert_a_failed_publication_changes_nothing(warehouse, reader, staging, monkeypatch)


def fail_append_after_catalog_swap(
    warehouse: Warehouse, reader: Query, staging: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datafusion.catalog import Catalog

    execute, register_schema = warehouse.connection.execute, Catalog.register_schema
    swaps: list[str] = []

    def append_fails(sql: str, *args: Any, **kwargs: Any) -> Any:
        if sql.lower().startswith("insert into dimessages select"):
            assert len(swaps) % 2, "the append ran before the catalog swap"
            raise RuntimeError("injected publication failure")
        return execute(sql, *args, **kwargs)

    def recorded_swap(catalog: Any, name: str, schema: Any) -> None:
        register_schema(catalog, name, schema)
        swaps.append(name)

    monkeypatch.setattr(warehouse.connection, "execute", append_fails)
    monkeypatch.setattr(Catalog, "register_schema", recorded_swap)
    assert_a_failed_publication_changes_nothing(warehouse, reader, staging, monkeypatch)
    assert swaps == ["public", "public"], swaps


def fail_publication_at_exchange(
    warehouse: Warehouse, reader: Query, staging: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    execute = warehouse.connection.execute
    failed: list[str] = []

    def exchange_fails_once(sql: str, *args: Any, **kwargs: Any) -> Any:
        if sql.startswith("EXCHANGE TABLES") and not failed:
            failed.append(sql)
            raise RuntimeError("injected publication failure")
        return execute(sql, *args, **kwargs)

    monkeypatch.setattr(warehouse.connection, "execute", exchange_fails_once)
    assert_a_failed_publication_changes_nothing(warehouse, reader, staging, monkeypatch)


def fail_publication_at_swap(
    warehouse: Warehouse, reader: Query, staging: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    execute = warehouse.hooks.execute
    failed: list[str] = []

    def swap_fails_once(session: Any, sql: str, parameters: Any = None) -> Any:
        if sql.startswith("ALTER TABLE") and not failed:
            failed.append(sql)
            raise RuntimeError("injected publication failure")
        return execute(session, sql, parameters)

    monkeypatch.setattr(warehouse.hooks, "execute", swap_fails_once)
    assert_a_failed_publication_changes_nothing(warehouse, reader, staging, monkeypatch)


def fail_append_after_exchange(
    warehouse: Warehouse, reader: Query, staging: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    execute = warehouse.connection.execute
    exchanges: list[str] = []

    def append_fails(sql: str, *args: Any, **kwargs: Any) -> Any:
        if sql.lower().startswith("insert into dimessages select"):
            raise RuntimeError("injected publication failure")
        if sql.startswith("EXCHANGE TABLES"):
            exchanges.append(sql)
        return execute(sql, *args, **kwargs)

    monkeypatch.setattr(warehouse.connection, "execute", append_fails)
    assert_a_failed_publication_changes_nothing(warehouse, reader, staging, monkeypatch)
    assert len(exchanges) == 2 and exchanges[0] == exchanges[1], exchanges


def fail_append_after_swap(warehouse: Warehouse, reader: Query, staging: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    execute = warehouse.hooks.execute
    swaps: list[str] = []

    def append_fails(session: Any, sql: str, parameters: Any = None) -> Any:
        if sql.lower().startswith("insert into dimessages select"):
            raise RuntimeError("injected publication failure")
        if sql.startswith("ALTER TABLE") and " SWAP WITH " in sql:
            swaps.append(sql)
        return execute(session, sql, parameters)

    monkeypatch.setattr(warehouse.hooks, "execute", append_fails)
    assert_a_failed_publication_changes_nothing(warehouse, reader, staging, monkeypatch)
    assert len(swaps) == 2 and swaps[0] == swaps[1], swaps


APPEND_AFTER_SWAP_FAILURES = {
    "datafusion": fail_append_after_catalog_swap,
    "clickhouse-local": fail_append_after_exchange,
    "clickhouse-server": fail_append_after_exchange,
    "databend": fail_append_after_swap,
}
PUBLICATION_FAILURES = {
    "datafusion": fail_publication_at_catalog,
    "clickhouse-local": fail_publication_at_exchange,
    "clickhouse-server": fail_publication_at_exchange,
    "databend": fail_publication_at_swap,
    "starrocks": assert_a_failed_append_changes_nothing,
    "doris": assert_a_failed_append_changes_nothing,
    "trino": assert_a_failed_append_changes_nothing,
    "pyspark_sql": assert_a_failed_append_changes_nothing,
    "velox": assert_a_failed_append_changes_nothing,
}
SQL_ENGINES: dict[str, Callable[[Path], tuple[TPCDIHooks, Any]]] = {
    "datafusion": lambda tmp_path: datafusion(),
    "clickhouse-local": clickhouse_local,
    "duckdb": duckdb_engine,
    "postgresql": lambda tmp_path: server_engine("postgresql"),
    "cedardb": lambda tmp_path: server_engine("cedardb"),
    "pg-duckdb": lambda tmp_path: server_engine("pg-duckdb"),
    "trino": lambda tmp_path: trino_engine(),
    "clickhouse-server": lambda tmp_path: clickhouse_server_engine(),
    "databend": lambda tmp_path: databend_engine(),
    "ducklake": ducklake_engine,
    "gizmosql": lambda tmp_path: gizmosql_engine(),
    "hardcharger": lambda tmp_path: hardcharger_engine(),
}
COMMIT_ENGINES = frozenset({"duckdb", "postgresql", "cedardb", "pg-duckdb", "ducklake", "gizmosql", "hardcharger"})
LEFT_OPEN_ENGINES = frozenset({"datafusion", "trino"})
PYSPARK_TIMEOUT_SECONDS = 1800


@dataclass(frozen=True)
class Subject:
    write: Callable[[], None]
    reader: Query
    marker: Callable[[], Any] | None
    park: Callable[[Park], None]
    record: Callable[[Recorder], list[str]]
    break_mid_batch: Callable[[], list[State]]
    committed_steps: int
    fail_publication: Callable[[], None] | None = None
    fail_append: Callable[[], None] | None = None


def record_inside_transactions(warehouse: Warehouse, recorder: Recorder, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    execute = warehouse.hooks.execute
    inside: list[str] = []

    def recorded_execute(target: Any, sql: str, parameters: Any = None) -> Any:
        result = execute(target, sql, parameters)
        if target is not warehouse.session and sql.lstrip().upper().startswith(("UPDATE", "INSERT")):
            inside.append(sql)
            recorder(f"inside a step, after {sql.split(maxsplit=3)[:3]}")
        return result

    monkeypatch.setattr(warehouse.hooks, "execute", recorded_execute)
    return inside


def sql_subject(
    engine: str,
    warehouse: Warehouse,
    wire: MySqlWireEngine | None,
    staging: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Subject:
    hooks, connection, session = warehouse.hooks, warehouse.connection, warehouse.session
    reader: Query = warehouse.unlocked_query
    marker: Callable[[], Any] = lambda: session.execute(MARKER_INSERT)
    targets = [(hooks, "execute")]
    if wire is not None:
        reader = wire.query
        marker = lambda: wire.execute(MARKER_INSERT)
    elif engine == "pyspark_sql":
        reader = pyspark_reader(connection)
        marker = lambda: reader(MARKER_INSERT)
    elif engine == "velox":
        reader = spark_query(session.connection)
        marker = lambda: reader(MARKER_INSERT)
    elif engine == "trino":
        assert session.connection is not connection

        def reader(sql: str) -> tuple[Any, ...]:
            cursor = session.connection.cursor()
            cursor.execute(sql)
            rows = cursor.fetchall()
            return tuple(rows[0]) if rows else ()

        marker = lambda: reader(MARKER_INSERT)
    elif engine == "databend":

        def reader(sql: str) -> tuple[Any, ...]:
            (row,) = hooks._run(session.connection, sql, None)
            return tuple(row)

        marker = lambda: hooks._run(session.connection, MARKER_INSERT, None)
    elif engine.startswith("clickhouse"):
        marker = lambda: session.client.execute(MARKER_INSERT)
        targets = [(connection, "execute")]
    elif engine == "datafusion":
        from datafusion.catalog import Catalog, Schema

        targets = [
            (connection, "deregister_table"),
            (connection, "register_table"),
            (connection, "execute"),
            (Schema, "register_table"),
            (Catalog, "register_schema"),
        ]

    def record(recorder: Recorder) -> list[str]:
        record_between_steps(recorder, monkeypatch)
        if engine in COMMIT_ENGINES:
            return record_inside_transactions(warehouse, recorder, monkeypatch)
        return record_inside_publication(hooks, recorder, targets, monkeypatch)

    park_at = park_before_commit if engine in COMMIT_ENGINES else park_before_publication
    fail = PUBLICATION_FAILURES.get(engine)
    late = APPEND_AFTER_SWAP_FAILURES.get(engine)
    return Subject(
        write=warehouse.write(staging),
        reader=reader,
        marker=marker,
        park=lambda park: park_at(hooks, park, monkeypatch),
        record=record,
        break_mid_batch=lambda: fail_in_the_third_atomic_step(reader, monkeypatch),
        committed_steps=2,
        fail_publication=(lambda: fail(warehouse, reader, staging, monkeypatch)) if fail else None,
        fail_append=(lambda: late(warehouse, reader, staging, monkeypatch)) if late else None,
    )


def delta_subject(run: Any, query: Query, monkeypatch: pytest.MonkeyPatch) -> Subject:
    write = run.delta.write
    batch = {"running": False}

    def incremental() -> None:
        batch["running"] = True
        run.incremental(BATCH)

    def park(park: Park) -> None:
        def parked_write(table: str, frame: Any, *, append: bool = False) -> None:
            if batch["running"]:
                park.publish(lambda: write(table, frame, append=append))
            else:
                write(table, frame, append=append)

        monkeypatch.setattr(run.delta, "write", parked_write)

    def record(recorder: Recorder) -> list[str]:
        committed: list[str] = []

        def recorded_write(table: str, frame: Any, *, append: bool = False) -> None:
            write(table, frame, append=append)
            committed.append(table)
            recorder(f"after committing {table}")

        monkeypatch.setattr(run.delta, "write", recorded_write)
        return committed

    def break_mid_batch() -> list[State]:
        states: list[State] = []

        def failing_write(table: str, frame: Any, *, append: bool = False) -> None:
            if states:
                raise RuntimeError("injected mid-batch failure")
            write(table, frame, append=append)
            states.append(committed_state(query))

        monkeypatch.setattr(run.delta, "write", failing_write)
        return states

    return Subject(
        write=incremental,
        reader=query,
        marker=None,
        park=park,
        record=record,
        break_mid_batch=break_mid_batch,
        committed_steps=1,
    )


@contextmanager
def subject_for(
    engine: str, request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Subject]:
    staging = request.getfixturevalue("trino_staging" if engine == "trino" else "staging")
    if engine.endswith("-delta"):
        with delta_warehouse(engine.removesuffix("-delta"), staging, tmp_path / "delta") as (run, query):
            yield delta_subject(run, query, monkeypatch)
        return
    if engine in ("starrocks", "doris"):
        with mysql_wire_engine(engine) as wire:
            with loaded_warehouse(wire.hooks, wire.connection, staging) as warehouse:
                yield sql_subject(engine, warehouse, wire, staging, monkeypatch)
        return
    spark = SPARK_ENGINES.get(engine)
    hooks, connection = spark(monkeypatch) if spark else SQL_ENGINES[engine](tmp_path)
    try:
        with loaded_warehouse(hooks, connection, staging) as warehouse:
            yield sql_subject(engine, warehouse, None, staging, monkeypatch)
    finally:
        if spark is None and engine not in LEFT_OPEN_ENGINES:
            connection.close()


def publication_method(engine: str) -> Any:
    marks = {
        "starrocks": [pytest.mark.live_starrocks],
        "doris": [pytest.mark.live_doris],
        "pyspark_sql": [pytest.mark.timeout(PYSPARK_TIMEOUT_SECONDS)],
        "velox": [pytest.mark.timeout(PYSPARK_TIMEOUT_SECONDS)],
    }
    return pytest.param(engine, marks=marks.get(engine, []))


EVERY_PUBLICATION = [
    publication_method(engine)
    for engine in (*SQL_ENGINES, "starrocks", "doris", *SPARK_ENGINES, *(f"{name}-delta" for name in DATAFRAME_ENGINES))
]


@pytest.mark.parametrize("engine", EVERY_PUBLICATION)
def test_reader_sees_each_step_only_before_or_after_its_publication(engine, request, tmp_path, monkeypatch, capsys):
    park = Park()
    with subject_for(engine, request, tmp_path, monkeypatch) as subject:
        subject.park(park)
        observation = observe(subject.write, subject.reader, park)
    report(capsys, engine, observation, assert_each_step_is_seen_only_before_or_after(observation))


@pytest.mark.parametrize("engine", EVERY_PUBLICATION)
def test_reader_follows_the_specification_through_the_batch(engine, request, tmp_path, monkeypatch, capsys):
    with subject_for(engine, request, tmp_path, monkeypatch) as subject:
        recorder = Recorder(subject.reader, subject.marker)
        inside = subject.record(recorder)
        recorder("before the batch")
        subject.write()
        recorder("after the batch")
        recorder.assert_every_read_followed_the_specification()
    with capsys.disabled():
        print(f"\n{engine}: {len(recorder.snapshots)} reader passes, {len(inside)} inside publications")
    assert inside


@pytest.mark.parametrize("engine", EVERY_PUBLICATION)
def test_mid_batch_failure_keeps_the_committed_steps(engine, request, tmp_path, monkeypatch):
    with subject_for(engine, request, tmp_path, monkeypatch) as subject:
        recorder = Recorder(subject.reader)
        recorder("before the batch")
        states = subject.break_mid_batch()
        assert_the_injected_failure_is_clean(subject.write)
        recorder("after the failure")
        assert_only_the_first_steps_remain(recorder, subject.committed_steps)
        after = committed_state(subject.reader)
        assert after == states[-1]
        assert after[-1][1] == BATCH - 1


@pytest.mark.parametrize("engine", [publication_method(engine) for engine in PUBLICATION_FAILURES])
def test_failed_publication_leaves_the_state_unchanged(engine, request, tmp_path, monkeypatch):
    with subject_for(engine, request, tmp_path, monkeypatch) as subject:
        subject.fail_publication()


@pytest.mark.parametrize("engine", [publication_method(engine) for engine in APPEND_AFTER_SWAP_FAILURES])
def test_failed_append_after_a_swap_restores_the_earlier_state(engine, request, tmp_path, monkeypatch):
    with subject_for(engine, request, tmp_path, monkeypatch) as subject:
        subject.fail_append()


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
