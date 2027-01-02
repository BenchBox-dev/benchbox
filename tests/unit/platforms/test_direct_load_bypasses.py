from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.platforms.base.connection_lifecycle import DATABASE_MARKER
from benchbox.platforms.doris import DorisAdapter
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.platforms.ducklake import DuckLakeAdapter
from benchbox.platforms.gizmosql import GizmoSQLAdapter
from benchbox.platforms.motherduck import MotherDuckAdapter
from benchbox.platforms.singlestore import SingleStoreAdapter
from benchbox.platforms.sqlite import SQLiteAdapter
from benchbox.platforms.starrocks.adapter import StarRocksAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

DDL = "CREATE TABLE orders (id INTEGER)"


def _benchmark(root: Path, *extra: str) -> Any:
    tables = {}
    for name in ("orders", *extra):
        tables[name] = root / f"{name}.tbl"
        tables[name].write_text("4|\n")
    return SimpleNamespace(
        tables=tables,
        get_schema=lambda: {"orders": {}},
        get_create_tables_sql=lambda *_, **__: DDL,
    )


def _ids(connection: Any, table: str) -> list[int]:
    return [row[0] for row in connection.execute(f"SELECT id FROM {table} ORDER BY id").fetchall()]


@pytest.mark.parametrize(
    ("adapter_class", "connect"), [(DuckDBAdapter, duckdb.connect), (SQLiteAdapter, sqlite3.connect)]
)
def test_a_table_only_the_data_source_names_is_refused(adapter_class: type, connect: Any, tmp_path: Path) -> None:
    adapter = adapter_class(database_path=":memory:")
    with closing(connect(":memory:")) as connection:
        connection.execute("CREATE TABLE theirs (id INTEGER)")
        connection.execute("CREATE TABLE extras (id INTEGER)")
        adapter.create_schema(_benchmark(tmp_path), connection)

        with pytest.raises(RuntimeError, match=r"table\(s\) extras .*add rows"):
            adapter.load_data(_benchmark(tmp_path, "extras"), connection, tmp_path)

        assert _ids(connection, "extras") == []
        assert _ids(connection, "orders") == []


@pytest.mark.parametrize("name", ["theirs", "main.theirs"], ids=["plain", "qualified"])
def test_motherduck_refuses_a_table_named_only_by_its_file(name: str, tmp_path: Path) -> None:
    pq.write_table(pa.table({"id": pa.array([4], pa.int32())}), tmp_path / f"{name}.parquet")
    with duckdb.connect() as connection:
        connection.execute("CREATE TABLE theirs (id INTEGER)")

        with pytest.raises(Exception, match="theirs"):
            MotherDuckAdapter(token="unused").load_data(_benchmark(tmp_path), connection, tmp_path)

        assert _ids(connection, "theirs") == []


def test_an_attached_benchbox_database_does_not_vouch_for_the_current_one(tmp_path: Path) -> None:
    adapter = DuckDBAdapter(database_path=":memory:")
    with duckdb.connect() as connection:
        connection.execute(f"ATTACH '{tmp_path / 'marked.db'}' AS marked")
        connection.execute("USE marked")
        adapter.write_database_marker(connection)
        connection.execute("USE memory")
        connection.execute(DDL)

        with pytest.raises(RuntimeError, match=r"table\(s\) orders "):
            adapter.load_data(_benchmark(tmp_path), connection, tmp_path)

        assert _ids(connection, "orders") == []


@pytest.mark.parametrize("operation", ["schema", "load"])
@pytest.mark.parametrize("populated", [True, False])
def test_mixed_case_catalog_cannot_be_claimed(tmp_path: Path, operation: str, populated: bool) -> None:
    adapter = DuckDBAdapter(database_path=":memory:")
    with duckdb.connect() as connection:
        connection.execute("ATTACH ':memory:' AS Sales")
        connection.execute("USE sales")
        connection.execute(DDL)
        if populated:
            connection.execute("INSERT INTO orders VALUES (9)")
        benchmark = _benchmark(tmp_path)
        if operation == "schema":
            with pytest.raises(Exception, match="Failed to create table orders: .*already exists"):
                adapter.create_schema(benchmark, connection)
        else:
            with pytest.raises(RuntimeError, match="refusing to replace table.*orders"):
                adapter.load_data(benchmark, connection, tmp_path)
        assert _ids(connection, "Sales.main.orders") == ([9] if populated else [])
        assert not connection.execute(
            "SELECT 1 FROM duckdb_functions() WHERE function_name = ?", [DATABASE_MARKER]
        ).fetchall()


