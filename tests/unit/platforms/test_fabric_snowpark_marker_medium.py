from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

import benchbox.platforms.fabric_warehouse as fabric_module
import benchbox.platforms.snowpark_connect as snowpark_module
from benchbox import TPCH
from benchbox.core.exceptions import ConfigurationError
from benchbox.core.tuning.metadata import TuningMetadataManager
from benchbox.platforms.fabric_warehouse import FabricWarehouseAdapter
from benchbox.platforms.snowpark_connect import SnowparkConnectAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

MARKER = "benchbox_database_marker"


class _FabricCursor:
    def __init__(self, database: _FabricDatabase) -> None:
        self.database = database
        self.rows: list[tuple] = []

    def execute(self, sql: str, params: Any = None) -> None:
        tables = self.database.tables
        self.database.statements.append(sql)
        self.rows = []
        if sql == "SELECT DB_NAME()":
            self.rows = [("wh",)]
        elif "SELECT TABLE_NAME" in sql:
            self.rows = [(name,) for schema, name in tables if schema == params[0]]
        elif match := re.match(r"SELECT COUNT\(\*\) FROM \[(\w+)\]\.\[(\w+)\]", sql):
            self.rows = [(len(tables[match.groups()]),)]
        elif "EXEC('CREATE TABLE" in sql:
            schema, name = re.search(r"CREATE TABLE (\w+)\.(\w+)", sql).groups()
            tables.setdefault((schema, name), [])
        elif match := re.match(r"DROP TABLE IF EXISTS \[(\w+)\]\.\[(\w+)\]", sql):
            tables.pop(match.groups(), None)
        elif match := re.match(r"\s*CREATE TABLE \[?(\w+)\]?\.\[?(\w+)", sql):
            tables[match.groups()] = []

    def fetchone(self) -> tuple | None:
        return self.rows[0] if self.rows else None

    def fetchall(self) -> list[tuple]:
        return self.rows

    def close(self) -> None:
        pass


class _FabricDatabase:
    def __init__(self, tables: dict[tuple[str, str], list[int]] | None = None) -> None:
        self.tables = dict(tables or {})
        self.statements: list[str] = []

    def cursor(self) -> _FabricCursor:
        return _FabricCursor(self)


class _SnowparkQuery:
    def __init__(self, rows: list[tuple]) -> None:
        self.rows = rows

    def collect(self) -> list[tuple]:
        return self.rows


class _SnowparkSession:
    def __init__(self, tables: dict[str, list[int]] | None = None) -> None:
        self.tables = dict(tables or {})
        self.statements: list[str] = []

    def sql(self, statement: str) -> _SnowparkQuery:
        self.statements.append(statement)
        if "INFORMATION_SCHEMA.TABLES" in statement:
            return _SnowparkQuery([(name.upper(),) for name in self.tables])
        if match := re.search(r"CREATE TABLE IF NOT EXISTS (\w+)", statement):
            self.tables.setdefault(match[1], [])
        elif match := re.match(r"TRUNCATE TABLE (\w+)", statement):
            self.tables.pop(match[1], None)
        elif match := re.match(r"COPY INTO (\w+)", statement):
            self.tables[match[1]] = [1]
        elif match := re.match(r'SELECT COUNT\(\*\) FROM "?(\w+)', statement):
            return _SnowparkQuery([(len(self.tables[match[1].lower()]),)])
        return _SnowparkQuery([])


class _LocatedSnowparkSession(_SnowparkSession):
    def __init__(self, schemas: dict[tuple[str, str], dict[str, list[int]]], current: tuple[str, str] | None) -> None:
        super().__init__()
        self.schemas = schemas
        self._database, self._schema = current or (None, None)
        self._enter()

    def _enter(self) -> None:
        if self._database and self._schema:
            self.tables = self.schemas.setdefault((self._database, self._schema), {})

    def sql(self, statement: str) -> _SnowparkQuery:
        if match := re.match(r"USE DATABASE (\w+)", statement):
            self._database, self._schema = match[1], None
        elif match := re.match(r"USE SCHEMA (\w+)", statement):
            self._schema = match[1]
            self._enter()
        elif self._database is None and "INFORMATION_SCHEMA" in statement:
            raise RuntimeError("Cannot perform SELECT. This session does not have a current database.")
        return super().sql(statement)


@pytest.fixture(autouse=True)
def _drivers(monkeypatch: pytest.MonkeyPatch) -> None:
    class DriverError(Exception):
        pass

    monkeypatch.setattr(fabric_module, "pyodbc", type("pyodbc", (), {"Error": DriverError}))
    monkeypatch.setattr(fabric_module, "check_platform_dependencies", lambda *a, **k: (True, []))
    monkeypatch.setattr(snowpark_module, "SNOWPARK_AVAILABLE", True)


