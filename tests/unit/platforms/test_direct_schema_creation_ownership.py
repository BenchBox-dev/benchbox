from __future__ import annotations

import re
import sqlite3
from contextlib import closing, nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import duckdb
import pytest

from benchbox.core.tuning.applied_ledger import PHASE_DDL, AppliedTuningLedger, recording_connection
from benchbox.platforms.athena import AthenaAdapter
from benchbox.platforms.azure_synapse import AzureSynapseAdapter
from benchbox.platforms.base.connection_lifecycle import DATABASE_MARKER
from benchbox.platforms.base.data_loading import DataSource, DataSourceResolver
from benchbox.platforms.bigquery import BigQueryAdapter
from benchbox.platforms.databend.adapter import DatabendAdapter
from benchbox.platforms.databricks.adapter import DatabricksAdapter
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.platforms.firebolt import FireboltAdapter
from benchbox.platforms.gizmosql import GizmoSQLAdapter
from benchbox.platforms.hardcharger import HardchargerAdapter
from benchbox.platforms.lakesail import LakeSailAdapter
from benchbox.platforms.motherduck import MotherDuckAdapter
from benchbox.platforms.pg_duckdb import PgDuckDBAdapter
from benchbox.platforms.postgresql import PostgreSQLAdapter
from benchbox.platforms.presto import PrestoAdapter
from benchbox.platforms.redshift import RedshiftAdapter
from benchbox.platforms.snowflake import SnowflakeAdapter
from benchbox.platforms.spark import SparkAdapter
from benchbox.platforms.trino import TrinoAdapter
from benchbox.platforms.velox import VeloxAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

_DDL = "CREATE TABLE lineitem (l_orderkey INTEGER); CREATE TABLE orders (o_orderkey INTEGER)"
_BENCHMARK = SimpleNamespace(get_schema=lambda: {"lineitem": {}, "orders": {}})
_USER_ROWS = ["a user's row"]


class _Server:
    def __init__(self, tables: dict[str, list[str]] | None = None) -> None:
        self.tables = dict(tables or {})
        self._result: list[tuple[Any, ...]] = []
        self.description = None
        self.rowcount = 0
        self.unlisted: set[str] = set()
        self.folded_schema: str | None = None
        self.functions: list[Any] = []
        self.catalog = SimpleNamespace(
            listTables=self._spark_tables,
            listFunctions=lambda: self.functions,
            clearCache=lambda: None,
            currentCatalog=lambda: "spark_catalog",
            currentDatabase=lambda: "bench",
        )

    def dataset(self, *_: Any, **__: Any) -> None:
        return None

    def get_dataset(self, _: Any) -> None:
        return None

    def list_tables(self, _: Any) -> list[Any]:
        return [SimpleNamespace(table_id=name) for name in self._listed()]

    def query(self, sql: str, **_: Any) -> Any:
        self.execute(sql)
        return SimpleNamespace(
            result=lambda: self._result,
            job_id="job",
            created=None,
            started=None,
            ended=None,
            total_bytes_billed=0,
            total_bytes_processed=0,
            slot_millis=0,
        )

    def cursor(self) -> _Server:
        return self

    def close(self) -> None:
        pass

    def commit(self) -> None:
        pass

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._result

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._result[0] if self._result else None

    def exec(self, sql: str) -> None:
        self.execute(sql)

    def query_iter(self, sql: str) -> list[tuple[Any, ...]]:
        self.execute(sql)
        return self._result

    def sql(self, sql: str) -> Any:
        self.execute(sql)
        return SimpleNamespace(collect=lambda: self._result)

    def _spark_tables(self) -> list[Any]:
        return [SimpleNamespace(name=name, isTemporary=False) for name in self._listed()]

    def _listed(self) -> list[str]:
        return [name for name in self.tables if name not in self.unlisted]

    def execute(self, sql: str, params: Any = None) -> None:
        self._result = []
        text = " ".join(sql.split())
        if text == "SET use_cached_result":
            self._result = [("use_cached_result", "false")]
            return
        if text.startswith("SELECT COUNT(*) FROM"):
            self._result = [(0,)]
            return
        if text.startswith("SHOW TABLES IN"):
            self._result = [("default", name, False) for name in self._listed()]
            return
        if re.match(r"SHOW TABLES|SELECT .*(information_schema\.tables|system\.tables)", text, re.IGNORECASE):
            missed = self.folded_schema and params and params[0] != self.folded_schema and "lower(" not in sql.lower()
            self._result = [] if missed else [(name,) for name in self._listed()]
            return
        drop = re.search(r"DROP TABLE (?:IF EXISTS )?([^\s()]+)", text, re.IGNORECASE)
        if drop:
            self.tables.pop(self._name(drop[1]), None)
            return
        create = re.search(r"CREATE (OR REPLACE )?(?:EXTERNAL )?TABLE (IF NOT EXISTS )?([^\s()]+)", text, re.IGNORECASE)
        if create:
            name = self._name(create[3])
            if name in self.tables and create[2]:
                return
            if name in self.tables and not create[1]:
                raise RuntimeError(f"Table {name} already exists")
            self.tables[name] = []

    @staticmethod
    def _name(identifier: str) -> str:
        return re.sub(r"[\"`\[\]]", "", identifier).split(".")[-1].lower()


