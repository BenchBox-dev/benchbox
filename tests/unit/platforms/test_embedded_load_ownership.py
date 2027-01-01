from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import duckdb
import pytest

from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.platforms.sqlite import SQLiteAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

ENGINES = {"duckdb": (DuckDBAdapter, duckdb.connect), "sqlite": (SQLiteAdapter, sqlite3.connect)}


def _benchmark(root: Path, ddl: str = "CREATE TABLE orders (id INTEGER);") -> Any:
    data = root / "orders.tbl"
    data.write_text("4|\n")
    return SimpleNamespace(
        tables={"orders": data},
        get_schema=lambda: {"orders": {"columns": [{"name": "id", "type": "INTEGER"}]}},
        get_create_tables_sql=lambda *_, **__: ddl,
    )


def _rows(connection: Any) -> list[tuple[int]]:
    return connection.execute("SELECT id FROM orders ORDER BY id").fetchall()


@pytest.fixture(params=list(ENGINES))
def engine(request: pytest.FixtureRequest, tmp_path: Path) -> Any:
    adapter_class, connect = ENGINES[request.param]
    database = tmp_path / "database.db"
    opened: list[Any] = []

    def session(*, force: bool = False) -> tuple[Any, Any]:
        adapter = adapter_class(database_path=str(database), force_recreate=force)
        opened.append(connect(str(database)) if not opened else opened[0])
        return adapter, opened[0]

    yield session
    if opened:
        opened[0].close()


@pytest.mark.parametrize("rows", [[], [(8,)]], ids=["empty", "filled"])
def test_a_direct_load_leaves_a_users_table_unchanged(engine: Any, tmp_path: Path, rows: list[tuple[int]]) -> None:
    adapter, connection = engine()
    connection.execute("CREATE TABLE orders (id INTEGER)")
    for row in rows:
        connection.execute("INSERT INTO orders VALUES (?)", row)
    connection.commit()

    with pytest.raises(RuntimeError, match=r"table\(s\) orders .*add rows"):
        adapter.load_data(_benchmark(tmp_path), connection, tmp_path)

    assert _rows(connection) == rows


@pytest.mark.parametrize("new_session", [False, True], ids=["same_adapter", "new_adapter"])
def test_created_schema_loads_by_hand_and_loads_again(engine: Any, tmp_path: Path, new_session: bool) -> None:
    adapter, connection = engine()
    benchmark = _benchmark(tmp_path)
    adapter.create_schema(benchmark, connection)
    if new_session:
        adapter, connection = engine()

    adapter.load_data(benchmark, connection, tmp_path)
    adapter.load_data(benchmark, connection, tmp_path)

    assert _rows(connection) == [(4,), (4,)]


@pytest.mark.parametrize(
    "ddl", ["CREATE TABLE orders (id INTEGER);", "CREATE TABLE IF NOT EXISTS orders (id INTEGER);"]
)
def test_tables_created_beside_a_users_table_load_only_in_the_creating_session(
    engine: Any, tmp_path: Path, ddl: str
) -> None:
    adapter, connection = engine()
    connection.execute("CREATE TABLE someone_elses (id INTEGER)")
    benchmark = _benchmark(tmp_path, ddl)
    adapter.create_schema(benchmark, connection)

    adapter.load_data(benchmark, connection, tmp_path)

    assert _rows(connection) == [(4,)]
    other, _ = engine()
    with pytest.raises(RuntimeError, match=r"table\(s\) orders "):
        other.load_data(benchmark, connection, tmp_path)
    assert _rows(connection) == [(4,)]


def test_create_if_not_exists_over_a_users_table_is_no_proof(engine: Any, tmp_path: Path) -> None:
    adapter, connection = engine()
    connection.execute("CREATE TABLE orders (id INTEGER)")
    benchmark = _benchmark(tmp_path, "CREATE TABLE IF NOT EXISTS orders (id INTEGER);")
    adapter.create_schema(benchmark, connection)

    with pytest.raises(RuntimeError, match=r"table\(s\) orders "):
        adapter.load_data(benchmark, connection, tmp_path)

    assert _rows(connection) == []


def test_force_recreate_loads_over_an_unproven_table(engine: Any, tmp_path: Path) -> None:
    adapter, connection = engine(force=True)
    connection.execute("CREATE TABLE orders (id INTEGER)")

    adapter.load_data(_benchmark(tmp_path), connection, tmp_path)

    assert _rows(connection) == [(4,)]
