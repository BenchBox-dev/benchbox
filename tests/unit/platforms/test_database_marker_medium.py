from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import duckdb
import pytest

from benchbox import SSB, TPCH
from benchbox.platforms.base import PlatformAdapter
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.platforms.sqlite import SQLiteAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

ENGINES = ["duckdb", "sqlite", "chdb"]


def _adapter(engine: str, path: Path, **config: Any) -> PlatformAdapter:
    if engine == "duckdb":
        adapter: PlatformAdapter = DuckDBAdapter(database_path=str(path), **config)
    elif engine == "sqlite":
        adapter = SQLiteAdapter(database_path=str(path), **config)
    else:
        pytest.importorskip("chdb")
        from benchbox.platforms.clickhouse.adapter import ClickHouseAdapter

        adapter = ClickHouseAdapter(_deployment_selector="local", database_path=str(path), **config)
    workload = SSB if engine == "sqlite" else TPCH
    adapter.benchmark_instance = workload(scale_factor=0.01, output_dir=path.parent / "data")
    return adapter


def _database_path(engine: str, tmp_path: Path) -> Path:
    return tmp_path / f"run.{'chdb' if engine == 'chdb' else engine}"


def _sql(engine: str, path: Path, *statements: str) -> list[tuple]:
    if engine == "duckdb":
        with duckdb.connect(str(path)) as connection:
            return [connection.execute(statement).fetchall() for statement in statements][-1]
    if engine == "sqlite":
        with closing(sqlite3.connect(path)) as connection, connection:
            return [connection.execute(statement).fetchall() for statement in statements][-1]
    client = _chdb_client(path)
    try:
        return [list(client.execute(statement)) for statement in statements][-1]
    finally:
        client.close()


def _chdb_client(path: Path) -> Any:
    from benchbox.platforms.clickhouse.client import ClickHouseLocalClient

    return ClickHouseLocalClient(db_path=str(path))


def _user_tables(engine: str, path: Path) -> None:
    suffix = " ENGINE = MergeTree ORDER BY id" if engine == "chdb" else ""
    _sql(
        engine,
        path,
        f"CREATE TABLE supplier (id INTEGER){suffix}",
        f"CREATE TABLE customer (id INTEGER){suffix}",
        "INSERT INTO supplier VALUES (7)",
    )