@pytest.mark.parametrize("alias", ["sales.usa", "sales,usa"])
def test_quoted_search_path_cannot_hide_a_load_target(tmp_path: Path, alias: str) -> None:
    with duckdb.connect() as connection:
        connection.execute(f"""ATTACH ':memory:' AS "{alias}" """)
        connection.execute(f'CREATE TABLE "{alias}".main.orders (id INTEGER)')
        connection.execute(f"""SET search_path = 'main,"{alias}".main'""")
        adapter = DuckDBAdapter(database_path=":memory:")
        adapter.write_database_marker(connection)
        with pytest.raises(RuntimeError, match="orders"):
            adapter.load_data(_benchmark(tmp_path), connection, tmp_path)
        assert _ids(connection, f'"{alias}".main.orders') == []


def test_owner_can_load_into_a_schema_selected_with_different_case(tmp_path: Path) -> None:
    with duckdb.connect() as connection:
        connection.execute("CREATE SCHEMA Sales")
        connection.execute("USE Sales")
        DuckDBAdapter(database_path=":memory:").create_schema(_benchmark(tmp_path), connection)
        connection.execute("USE sales")
        DuckDBAdapter(database_path=":memory:").load_data(_benchmark(tmp_path), connection, tmp_path)
        assert _ids(connection, "Sales.orders") == [4]


def test_an_attached_database_does_not_stop_an_empty_one_from_being_marked(tmp_path: Path) -> None:
    with duckdb.connect() as connection:
        connection.execute(f"ATTACH '{tmp_path / 'other.db'}' AS other")
        connection.execute("CREATE TABLE other.kept (id INTEGER)")
        connection.execute("CREATE VIEW other.seen AS SELECT 1 AS id")
        connection.execute("CREATE SEQUENCE other.counter")
        DuckDBAdapter(database_path=":memory:").create_schema(_benchmark(tmp_path), connection)

        DuckDBAdapter(database_path=":memory:").load_data(_benchmark(tmp_path), connection, tmp_path)

        assert _ids(connection, "orders") == [4]


@pytest.mark.parametrize(
    "setup",
    [
        ["CREATE SCHEMA s2", "CREATE TABLE s2.orders (id INTEGER)", "USE s2"],
        ["CREATE TABLE orders (id INTEGER)", "CREATE SCHEMA s2", "USE s2"],
        ["CREATE TEMP TABLE orders (id INTEGER)"],
    ],
    ids=["users_table_in_the_current_schema", "insert_falls_back_to_main", "temporary_table"],
)
def test_duckdb_evidence_does_not_cover_other_places(setup: list[str], tmp_path: Path) -> None:
    adapter = DuckDBAdapter(database_path=":memory:")
    with duckdb.connect() as connection:
        adapter.create_schema(_benchmark(tmp_path), connection)
        if setup[0].startswith("CREATE TABLE"):
            connection.execute("DROP TABLE orders")
        for statement in setup:
            connection.execute(statement)

        with pytest.raises(RuntimeError, match=r"table\(s\) orders "):
            adapter.load_data(_benchmark(tmp_path), connection, tmp_path)

        assert _ids(connection, "orders") == []


@pytest.mark.parametrize("cls", [MotherDuckAdapter, DuckLakeAdapter])
def test_a_marker_in_another_schema_proves_nothing(cls: type) -> None:
    adapter = object.__new__(cls)
    with duckdb.connect() as connection:
        connection.execute(f"CREATE TABLE {DATABASE_MARKER} (table_name VARCHAR)")
        assert adapter._proves_ownership(connection, {DATABASE_MARKER})
        connection.execute("CREATE SCHEMA s2")
        connection.execute("SET search_path = 's2,main'")

        assert not adapter._proves_ownership(connection, {DATABASE_MARKER})


