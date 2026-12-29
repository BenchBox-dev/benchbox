from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from benchbox.platforms.lakesail import LakeSailAdapter
from benchbox.platforms.pyspark.session import SparkSessionManager
from benchbox.platforms.pyspark.sql_adapter import PySparkSQLAdapter
from benchbox.platforms.timescaledb import TimescaleDBAdapter

pytestmark = [pytest.mark.medium, pytest.mark.unit]


def test_a_refused_presto_drop_keeps_the_records_of_the_remaining_tables(monkeypatch):
    import benchbox.platforms.presto as presto

    remaining = ["benchbox_database_marker", "benchbox_tuning_metadata", "customer", "lineitem"]

    class Cursor:
        def execute(self, sql):
            if sql.startswith("DROP TABLE"):
                table = sql.rsplit(".", 1)[1]
                if table == "lineitem":
                    raise RuntimeError("access denied")
                remaining.remove(table)
            elif sql.startswith("DROP SCHEMA"):
                remaining.clear()

        def fetchall(self):
            return [(table,) for table in remaining]

        def close(self):
            pass

    connection = SimpleNamespace(cursor=Cursor, close=lambda: None)
    monkeypatch.setattr(
        presto, "prestodb", SimpleNamespace(dbapi=SimpleNamespace(connect=lambda **_params: connection))
    )
    adapter = presto.PrestoAdapter(catalog="memory", schema="shared")
    monkeypatch.setattr(adapter, "_validate_catalog_exists", lambda catalog: catalog)
    monkeypatch.setattr(adapter, "check_server_database_exists", lambda **_config: True)

    with pytest.raises(RuntimeError, match="could not drop table lineitem: access denied"):
        adapter.drop_database()

    assert remaining == ["benchbox_database_marker", "benchbox_tuning_metadata", "lineitem"]


PLATFORMS = ("lakesail-auto", "lakesail-external", "pyspark")


class _Server:
    def __init__(self, tables, *, running=True, fail_listing_after_drop=False):
        self.databases = {"default": [], "shared": list(tables)}
        self.running = running
        self.fail_listing_after_drop = fail_listing_after_drop
        self.temporary_views: list[str] = []
        self.sessions: list[_Session] = []
        self.log: list[tuple[str, _Session, str]] = []

    def get_or_create(self):
        if not self.sessions or self.sessions[-1].stopped:
            self.sessions.append(_Session(self))
        return self.sessions[-1]

    def statements(self, prefix):
        return [(session, sql) for kind, session, sql in self.log if kind == "sql" and sql.startswith(prefix)]


class _Session:
    def __init__(self, server):
        self.server = server
        self.stopped = False
        self.stops = 0
        self.current = "default"
        self.version = "4.0.0"
        self.sparkContext = MagicMock()
        self.conf = MagicMock()
        self.catalog = SimpleNamespace(listDatabases=self._databases, listTables=self._tables, listFunctions=list)

    def _require_live(self):
        if self.stopped:
            raise RuntimeError("session is closed")
        if not self.server.running:
            raise RuntimeError("server is not running")

    def _databases(self):
        self._require_live()
        if self.server.fail_listing_after_drop and self.server.statements("DROP"):
            raise RuntimeError("connection reset")
        return [SimpleNamespace(name=name) for name in self.server.databases]

    def _tables(self):
        self._require_live()
        self.server.log.append(("check", self, self.current))
        tables = [SimpleNamespace(name=name, isTemporary=False) for name in self.server.databases[self.current]]
        return tables + [SimpleNamespace(name=name, isTemporary=True) for name in self.server.temporary_views]

    def sql(self, statement):
        self._require_live()
        self.server.log.append(("sql", self, statement))
        words = statement.split()
        if words[0] == "USE":
            self.current = words[-1]
        elif words[:2] == ["DROP", "DATABASE"]:
            del self.server.databases[words[4]]
        elif words[:2] == ["CREATE", "DATABASE"]:
            self.server.databases.setdefault(words[-1], [])
        return MagicMock()

    def stop(self):
        self.stops += 1
        self.stopped = True


class _Builder:
    def __init__(self, server):
        self.server = server
        self.addresses: list[str] = []

    def remote(self, address):
        self.addresses.append(address)
        return self

    def config(self, *args):
        return self

    def getOrCreate(self):
        return self.server.get_or_create()

    def create(self):
        self.server.sessions.append(_Session(self.server))
        return self.server.sessions[-1]


def _forced(adapter):
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"lineitem": {}})
    adapter.force_recreate = True
    return adapter