def _benchmark(tmp_path: Path) -> TPCH:
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    for table in ("customer", "orders"):
        (data / f"{table}.tbl").write_text("1|\n")
    return TPCH(scale_factor=0.01, output_dir=data)


def _fabric(tmp_path: Path, schema: str) -> FabricWarehouseAdapter:
    adapter = FabricWarehouseAdapter(workspace="ws", database="wh", schema=schema)
    adapter.benchmark_instance = _benchmark(tmp_path)
    return adapter


def _snowpark(tmp_path: Path) -> SnowparkConnectAdapter:
    adapter = SnowparkConnectAdapter(account="a", user="u", password="p", database="shop", schema="public")
    adapter.benchmark_instance = _benchmark(tmp_path)
    return adapter


@pytest.mark.parametrize("current", [None, ("shop", "theirs")], ids=["no-database", "another-schema"])
def test_snowpark_checks_and_loads_the_configured_schema(tmp_path: Path, current: tuple[str, str] | None) -> None:
    schemas = {("shop", "theirs"): {"orders": [7]}}
    session = _LocatedSnowparkSession(schemas, current)

    _snowpark(tmp_path).load_data(_benchmark(tmp_path), session, tmp_path / "data")

    assert schemas["shop", "public"]["orders"] == [1]
    assert schemas["shop", "theirs"] == {"orders": [7]}


def test_snowpark_refuses_a_users_table_in_the_configured_schema_from_another_one(tmp_path: Path) -> None:
    schemas = {("shop", "public"): {"orders": [7]}}
    session = _LocatedSnowparkSession(schemas, ("shop", "empty"))

    with pytest.raises(RuntimeError, match=r"table\(s\) .*orders"):
        _snowpark(tmp_path).load_data(_benchmark(tmp_path), session, tmp_path / "data")

    assert schemas["shop", "public"] == {"orders": [7]}


@pytest.mark.parametrize("schema", ["dbo", "bench"])
def test_fabric_keeps_a_users_unmarked_tables(tmp_path: Path, schema: str) -> None:
    database = _FabricDatabase({(schema, "orders"): [7], (schema, "customer"): [8]})
    adapter = _fabric(tmp_path, schema)

    with pytest.raises(RuntimeError, match="refusing to replace table.*customer, orders.*--force datagen is refused"):
        adapter._setup_fresh_database_phases(adapter.benchmark_instance, database, None)

    assert database.tables == {(schema, "orders"): [7], (schema, "customer"): [8]}


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("engine", ["fabric", "snowpark"])
def test_marked_schema_keeps_added_rows_before_any_table_is_replaced(tmp_path: Path, engine: str, complete: bool):
    adapter = _fabric(tmp_path, "bench") if engine == "fabric" else _snowpark(tmp_path)
    tables = {key: [1] for key in adapter.benchmark_instance.get_schema()} if complete else {}
    tables.update({"orders": [5] * 15_001, "benchbox_database_marker": []})
    if engine == "fabric":
        connection = _FabricDatabase({("bench", k): v for k, v in tables.items()})
    else:
        connection = _SnowparkSession(tables)
    before = dict(connection.tables)
    with pytest.raises(RuntimeError, match=r"orders \(15,001 rows, at most 15,000 expected"):
        adapter._setup_fresh_database_phases(adapter.benchmark_instance, connection, None)
    assert connection.tables == before
    assert not any(sql.startswith(("DROP", "TRUNCATE", "COPY", "PUT")) for sql in connection.statements)


def test_snowpark_keeps_a_users_unmarked_tables(tmp_path: Path) -> None:
    session = _SnowparkSession({"orders": [7], "customer": [8]})
    adapter = _snowpark(tmp_path)

    with pytest.raises(RuntimeError, match="refusing to replace table.*customer, orders.*--force datagen is refused"):
        adapter._setup_fresh_database_phases(adapter.benchmark_instance, session, None)

    assert session.tables == {"orders": [7], "customer": [8]}
    assert not [s for s in session.statements if s.startswith(("TRUNCATE", "COPY", "REMOVE", "PUT"))]