def _interrupted_run(engine: str, path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _adapter(engine, path)
    suffix = " ENGINE = MergeTree ORDER BY id" if engine == "chdb" else ""

    def create_one_table(benchmark: Any, connection: Any) -> float:
        connection.execute(f"CREATE TABLE customer (id INTEGER){suffix}")
        raise KeyboardInterrupt

    monkeypatch.setattr(adapter, "create_schema", create_one_table)
    with pytest.raises(KeyboardInterrupt):
        adapter.open_loaded_database(adapter.benchmark_instance, database_path=str(path))


def _open(adapter: PlatformAdapter) -> None:
    adapter.close_connection(adapter.create_connection())


@pytest.mark.parametrize("engine", ENGINES)
def test_users_own_database_is_refused_and_left_intact(engine: str, tmp_path: Path) -> None:
    path = _database_path(engine, tmp_path)
    _user_tables(engine, path)
    before = path.read_bytes() if path.is_file() else None

    with pytest.raises(RuntimeError, match=r"no BenchBox marker.*--force datagen") as refusal:
        _open(_adapter(engine, path))

    assert str(path) in str(refusal.value)
    if before is not None:
        assert path.read_bytes() == before
    assert _sql(engine, path, "SELECT id FROM supplier") == [(7,)]


@pytest.mark.parametrize("engine", ENGINES)
def test_starting_a_run_does_not_mark_a_users_database(engine: str, tmp_path: Path) -> None:
    path = _database_path(engine, tmp_path)
    _user_tables(engine, path)
    connect = {"duckdb": duckdb.connect, "sqlite": sqlite3.connect, "chdb": _chdb_client}[engine]
    adapter = _adapter(engine, path)
    connection = connect(path)
    adapter.write_database_marker(connection)
    connection.close()

    with pytest.raises(RuntimeError, match="no BenchBox marker"):
        _open(_adapter(engine, path))

    assert _sql(engine, path, "SELECT id FROM supplier") == [(7,)]


@pytest.mark.parametrize(
    "statement", ["CREATE MACRO mine() AS 1", "CREATE SEQUENCE mine", "CREATE TYPE mine AS ENUM ('a')"]
)
def test_duckdb_file_without_tables_but_with_user_objects_is_kept(tmp_path: Path, statement: str) -> None:
    path = tmp_path / "run.duckdb"
    _sql("duckdb", path, statement)

    assert _adapter("duckdb", path).may_delete_database(database_path=str(path)) is False


@pytest.mark.parametrize(
    "statements",
    [
        ("CREATE DATABASE mine", "CREATE TABLE mine.notes (id Int32) ENGINE = MergeTree ORDER BY id"),
        ("CREATE FUNCTION mine AS (x) -> x + 1",),
    ],
    ids=["other-database", "function"],
)
def test_chdb_folder_with_user_objects_outside_the_current_database_is_kept(
    tmp_path: Path, statements: tuple[str, ...]
) -> None:
    pytest.importorskip("chdb")
    path = _database_path("chdb", tmp_path)
    _sql("chdb", path, *statements)

    assert _adapter("chdb", path).may_delete_database(database_path=str(path)) is False


def test_sqlite_marker_adds_nothing_to_the_catalog(tmp_path: Path) -> None:
    path = tmp_path / "run.sqlite"
    with closing(sqlite3.connect(path)) as connection:
        _adapter("sqlite", path).write_database_marker(connection)
        connection.commit()

    assert _sql("sqlite", path, "SELECT name FROM sqlite_master") == []
    _sql("sqlite", path, "CREATE TABLE supplier (id INTEGER)")
    assert _adapter("sqlite", path).may_delete_database(database_path=str(path)) is True


@pytest.mark.parametrize("engine", ENGINES)
def test_unmarked_incomplete_database_is_replaced_with_force(engine: str, tmp_path: Path) -> None:
    path = _database_path(engine, tmp_path)
    _user_tables(engine, path)

    adapter = _adapter(engine, path, force_recreate=True)
    _open(adapter)

    assert adapter.database_was_reused is False
    with pytest.raises(Exception, match="(?i)supplier"):
        _sql(engine, path, "SELECT id FROM supplier")


@pytest.mark.parametrize("engine", ENGINES)
def test_interrupted_run_is_replaced_without_force(
    engine: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _database_path(engine, tmp_path)
    _interrupted_run(engine, path, monkeypatch)

    adapter = _adapter(engine, path)
    _open(adapter)

    assert adapter.database_was_reused is False
    with pytest.raises(Exception, match="(?i)customer"):
        _sql(engine, path, "SELECT id FROM customer")


def test_complete_database_without_a_marker_is_still_reused(tmp_path: Path) -> None:
    path = tmp_path / "run.duckdb"
    first = _adapter("duckdb", path)
    benchmark = first.benchmark_instance
    benchmark.generate_data()
    first.close_connection(first.open_loaded_database(benchmark, database_path=str(path)))
    tables = sorted(name for (name,) in _sql("duckdb", path, "SHOW TABLES"))
    assert tables == sorted(name.lower() for name in benchmark.get_schema())
    _sql("duckdb", path, "DROP MACRO IF EXISTS benchbox_database_marker")

    second = _adapter("duckdb", path)
    _open(second)

    assert second.database_was_reused is True


@pytest.mark.parametrize("platform", ["datafusion", "polars"])
def test_directory_platforms_keep_a_users_files(platform: str, tmp_path: Path) -> None:
    pytest.importorskip(platform)
    if platform == "datafusion":
        from benchbox.platforms.datafusion import DataFusionAdapter as Adapter
    else:
        from benchbox.platforms.polars_platform import PolarsAdapter as Adapter

    working_dir = tmp_path / "mine"
    working_dir.mkdir()
    duckdb.sql("SELECT 7 AS id").write_parquet(str(working_dir / "orders.parquet"))
    adapter = Adapter(working_dir=str(working_dir))
    adapter.benchmark_instance = TPCH(scale_factor=0.01, output_dir=tmp_path / "data")

    _open(adapter)

    assert duckdb.read_parquet(str(working_dir / "orders.parquet")).fetchall() == [(7,)]
