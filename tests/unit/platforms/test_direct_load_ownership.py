from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import duckdb
import pytest

from benchbox.platforms.base.connection_lifecycle import DATABASE_MARKER
from benchbox.platforms.base.data_loading import DataSource, DataSourceResolver
from benchbox.platforms.bigquery import BigQueryAdapter
from benchbox.platforms.databend.adapter import DatabendAdapter
from benchbox.platforms.databricks.adapter import DatabricksAdapter
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.platforms.fabric_warehouse import FabricWarehouseAdapter
from benchbox.platforms.gizmosql import GizmoSQLAdapter
from benchbox.platforms.hardcharger import HardchargerAdapter
from benchbox.platforms.motherduck import MotherDuckAdapter
from benchbox.platforms.redshift import RedshiftAdapter
from benchbox.platforms.snowflake import SnowflakeAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]


class _Server:
    def __init__(self, tables: dict[str, list[str]]) -> None:
        self.tables = tables
        self.changes: list[str] = []
        self._result: list[tuple[int]] = []
        self.sfqid = None

    def cursor(self) -> _Server:
        return self

    def close(self) -> None:
        pass

    def dataset(self, *_: Any, **__: Any) -> None:
        return None

    def get_dataset(self, _: Any) -> None:
        return None

    def query(self, sql: str, **_: Any) -> Any:
        self.execute(sql)
        return SimpleNamespace(result=lambda: self._result)

    def execute(self, sql: str, params: Any = None) -> None:
        words = sql.split()
        if created := re.match(r"CREATE (?:OR REPLACE )?TABLE (?:IF NOT EXISTS )?([^\s(]+)", sql.strip()):
            self.tables[self._name(created[1])] = []
        if words[0] in {"CREATE", "DROP", "TRUNCATE", "COPY", "PUT", "INSERT", "DELETE"}:
            self.changes.append(sql)
        if sql == "SELECT CURRENT_DATABASE(), CURRENT_SCHEMA()":
            self._result = [("DB", "PUBLIC")]
        elif sql == "SELECT DB_NAME()":
            self._result = [("DB",)]
        elif sql.startswith("SELECT COUNT(*) FROM"):
            self._result = [(len(self.tables[self._name(words[3])]),)]
        elif sql.startswith("TRUNCATE TABLE"):
            self.tables[self._name(words[2])].clear()
        elif words[:2] == ["COPY", "INTO"]:
            self.tables[self._name(words[2])].append("loaded")
        else:
            self._result = []

    def exec(self, sql: str) -> None:
        self.execute(sql)

    def query_iter(self, sql: str) -> list[tuple[int]]:
        self.execute(sql)
        return self._result

    def fetchone(self) -> tuple[int] | None:
        return self._result[0] if self._result else None

    def fetchall(self) -> list[tuple[int]]:
        return self._result

    @staticmethod
    def _name(identifier: str) -> str:
        return re.sub(r"[\"`\[\]]", "", identifier).split(".")[-1].lower()


_DDL = "CREATE TABLE orders (o_orderkey INTEGER)"


def _bigquery(monkeypatch: pytest.MonkeyPatch, server: _Server) -> Any:
    adapter = BigQueryAdapter(project_id="p", dataset_id="d")

    def overwrite(connection: Any, table_name: str, *_: Any, **__: Any) -> int:
        server.tables[table_name.lower()][:] = ["loaded"]
        return 1

    monkeypatch.setattr(adapter, "_load_table_direct", overwrite)
    monkeypatch.setattr(adapter, "_get_table_row_count", lambda _, name: len(server.tables[name.lower()]))
    return adapter


def _snowflake(monkeypatch: pytest.MonkeyPatch, server: _Server) -> Any:
    return SnowflakeAdapter(account="a", username="u", password="p", compute_resource="w")