@pytest.mark.parametrize("schema", ["dbo", "bench"])
def test_fabric_direct_schema_creation_keeps_a_users_unmarked_tables(tmp_path: Path, schema: str) -> None:
    database = _FabricDatabase({(schema, "orders"): [7], (schema, "customer"): [8]})
    adapter = FabricWarehouseAdapter(workspace="ws", database="wh", schema=schema)

    with pytest.raises(RuntimeError, match="refusing to replace table.*customer, orders"):
        adapter.create_schema(_benchmark(tmp_path), database)

    assert database.tables == {(schema, "orders"): [7], (schema, "customer"): [8]}


def test_snowpark_direct_load_keeps_a_users_unmarked_tables(tmp_path: Path) -> None:
    session = _SnowparkSession({"orders": [7], "customer": [8]})
    adapter = SnowparkConnectAdapter(account="a", user="u", password="p", database="shop", schema="public")
    benchmark = _benchmark(tmp_path)

    with pytest.raises(RuntimeError, match="refusing to replace table.*customer, orders"):
        adapter.load_data(benchmark, session, benchmark.output_dir)

    assert session.tables == {"orders": [7], "customer": [8]}


@pytest.mark.parametrize("schema", ["dbo", "bench"])
def test_fabric_direct_fresh_schema_is_marked_and_reloadable(tmp_path: Path, schema: str) -> None:
    database = _FabricDatabase()
    adapter = FabricWarehouseAdapter(workspace="ws", database="wh", schema=schema)
    benchmark = _benchmark(tmp_path)

    for _ in range(2):
        adapter.create_schema(benchmark, database)

    assert {(schema, MARKER), (schema, "orders")} <= set(database.tables)


def test_snowpark_reloads_a_database_it_marked(tmp_path: Path) -> None:
    session = _SnowparkSession()
    adapter = _snowpark(tmp_path)

    for _ in range(2):
        adapter.write_database_marker(session)
        adapter.load_data(adapter.benchmark_instance, session, adapter.benchmark_instance.output_dir)

    assert {MARKER, "orders"} <= set(session.tables)


def test_questdb_marker_columns_carry_no_length() -> None:
    adapter = SimpleNamespace(platform_name="QuestDB", canonical_platform_type="questdb")
    connection = MagicMock()

    TuningMetadataManager(adapter, connection=connection).create_marker_table(MARKER)

    executed = connection.cursor.return_value.execute.call_args[0][0]
    assert "table_name VARCHAR, tuning_type VARCHAR)" in executed


def test_fabric_refuses_forced_runs_before_connecting(tmp_path: Path) -> None:
    adapter = FabricWarehouseAdapter(workspace="ws", database="wh", force_recreate=True)

    with pytest.raises(RuntimeError, match="does not support --force datagen"):
        adapter.create_connection()


def test_snowpark_refuses_forced_runs_before_connecting(tmp_path: Path) -> None:
    adapter = SnowparkConnectAdapter(account="a", user="u", password="p", database="shop", force_recreate=True)

    with pytest.raises(RuntimeError, match="does not support --force datagen"):
        adapter.create_connection()


def test_forced_direct_calls_change_nothing(tmp_path: Path) -> None:
    benchmark = _benchmark(tmp_path)
    database = _FabricDatabase({("dbo", "orders"): [7]})
    session = _SnowparkSession({"orders": [7]})
    fabric = FabricWarehouseAdapter(workspace="ws", database="wh", force_recreate=True)
    snowpark = SnowparkConnectAdapter(account="a", user="u", password="p", database="shop", force_recreate=True)

    with pytest.raises(RuntimeError, match="does not support --force datagen"):
        fabric.create_schema(benchmark, database)
    with pytest.raises(RuntimeError, match="does not support --force datagen"):
        snowpark.load_data(benchmark, session, benchmark.output_dir)

    assert database.statements == []
    assert session.statements == []


def test_snowpark_direct_load_checks_the_given_directory_before_creating_anything(tmp_path: Path) -> None:
    benchmark = _benchmark(tmp_path)
    data_dir = tmp_path / "other"
    data_dir.mkdir()
    manifest = {"version": 2, "tables": {"orders": {"formats": {"parquet": [{"path": "orders_2.parquet"}]}}}}
    (data_dir / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    session = _SnowparkSession()

    with pytest.raises(ConfigurationError, match="'orders'.*missing or empty.*orders_2"):
        _snowpark(tmp_path).load_data(benchmark, session, data_dir)

    assert session.statements == []


def test_table_listings_ignore_the_stored_case(tmp_path: Path) -> None:
    database = _FabricDatabase({("dbo", "DimAccount"): []})
    session = _SnowparkSession({"DimAccount": []})

    assert _fabric(tmp_path, "dbo")._get_existing_tables(database) == ["dimaccount"]
    assert _snowpark(tmp_path)._get_existing_tables(session) == ["dimaccount"]