@pytest.mark.parametrize(
    ("setup", "table"),
    [
        (["CREATE TEMP TABLE orders (id INTEGER)"], "temp.orders"),
        (["ATTACH '{other}' AS other", "CREATE TABLE other.orders (id INTEGER)"], "other.orders"),
    ],
    ids=["temporary", "attached"],
)
def test_sqlite_refuses_a_table_that_main_cannot_vouch_for(setup: list[str], table: str, tmp_path: Path) -> None:
    adapter = SQLiteAdapter(database_path=":memory:")
    with closing(sqlite3.connect(":memory:")) as connection:
        adapter.write_database_marker(connection)
        for statement in setup:
            connection.execute(statement.format(other=tmp_path / "other.db"))

        with pytest.raises(RuntimeError, match=r"table\(s\) orders "):
            adapter.load_data(_benchmark(tmp_path), connection, tmp_path)

        assert _ids(connection, table) == []


class _MySql:
    def __init__(self, current: str, tables: dict[str, list[str]]) -> None:
        self.current = current
        self.tables = tables
        self.statements: list[str] = []
        self._rows: list[tuple[str]] = []

    def cursor(self) -> _MySql:
        return self

    def execute(self, sql: str, *_: Any) -> None:
        self.statements.append(sql)
        if sql.upper().startswith("SELECT DATABASE()"):
            self._rows = [(self.current, self.current)]
        elif sql == "SHOW TABLES":
            self._rows = [(name,) for name in self.tables[self.current]]
        else:
            self._rows = []

    def fetchone(self) -> tuple[str] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[tuple[str]]:
        return self._rows

    def commit(self) -> None:
        pass

    def close(self) -> None:
        pass


@pytest.mark.parametrize("cls", [DorisAdapter, SingleStoreAdapter, StarRocksAdapter])
def test_a_mysql_wire_schema_record_does_not_follow_use(
    cls: type, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("benchbox.platforms.singlestore._s2", object())
    adapter = cls(database="bench")
    connection = _MySql("bench", {"bench": [], "theirs": ["orders"]})
    adapter._scope_created_tables(connection)
    adapter.remember_created_table(DDL)
    connection.current = "theirs"

    with pytest.raises(RuntimeError, match=r"table\(s\) orders "):
        adapter.load_data(_benchmark(tmp_path), connection, tmp_path)


@pytest.mark.parametrize("cls", [DorisAdapter, StarRocksAdapter])
def test_stream_load_refuses_a_connection_outside_the_database_it_writes(cls: type, tmp_path: Path) -> None:
    adapter = cls(database="bench")
    connection = _MySql("elsewhere", {"elsewhere": [DATABASE_MARKER]})

    with pytest.raises(RuntimeError, match=r"table\(s\) orders .*bench"):
        adapter.load_data(_benchmark(tmp_path), connection, tmp_path)


class _Gizmo:
    def __init__(self, schema: str) -> None:
        self.schema = schema
        self.statements: list[str] = []
        self._rows: list[tuple[Any, ...]] = []

    def cursor(self) -> _Gizmo:
        return self

    def execute(self, sql: str, *_: Any) -> _Gizmo:
        self.statements.append(sql)
        if sql == "SELECT current_database(), current_schema()":
            self._rows = [("memory", self.schema)]
        elif "information_schema.tables" in sql:
            self._rows = [(DATABASE_MARKER,)]
        else:
            self._rows = []
        return self

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._rows

    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        pass

    def close(self) -> None:
        pass


def test_gizmosql_refuses_when_its_loader_writes_to_another_schema(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("benchbox.platforms.gizmosql.load_gizmosql_driver", lambda: None)
    adapter = GizmoSQLAdapter(host="h", username="u", password="p")
    loader = _Gizmo("main")
    monkeypatch.setattr(adapter, "_connect", lambda **_: loader)
    monkeypatch.setattr(adapter, "_configure_session", lambda _: None)

    with pytest.raises(RuntimeError, match=r"table\(s\) orders "):
        adapter.load_data(_benchmark(tmp_path), _Gizmo("checked"), tmp_path)

    assert not any(sql.startswith(("INSERT", "INGEST", "SELECT count")) for sql in loader.statements)