def _databend(monkeypatch: pytest.MonkeyPatch, server: _Server) -> Any:
    adapter = DatabendAdapter(host="localhost", username="u", password="p")

    def append(connection: Any, table_name_quoted: str, *_: Any, **__: Any) -> int:
        server.tables["orders"].append("loaded")
        return 1

    monkeypatch.setattr(adapter, "_insert_files_batched", append)
    return adapter


def _fabric(monkeypatch: pytest.MonkeyPatch, server: _Server) -> Any:
    adapter = FabricWarehouseAdapter(workspace="ws", database="wh")

    def append(connection: Any, table_name: str, *_: Any, **__: Any) -> int:
        server.tables[table_name.lower()].append("loaded")
        return 1

    monkeypatch.setattr(adapter, "_load_data_via_onelake", append)
    return adapter


@pytest.fixture(params=[_bigquery, _snowflake, _databend, _fabric], ids=["bigquery", "snowflake", "databend", "fabric"])
def load(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    data_file = tmp_path / "orders.tbl"
    data_file.write_text("1|\n")

    for module in ("bigquery", "snowflake", "databend.adapter", "fabric_warehouse"):
        monkeypatch.setattr(
            f"benchbox.platforms.{module}.check_platform_dependencies", lambda *a, **k: (True, []), raising=False
        )
    monkeypatch.setattr("benchbox.platforms.bigquery.bigquery", MagicMock())
    built: list[Any] = []

    def run(server: _Server, *, create: bool = False, new_session: bool = False, force: bool = False) -> None:
        if new_session or not built:
            adapter = request.param(monkeypatch, server)
            monkeypatch.setattr(adapter, "_get_existing_tables", lambda _: list(server.tables))
            data = DataSource(source_type="test", tables={"orders": [data_file]})
            monkeypatch.setattr(adapter, "_resolve_data_files", lambda *_: data)
            monkeypatch.setattr(adapter, "_create_schema_with_tuning", lambda *a, **k: _DDL)
            built[:] = [adapter]
        built[0].force_recreate = force
        if create:
            built[0].create_schema(SimpleNamespace(get_schema=lambda: {"orders": {}}), server)
        built[0].load_data(SimpleNamespace(), server, tmp_path)

    return run


def test_a_users_rows_survive_a_direct_load(load: Any) -> None:
    server = _Server({"orders": ["a user's row"]})

    with pytest.raises(RuntimeError, match="refusing to replace.*orders"):
        load(server)

    assert server.tables["orders"] == ["a user's row"]
    assert server.changes == []


def test_benchbox_tables_load_a_second_time(load: Any) -> None:
    server = _Server({"orders": [], DATABASE_MARKER: []})

    load(server)
    load(server)

    assert "loaded" in server.tables["orders"]


@pytest.mark.parametrize("rows", [[], ["a user's row"]], ids=["empty", "filled"])
def test_a_users_table_is_refused_whether_or_not_it_holds_rows(load: Any, rows: list[str]) -> None:
    server = _Server({"orders": list(rows), "someone_elses": ["row"]})

    with pytest.raises(RuntimeError, match="refusing to replace.*orders"):
        load(server)

    assert server.tables["orders"] == rows
    assert server.changes == []


def test_force_loads_over_an_unproven_table(load: Any) -> None:
    server = _Server({"orders": []})

    load(server, force=True)

    assert server.tables["orders"] == ["loaded"]


def test_tables_created_in_a_shared_database_load_again_in_the_same_session_only(load: Any) -> None:
    server = _Server({"someone_elses": ["row"]})

    load(server, create=True)
    load(server)

    assert DATABASE_MARKER not in server.tables
    assert "loaded" in server.tables["orders"]
    server.changes.clear()
    with pytest.raises(RuntimeError, match="refusing to replace.*orders"):
        load(server, new_session=True)
    assert server.changes == []
    assert server.tables["someone_elses"] == ["row"]


def test_a_catalog_miss_does_not_authorize_bigquery_overwrite(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("benchbox.platforms.bigquery.bigquery", MagicMock())
    server = _Server({"orders": ["mine"]})
    adapter = _bigquery(monkeypatch, server)
    monkeypatch.setattr(adapter, "_get_existing_tables", lambda _: [])
    data = tmp_path / "orders.tbl"
    data.write_text("1|\n")
    source = DataSource(source_type="test", tables={"orders": [data]})
    monkeypatch.setattr(adapter, "_resolve_data_files", lambda *_: source)

    with pytest.raises(RuntimeError, match="refusing to replace.*orders"):
        adapter.load_data(SimpleNamespace(), server, tmp_path)
    assert server.tables["orders"] == ["mine"]


def test_bigquery_load_cannot_fall_back_from_created_uppercase_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("benchbox.platforms.bigquery.bigquery", MagicMock())
    adapter = BigQueryAdapter(project_id="p", dataset_id="d")
    server = _Server({"orders": ["mine"]})
    monkeypatch.setattr(adapter, "_get_existing_tables", lambda _: ["orders"])
    monkeypatch.setattr(adapter, "_resolve_target_table", lambda *_: ("orders", "lowercase_table"))
    adapter._scope_created_tables(server)
    adapter.remember_created_table_name("ORDERS")
    data = tmp_path / "orders.tbl"
    data.write_text("1|\n")

    with pytest.raises(RuntimeError, match="refusing to replace.*orders"):
        adapter._load_table_direct(server, "orders", [data])

    assert server.tables["orders"] == ["mine"]


def test_snowflake_load_cannot_fall_back_from_created_uppercase_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("benchbox.platforms.snowflake.check_platform_dependencies", lambda *a, **k: (True, []))
    server = _Server({"orders": ["mine"]})
    adapter = _snowflake(monkeypatch, server)
    monkeypatch.setattr(adapter, "_get_existing_tables", lambda _: ["orders"])
    adapter._scope_created_tables(server)
    adapter.remember_created_table_name("ORDERS")
    data = tmp_path / "orders.tbl"
    data.write_text("1|\n")
    execute = server.execute

    def missing_stage(sql: str, params: Any = None) -> None:
        if sql.startswith("PUT") and "@%ORDERS" in sql:
            raise RuntimeError("does not exist or not authorized")
        execute(sql, params)

    monkeypatch.setattr(server, "execute", missing_stage)
    with pytest.raises(RuntimeError, match="refusing to replace.*orders"):
        adapter._load_table_from_stage(server, "orders", "ORDERS", [data], connection=server)

    assert server.tables["orders"] == ["mine"]


@pytest.mark.parametrize(
    ("adapter_class", "config", "namespace_sql"),
    [
        (
            SnowflakeAdapter,
            {"account": "a", "username": "u", "password": "p", "compute_resource": "w"},
            "SELECT CURRENT_DATABASE(), CURRENT_SCHEMA()",
        ),
        (
            RedshiftAdapter,
            {"host": "h", "username": "u", "password": "p", "database": "shop"},
            "SELECT CURRENT_DATABASE(), CURRENT_SCHEMA()",
        ),
        (
            DatabricksAdapter,
            {"server_hostname": "h", "http_path": "/p", "access_token": "t"},
            "SELECT current_catalog(), current_schema()",
        ),
    ],
    ids=["snowflake", "redshift", "databricks"],
)
def test_create_proof_does_not_follow_connection_to_another_schema(
    adapter_class: type, config: dict[str, str], namespace_sql: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(f"{adapter_class.__module__}.check_platform_dependencies", lambda *a, **k: (True, []))
    adapter = adapter_class(**config)
    server = _Server({"someone_elses": ["row"]})
    namespace = ("DB", "FIRST")
    original = server.execute

    def execute(sql: str, params: Any = None) -> None:
        if sql == namespace_sql:
            server._result = [namespace]
        else:
            original(sql, params)

    monkeypatch.setattr(server, "execute", execute)
    monkeypatch.setattr(adapter, "_get_existing_tables", lambda _: list(server.tables))
    monkeypatch.setattr(adapter, "_create_schema_with_tuning", lambda *a, **k: _DDL)
    monkeypatch.setattr(adapter, "_create_database_container", lambda _: None, raising=False)
    adapter.create_schema(SimpleNamespace(get_schema=lambda: {"orders": {}}), server)
    assert "orders" in server.tables

    namespace = ("DB", "SECOND")
    server.tables = {"orders": ["mine"]}
    server.changes.clear()
    data = tmp_path / "orders.tbl"
    data.write_text("1|\n")
    source = DataSource(source_type="test", tables={"orders": [data]})
    for resolver in ("_resolve_data_files", "_resolve_databricks_data_files"):
        monkeypatch.setattr(adapter, resolver, lambda *_: source, raising=False)

    with pytest.raises(RuntimeError, match="refusing to replace.*orders"):
        adapter.load_data(SimpleNamespace(), server, tmp_path)
    assert server.tables["orders"] == ["mine"]
    assert server.changes == []


class _DuckDBSession:
    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)

    def cursor(self) -> _DuckDBSession:
        return self

    def close(self) -> None:
        pass


def _duckdb_engine(adapter_class: type, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(
        f"{adapter_class.__module__}.check_platform_dependencies", lambda *a, **k: (True, []), raising=False
    )
    return adapter_class(**_DUCKDB_ENGINES[adapter_class])


_DUCKDB_ENGINES: dict[type, dict[str, str]] = {
    DuckDBAdapter: {},
    MotherDuckAdapter: {"token": "t"},
    GizmoSQLAdapter: {"username": "u", "password": "p"},
    HardchargerAdapter: {},
}


def _marked_duckdb() -> Any:
    raw = duckdb.connect()
    raw.execute(f"CREATE TABLE {DATABASE_MARKER} (marked INTEGER)")
    return raw


@pytest.mark.parametrize("adapter_class", _DUCKDB_ENGINES, ids=lambda cls: cls.__name__)
def test_a_temporary_table_that_captures_the_name_is_refused(
    adapter_class: type, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = _duckdb_engine(adapter_class, monkeypatch)
    raw = _marked_duckdb()
    raw.execute("CREATE TABLE orders (o_orderkey INTEGER)")
    raw.execute("CREATE TEMPORARY TABLE orders (o_orderkey INTEGER)")

    with pytest.raises(RuntimeError, match=r"table\(s\) orders .*unqualified insert"):
        adapter.require_ownership_to_load(SimpleNamespace(), _DuckDBSession(raw), ["orders"])


def test_gizmosql_refuses_a_loader_session_that_reaches_an_attached_table(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    adapter = _duckdb_engine(GizmoSQLAdapter, monkeypatch)
    raw = _marked_duckdb()
    raw.execute("ATTACH ':memory:' AS theirs")
    raw.execute("CREATE TABLE theirs.main.orders (o_orderkey INTEGER)")
    loader = raw.cursor()
    loader.execute("SET search_path = 'memory.main,theirs.main'")
    data = tmp_path / "orders.tbl"
    data.write_text("1|\n")
    source = DataSource(source_type="test", tables={"orders": [data]})
    monkeypatch.setattr(DataSourceResolver, "resolve", lambda *_: source)
    monkeypatch.setattr(adapter, "require_writable", lambda *_: None)
    monkeypatch.setattr(adapter, "_connect", lambda **_: _DuckDBSession(loader))
    monkeypatch.setattr(adapter, "_configure_session", lambda _: None)
    loads: list[str] = []
    monkeypatch.setattr(adapter, "load_table_files", lambda _, table, *a: loads.append(table) or 0)

    with pytest.raises(RuntimeError, match=r"table\(s\) orders .*unqualified insert"):
        adapter.load_data(SimpleNamespace(), _DuckDBSession(raw), tmp_path)
    assert loads == []