_ADAPTERS = {
    "trino": (TrinoAdapter, {"catalog": "memory"}),
    "presto": (PrestoAdapter, {"catalog": "memory"}),
    "redshift": (RedshiftAdapter, {"host": "h", "username": "u", "password": "p", "database": "shop"}),
    "firebolt-core": (FireboltAdapter, {"url": "http://localhost:3473"}),
    "bigquery": (BigQueryAdapter, {"project_id": "p", "dataset_id": "d"}),
    "databend": (DatabendAdapter, {"host": "localhost", "username": "u", "password": "p"}),
    "synapse": (AzureSynapseAdapter, {"server": "h", "username": "u", "password": "p", "database": "shop"}),
    "snowflake": (SnowflakeAdapter, {"account": "a", "username": "u", "password": "p", "compute_resource": "w"}),
    "databricks": (DatabricksAdapter, {"server_hostname": "h", "http_path": "/p", "access_token": "t"}),
    "spark": (SparkAdapter, {}),
    "lakesail": (LakeSailAdapter, {}),
    "velox": (VeloxAdapter, {}),
}


@pytest.fixture(params=sorted(_ADAPTERS))
def adapter(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Any:
    adapter_class, config = _ADAPTERS[request.param]
    for module in {adapter_class.__module__, *(base.__module__ for base in adapter_class.__mro__)}:
        monkeypatch.setattr(f"{module}.check_platform_dependencies", lambda *a, **k: (True, []), raising=False)
    monkeypatch.setattr("benchbox.platforms.bigquery.bigquery", MagicMock())
    built = adapter_class(**config)
    monkeypatch.setattr(built, "_create_schema_with_tuning", lambda *a, **k: _DDL)
    return built


def test_a_users_table_is_named_and_left_intact(adapter: Any) -> None:
    server = _Server({"orders": _USER_ROWS})

    with pytest.raises(RuntimeError, match="refusing to replace.*orders"):
        adapter.create_schema(_BENCHMARK, server)

    assert server.tables["orders"] is _USER_ROWS


def test_a_database_loaded_directly_can_be_loaded_again(adapter: Any) -> None:
    server = _Server()

    adapter.create_schema(_BENCHMARK, server)
    server.tables["orders"].append("loaded row")
    adapter.create_schema(_BENCHMARK, server)

    assert DATABASE_MARKER in server.tables
    assert {"lineitem", "orders"} <= set(server.tables)


def test_force_recreate_still_replaces_an_unmarked_table(adapter: Any) -> None:
    server = _Server({"orders": list(_USER_ROWS)})
    adapter.force_recreate = True

    adapter.create_schema(_BENCHMARK, server)

    assert server.tables["orders"] == []


def test_athena_loads_again_without_a_marker_and_keeps_a_users_table(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("benchbox.platforms.athena.check_platform_dependencies", lambda *a, **k: (True, []))
    athena = AthenaAdapter(
        s3_bucket="bucket", region="us-east-1", aws_access_key_id="not-a-key", aws_secret_access_key="not-a-secret"
    )
    monkeypatch.setattr(athena, "_create_schema_with_tuning", lambda *a, **k: _DDL)
    server = _Server({"orders": _USER_ROWS})

    athena.create_schema(_BENCHMARK, server)
    athena.create_schema(_BENCHMARK, server)

    assert server.tables["orders"] is _USER_ROWS
    assert DATABASE_MARKER not in server.tables


@pytest.mark.parametrize("already_there", [{}, {"someone_elses": _USER_ROWS}], ids=["new", "shared"])
def test_a_run_that_marks_before_creating_is_not_refused(adapter: Any, already_there: dict[str, list[str]]) -> None:
    server = _Server(already_there)
    adapter.benchmark_instance = _BENCHMARK

    adapter.write_database_marker(server)
    adapter.create_schema(_BENCHMARK, server)

    assert {"lineitem", "orders"} <= set(server.tables)
    assert (DATABASE_MARKER in server.tables) is not bool(already_there)


@pytest.mark.parametrize("adapter", ["lakesail", "spark", "velox"], indirect=True)
@pytest.mark.parametrize("temporary", [False, True])
def test_a_users_spark_function_prevents_the_ownership_marker(adapter: Any, temporary: bool) -> None:
    server = _Server()
    server.functions = [SimpleNamespace(name="users_function", isTemporary=temporary)]

    adapter.create_schema(_BENCHMARK, server)

    assert (DATABASE_MARKER in server.tables) is temporary


def test_postgresql_commits_the_marker_with_the_tables(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("benchbox.platforms.postgresql.psycopg", MagicMock(__version__="3.1.0"))
    adapter = PostgreSQLAdapter()
    monkeypatch.setattr(adapter, "_create_schema_with_tuning", lambda *a, **k: "CREATE TABLE orders (id INT)")
    monkeypatch.setattr(adapter, "_marker_table_schema", lambda: None)
    monkeypatch.setattr(adapter, "_use_load_schema", lambda connection: None)
    path = tmp_path / "schema.sqlite"
    with closing(sqlite3.connect(path)) as connection, closing(sqlite3.connect(path)) as reader:
        adapter._new_marker_connection = connection
        adapter._new_marker_namespace = adapter._creation_target(connection)
        adapter._deferred_marker = True
        adapter._pending_marker_commit = False
        connection.execute("BEGIN")

        adapter.create_schema(object(), connection)

        committed = reader.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
    assert committed == [(DATABASE_MARKER,), ("orders",)]


@pytest.mark.parametrize(("adapter_class", "nested"), [(PostgreSQLAdapter, True), (PgDuckDBAdapter, False)])
def test_marker_transaction_is_nested_only_where_savepoints_work(
    adapter_class: Any, nested: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("benchbox.platforms.postgresql.psycopg", MagicMock(__version__="3.1.0"))
    adapter = adapter_class()
    monkeypatch.setattr(adapter, "_create_schema_with_tuning", lambda *a, **k: "CREATE TABLE orders (id INT)")
    monkeypatch.setattr(adapter, "_verify_partitioning_catalog", lambda _connection: None)
    published: list[bool] = []
    monkeypatch.setattr(adapter, "_publish_server_marker", lambda *_: published.append(True))
    connection = MagicMock()
    open_work: list[bool] = []
    entered: list[bool] = []
    connection.cursor.return_value.execute.side_effect = lambda *_: open_work.append(True)
    connection.commit.side_effect = open_work.clear
    connection.transaction.side_effect = lambda: entered.append(bool(open_work)) or MagicMock()
    adapter._new_marker_connection = connection
    adapter._new_marker_namespace = adapter._creation_target(connection)
    adapter._deferred_marker = True
    adapter._pending_marker_commit = False
    open_work.clear()

    adapter.create_schema(object(), connection)

    assert entered == [nested]
    assert published == [True]
    assert not open_work


def test_external_table_mode_does_not_skip_the_check(adapter: Any) -> None:
    server = _Server({"orders": _USER_ROWS})
    adapter.table_mode = "external"

    with pytest.raises(RuntimeError, match="refusing to replace.*orders"):
        adapter.create_schema(_BENCHMARK, server)

    assert server.tables["orders"] is _USER_ROWS


_DROP_AFTER_ERROR = {"trino", "presto", "firebolt-core", "databend", "spark", "lakesail", "velox"}


@pytest.mark.parametrize("adapter", sorted(_DROP_AFTER_ERROR), indirect=True)
def test_a_table_the_listing_missed_is_not_dropped(adapter: Any) -> None:
    server = _Server({"orders": _USER_ROWS, "someone_elses": []})
    server.unlisted = {"orders"}

    with pytest.raises(RuntimeError, match="refusing to replace.*orders"):
        adapter.create_schema(_BENCHMARK, server)

    assert server.tables["orders"] is _USER_ROWS


@pytest.mark.parametrize("adapter", ["databend"], indirect=True)
@pytest.mark.parametrize("recording", [False, True])
def test_a_marker_created_during_schema_creation_does_not_prove_a_hidden_table(adapter: Any, recording: bool) -> None:
    server = _Server({"orders": list(_USER_ROWS)})
    server.unlisted = {"orders"}
    connection = server
    if recording:
        adapter.benchmark_instance = _BENCHMARK
        adapter.write_database_marker(server)
        connection = recording_connection(server, AppliedTuningLedger(), PHASE_DDL, execute_verbs=("exec",))

    with pytest.raises(RuntimeError, match="refusing to replace.*orders"):
        adapter.create_schema(_BENCHMARK, connection)

    assert server.tables["orders"] == _USER_ROWS
    assert DATABASE_MARKER not in server.tables


@pytest.mark.parametrize("adapter", ["bigquery", "snowflake", "redshift", "synapse"], indirect=True)
@pytest.mark.parametrize("conditional", [False, True])
def test_hidden_schema_collision_is_not_destroyed(adapter: Any, conditional: bool, monkeypatch) -> None:
    if conditional:
        monkeypatch.setattr(
            adapter,
            "_create_schema_with_tuning",
            lambda *a, **kw: _DDL.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS "),
        )
    server = _Server({"orders": list(_USER_ROWS)})
    server.unlisted = {"orders"}

    with pytest.raises(RuntimeError, match="orders"):
        adapter.create_schema(_BENCHMARK, server)

    assert server.tables["orders"] == _USER_ROWS
    assert DATABASE_MARKER not in server.tables


@pytest.mark.parametrize("adapter", ["databend", "redshift", "synapse", "bigquery", "snowflake"], indirect=True)
def test_unowned_schema_cannot_discard_unlisted_rows(adapter: Any, monkeypatch) -> None:
    monkeypatch.setattr(
        adapter,
        "_create_schema_with_tuning",
        lambda *a, **kw: "/* reset */ DROP TABLE IF EXISTS orders; " + _DDL,
    )
    server = _Server({"orders": list(_USER_ROWS)})
    server.unlisted = {"orders"}

    with pytest.raises(RuntimeError, match="orders"):
        adapter.create_schema(_BENCHMARK, server)

    assert server.tables["orders"] == _USER_ROWS
    assert DATABASE_MARKER not in server.tables


@pytest.mark.parametrize("adapter", ["databend"], indirect=True)
def test_interrupted_schema_does_not_publish_a_database_marker(adapter: Any) -> None:
    server = _Server({"orders": list(_USER_ROWS)})
    server.unlisted = {"orders"}
    execute = server.execute

    def interrupt(sql: str, params: Any = None) -> None:
        execute(sql, params)
        if re.search(r"\bCREATE TABLE [`\"]?lineitem\b", sql, re.IGNORECASE):
            raise KeyboardInterrupt

    server.execute = interrupt
    with pytest.raises(KeyboardInterrupt):
        adapter.create_schema(_BENCHMARK, server)

    assert "lineitem" in server.tables
    assert DATABASE_MARKER not in server.tables
    assert server.tables["orders"] == _USER_ROWS


def test_postgres_marker_inspection_does_not_roll_back_caller_work() -> None:
    server = _Server()
    caller_transaction = ["inserted by caller"]
    server.rollback = caller_transaction.clear
    adapter = SimpleNamespace(schema="public", supports_extensions=False)

    assert PostgreSQLAdapter.unlisted_objects_in_database(adapter, server) == []
    assert caller_transaction == ["inserted by caller"]


def test_redshift_does_not_borrow_a_marker_from_a_case_variant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("benchbox.platforms.redshift.check_platform_dependencies", lambda *a, **k: (True, []))
    adapter = RedshiftAdapter(host="h", username="u", password="p", database="shop", schema="Bench")
    monkeypatch.setattr(adapter, "_create_schema_with_tuning", lambda *a, **k: _DDL)
    server = _Server({"orders": list(_USER_ROWS)})
    execute = server.execute

    def query(sql: str, params: Any = None) -> None:
        if "information_schema.tables" in sql.lower() and "lower(table_schema)" in sql.lower():
            server._result = [("orders",), (DATABASE_MARKER,)]
        elif sql.strip().lower() == "select current_schema()":
            server._result = [("Bench",)]
        else:
            execute(sql, params)

    monkeypatch.setattr(server, "execute", query)
    with pytest.raises(RuntimeError, match="refusing to replace.*orders"):
        adapter.create_schema(_BENCHMARK, server)

    assert server.tables["orders"] == _USER_ROWS


def test_redshift_finds_tables_in_a_mixed_case_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("benchbox.platforms.redshift.check_platform_dependencies", lambda *a, **k: (True, []))
    redshift = RedshiftAdapter(host="h", username="u", password="p", database="shop", schema="Bench")
    monkeypatch.setattr(redshift, "_create_schema_with_tuning", lambda *a, **k: _DDL)
    server = _Server({"orders": _USER_ROWS})
    server.folded_schema = "bench"

    with pytest.raises(RuntimeError, match="refusing to replace.*orders"):
        redshift.create_schema(_BENCHMARK, server)

    assert server.tables["orders"] is _USER_ROWS


class _Catalogue(_Server):
    def __init__(self, tables: dict[str, list[str]] | None = None) -> None:
        super().__init__(tables)
        self.reads: list[str] = []

    def execute(self, sql: str, params: Any = None) -> None:
        text = " ".join(sql.split())
        if text.upper().startswith(("SELECT", "SHOW")):
            self.reads.append(text)
        if text.upper().startswith("SELECT CURRENT_"):
            self._result = [("db", "bench")]
            return
        super().execute(sql, params)


class _RecordingDuckDB:
    def __init__(self, connection: Any = None, reads: list[str] | None = None) -> None:
        self._connection = connection or duckdb.connect()
        self.reads: list[str] = [] if reads is None else reads

    def cursor(self) -> _RecordingDuckDB:
        return _RecordingDuckDB(self._connection.cursor(), self.reads)

    def execute(self, sql: str, *args: Any) -> Any:
        if sql.lstrip().upper().startswith(("SELECT", "SHOW")):
            self.reads.append(" ".join(sql.split()))
        return self._connection.execute(sql, *args)

    def adbc_ingest(self, table_name: str, data: Any, mode: str) -> int:
        assert mode == "append"
        self._connection.register("ingested", data)
        return self._connection.execute(f'INSERT INTO "{table_name}" SELECT * FROM ingested').fetchone()[0]

    def fetch_arrow_table(self) -> Any:
        return self._connection.to_arrow_table()

    def commit(self) -> None:
        return None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)


_COUNTED = {
    "postgresql": (PostgreSQLAdapter, {"username": "u", "password": "p"}),
    "duckdb": (DuckDBAdapter, {}),
    "motherduck": (MotherDuckAdapter, {"token": "t"}),
    "gizmosql": (GizmoSQLAdapter, {"username": "u", "password": "p"}),
    "hardcharger": (HardchargerAdapter, {}),
    **{name: _ADAPTERS[name] for name in ("redshift", "snowflake", "databricks")},
}
_ON_DUCKDB = {"duckdb", "motherduck", "gizmosql", "hardcharger"}
_LOADED = _ON_DUCKDB | {"postgresql"}


def _counted(name: str, monkeypatch: pytest.MonkeyPatch, tables: int) -> tuple[Any, Any, Any]:
    adapter_class, config = _COUNTED[name]
    for module in {base.__module__ for base in adapter_class.__mro__}:
        monkeypatch.setattr(f"{module}.check_platform_dependencies", lambda *a, **k: (True, []), raising=False)
    adapter = adapter_class(**config)
    names = [f"t{index}" for index in range(tables)]
    ddl = "; ".join(f"CREATE TABLE {table} (c INTEGER)" for table in names)
    monkeypatch.setattr(adapter, "_create_schema_with_tuning", lambda *a, **k: ddl)
    if name == "snowflake":
        monkeypatch.setattr(adapter, "_create_database_container", lambda _: None)
    benchmark = SimpleNamespace(
        get_schema=lambda: {table: {"columns": [{"name": "c", "type": "INTEGER"}]} for table in [*names, "late"]}
    )
    if name == "hardcharger":
        monkeypatch.setattr("benchbox.platforms.hardcharger.translate_schema_with_tpcds_fk_strip", lambda *a: ddl)
    if name == "gizmosql":
        monkeypatch.setattr(adapter, "_schema_statements", lambda _: list(zip(ddl.split("; "), names)))
    if name in _ON_DUCKDB:
        benchmark.get_create_tables_sql = lambda **_: ddl
        connection = _RecordingDuckDB()
        connection.execute("CREATE TABLE someone_elses (c INTEGER)")
    else:
        connection = _Catalogue({"someone_elses": list(_USER_ROWS)})
    return adapter, benchmark, connection


_TABLE_READ = re.compile(r'SELECT (COUNT\(\*\) FROM (?!information_schema)|\* FROM "?t\d+"? LIMIT 0$)', re.IGNORECASE)


def _load(
    name: str, adapter: Any, benchmark: Any, connection: Any, tables: int, path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if name not in _LOADED:
        adapter.require_ownership_to_load(benchmark, connection)
        return
    names = [f"t{index}" for index in range(tables)]
    data = path / f"{tables}.parquet"
    duckdb.execute(f"COPY (SELECT 1 AS c) TO '{data}' (FORMAT parquet)")
    source = DataSource(source_type="test", tables={table: [data] for table in names})
    monkeypatch.setattr(DataSourceResolver, "resolve", lambda *_: source)
    if name == "motherduck":
        monkeypatch.setattr("benchbox.platforms.motherduck.parquet_loader_files", lambda *_: source.tables)
    if name == "gizmosql":
        monkeypatch.setattr(adapter, "require_writable", lambda *_: None)
        monkeypatch.setattr(adapter, "_connect", lambda **_: connection.cursor())
        monkeypatch.setattr(adapter, "_configure_session", lambda _: None)
    if name == "postgresql":
        connection.copy = lambda _: nullcontext(MagicMock())
    adapter.load_data(benchmark, connection, path)


@pytest.mark.parametrize("name", sorted(_COUNTED))
def test_catalogue_reads_do_not_grow_with_the_number_of_tables(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def reads(tables: int) -> tuple[int, int]:
        adapter, benchmark, connection = _counted(name, monkeypatch, tables)
        adapter.create_schema(benchmark, connection)
        created = len(connection.reads)
        _load(name, adapter, benchmark, connection, tables, tmp_path, monkeypatch)
        loaded = [sql for sql in connection.reads[created:] if not _TABLE_READ.match(sql)]
        assert loaded
        return created, len(loaded)

    assert reads(3) == reads(12)


@pytest.mark.parametrize("name", ["databricks", "redshift", "snowflake"])
def test_a_load_check_reads_the_namespace_and_the_tables_once(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter, benchmark, connection = _counted(name, monkeypatch, 3)
    adapter.create_schema(benchmark, connection)
    connection.reads.clear()
    listings: list[Any] = []
    listing = adapter._get_existing_tables
    monkeypatch.setattr(adapter, "_get_existing_tables", lambda c: listings.append(c) or listing(c))

    adapter.require_ownership_to_load(benchmark, connection)

    assert len([sql for sql in connection.reads if sql.upper().startswith("SELECT CURRENT_")]) == 1
    assert len(listings) == 1


@pytest.mark.parametrize("name", sorted(_COUNTED))
def test_a_table_created_by_someone_else_after_schema_creation_is_refused(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter, benchmark, connection = _counted(name, monkeypatch, 3)
    adapter.create_schema(benchmark, connection)
    connection.execute("CREATE TABLE late (c INTEGER)")

    with pytest.raises(RuntimeError, match=r"table\(s\) late "):
        adapter.require_ownership_to_load(benchmark, connection)


def test_selecting_the_postgresql_load_schema_again_keeps_the_search_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("benchbox.platforms.postgresql.check_platform_dependencies", lambda *a, **k: (True, []))
    adapter = PostgreSQLAdapter(username="u", password="p", schema="public")
    server = sqlite3.connect(":memory:")
    settings = {"search_path": '"$user", public'}

    def set_config(name: str, value: str, local: int) -> str:
        settings[name] = value
        return value

    server.create_function("current_setting", 1, settings.__getitem__)
    server.create_function("set_config", 3, set_config)
    server.create_function("split_part", 3, lambda text, separator, part: text.split(separator)[part - 1])
    server.create_function("concat_ws", 3, lambda separator, *parts: separator.join(filter(None, parts)))

    for _ in range(3):
        server.execute(adapter._search_path_sql())

    assert settings["search_path"] == 'public, "$user", public'