@pytest.fixture
def harness():
    patches = []

    def start(platform, tables=("lineitem",), **server_options):
        auto = platform == "lakesail-auto"
        server = _Server(tables, running=not auto, **server_options)
        builder = _Builder(server)
        process = MagicMock()
        process.terminate.side_effect = lambda: setattr(server, "running", False)

        def auto_start(adapter):
            server.running = True
            adapter._managed_server_process = process

        if platform == "pyspark":
            patches.extend(
                [
                    patch("benchbox.platforms.pyspark.sql_adapter.PYSPARK_AVAILABLE", True),
                    patch("benchbox.platforms.spark.SparkSession", MagicMock()),
                    patch("benchbox.platforms.pyspark.session.PYSPARK_AVAILABLE", True),
                    patch.object(SparkSessionManager, "_java_validated", True),
                    patch.object(SparkSessionManager, "_session", None),
                    patch.object(SparkSessionManager, "_refcount", 0),
                    patch.object(SparkSessionManager, "_config", None),
                    patch.object(SparkSessionManager, "_create_session", lambda config: server.get_or_create()),
                ]
            )
        else:
            patches.extend(
                [
                    patch("benchbox.platforms.lakesail.SparkSession", SimpleNamespace(builder=builder)),
                    patch("benchbox.platforms.lakesail.is_spark_connect_reachable", lambda endpoint: server.running),
                    patch.dict("sys.modules", {"pysail": MagicMock()}),
                    patch.object(LakeSailAdapter, "_auto_start_local_server", auto_start),
                ]
            )
        for active in patches:
            active.start()
        if platform == "pyspark":
            adapter = PySparkSQLAdapter(database="shared")
        else:
            adapter = LakeSailAdapter(database="shared", endpoint="sc://sail.test:50051")
        return _forced(adapter), server, builder, process

    yield start
    for active in reversed(patches):
        active.stop()


def _assert_released(platform, server, process):
    assert [session.stops for session in server.sessions] == [1]
    if platform == "pyspark":
        assert SparkSessionManager._refcount == 0
    assert process.terminate.call_count == (1 if platform == "lakesail-auto" else 0)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_nonforced_run_keeps_compatible_benchmark_tables(harness, platform):
    adapter, server, _, _ = harness(platform)
    adapter.force_recreate = False
    with patch.object(adapter, "_validate_database_tunings", return_value=SimpleNamespace(is_valid=True, warnings=[])):
        session = adapter.create_connection()

    assert adapter.database_was_reused
    assert session.current == "shared"
    assert server.databases["shared"] == ["lineitem"]
    assert server.statements("DROP") == []


@pytest.mark.parametrize("platform", PLATFORMS)
def test_forced_run_drops_the_database_it_checked_and_connects(harness, platform):
    adapter, server, builder, process = harness(platform)
    server.temporary_views = ["revenue_view"]

    session = adapter.create_connection()

    checked = [(used, database) for kind, used, database in server.log if kind == "check"]
    assert checked == [(session, "shared")]
    assert server.statements("DROP") == [(session, "DROP DATABASE IF EXISTS shared CASCADE")]
    assert set(builder.addresses) <= {"sc://sail.test:50051"}
    assert session.current == "shared"
    assert server.databases["shared"] == []
    assert session.stops == 0
    assert process.terminate.call_count == 0

    adapter.close_connection(session)

    _assert_released(platform, server, process)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_forced_run_refuses_an_unrelated_table_without_sending_a_drop(harness, platform):
    adapter, server, _, process = harness(platform, tables=("lineitem", "payroll"))

    with pytest.raises(RuntimeError, match="payroll"):
        adapter.create_connection()

    assert server.statements("DROP") == []
    assert server.databases["shared"] == ["lineitem", "payroll"]
    assert [session.stops for session in server.sessions] == [1]
    if platform == "pyspark":
        assert SparkSessionManager._refcount == 0


@pytest.mark.parametrize("platform", ["lakesail-auto", "lakesail-external"])
def test_failed_check_after_the_drop_does_not_claim_nothing_changed(harness, platform):
    adapter, server, _, _ = harness(platform, fail_listing_after_drop=True)

    with pytest.raises(RuntimeError, match="Could not check whether database 'shared' exists") as failure:
        adapter.create_connection()

    assert server.statements("DROP")
    assert "left unchanged" not in str(failure.value)


def test_tigerdata_refuses_a_forced_run_before_connecting():
    with patch("benchbox.platforms.postgresql.psycopg") as driver:
        adapter = TimescaleDBAdapter(
            _deployment_selector="cloud", host="test.tsdb.cloud.timescale.com", password="secret", force_recreate=True
        )

        with pytest.raises(RuntimeError, match="TigerData.*does not support --force datagen"):
            adapter.handle_existing_database()

    driver.connect.assert_not_called()
