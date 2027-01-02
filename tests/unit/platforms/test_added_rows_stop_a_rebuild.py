from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import duckdb
import pytest

from benchbox.platforms.base.connection_lifecycle import DATABASE_MARKER
from benchbox.platforms.base.models import DatabaseValidationResult
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.tpch import TPCH
from tests.unit.platforms.test_server_database_marker import _ServerAdapter

pytestmark = [pytest.mark.unit, pytest.mark.fast]

LOADED = {
    "customer": 1_500,
    "lineitem": 60_000,
    "nation": 25,
    "orders": 15_000,
    "part": 2_000,
    "partsupp": 8_000,
    "region": 5,
    "supplier": 100,
}
REBUILDING = "Any rows that BenchBox did not load into it are lost"
ONE_ORDER_TOO_MANY = r"holds more rows than this run loads: orders \(15,001 rows, at most 15,000 expected\)"


def _file_adapter(database: Path, **config: Any) -> DuckDBAdapter:
    adapter = DuckDBAdapter(database_path=str(database), **config)
    adapter.benchmark_instance = TPCH(scale_factor=0.01, output_dir=database.parent / "data")
    return adapter


def _file_database(tmp_path: Path, **rows: int) -> Path:
    database = tmp_path / "bench.duckdb"
    adapter = _file_adapter(database)
    connection = adapter.create_connection()
    adapter.write_database_marker(connection)
    for table, count in (LOADED | rows).items():
        if count:
            connection.execute(f"CREATE TABLE {table} AS SELECT * FROM range({count})")
    adapter.close_connection(connection)
    return database


def _orders(database: Path) -> int:
    with closing(duckdb.connect(str(database))) as connection:
        return connection.execute("SELECT count(*) FROM orders").fetchone()[0]


class _ResetInPlaceAdapter(_ServerAdapter):
    resets_tables_in_place = True

    def reset_database_in_place(self, **connection_config: Any) -> bool:
        self.drop_calls.append("reset")
        return True


def _server_adapter(kind: type[_ServerAdapter], tmp_path: Path, **rows: int) -> _ServerAdapter:
    storage = tmp_path / "server"
    with closing(sqlite3.connect(storage)) as connection:
        connection.execute(f"CREATE TABLE {DATABASE_MARKER} (id INTEGER)")
        for table, count in (LOADED | rows).items():
            connection.execute(f"CREATE TABLE {table} (id INTEGER)")
            connection.executemany(f"INSERT INTO {table} VALUES (?)", ((value,) for value in range(count)))
        connection.commit()
    adapter = kind(storage)
    adapter.scale_factor = 0.01
    return adapter


@pytest.mark.parametrize("region_rows", [5, 0], ids=["all tables", "a table is missing"])
def test_a_file_database_with_an_added_row_is_left_alone(tmp_path: Path, region_rows: int):
    database = _file_database(tmp_path, orders=15_001, region=region_rows)

    with pytest.raises(RuntimeError, match=ONE_ORDER_TOO_MANY) as refusal:
        _file_adapter(database).create_connection()

    assert "--force datagen" in str(refusal.value)
    assert _orders(database) == 15_001


def test_force_rebuilds_a_file_database_with_an_added_row(tmp_path: Path):
    database = _file_database(tmp_path, orders=15_001)
    adapter = _file_adapter(database, force_recreate=True)

    with closing(adapter.create_connection()) as connection:
        assert connection.execute("SHOW TABLES").fetchall() == []


@pytest.mark.parametrize("region", [5, 0])
def test_python_run_uses_the_benchmark_scale_before_removing_orders(tmp_path: Path, region: int) -> None:
    database = _file_database(tmp_path, orders=15_001, region=region)
    benchmark = TPCH(scale_factor=0.01, output_dir=tmp_path / "source")
    adapter = DuckDBAdapter(database_path=str(database))
    with pytest.raises(RuntimeError, match=ONE_ORDER_TOO_MANY):
        adapter.run_benchmark(benchmark)
    assert _orders(database) == 15_001


def test_a_file_database_with_missing_rows_is_rebuilt_after_a_warning(tmp_path: Path, caplog):
    database = _file_database(tmp_path, orders=14_999)

    with closing(_file_adapter(database).create_connection()) as connection:
        assert connection.execute("SHOW TABLES").fetchall() == []

    messages = [record.getMessage() for record in caplog.records]
    problem, notice, deletion = (
        next(index for index, message in enumerate(messages) if text in message)
        for text in ("found 14,999", REBUILDING, "Deleted database file")
    )
    assert problem < notice < deletion
    assert str(database) in messages[notice]


@pytest.mark.parametrize("kind", [_ServerAdapter, _ResetInPlaceAdapter])
def test_a_server_database_with_an_added_row_is_left_alone(tmp_path: Path, kind: type[_ServerAdapter]):
    adapter = _server_adapter(kind, tmp_path, orders=15_001)

    with pytest.raises(RuntimeError, match=ONE_ORDER_TOO_MANY):
        adapter.handle_existing_database()

    assert adapter.drop_calls == []


@pytest.mark.parametrize("kind", [_ServerAdapter, _ResetInPlaceAdapter])
def test_a_server_database_with_missing_rows_is_rebuilt_after_a_warning(
    tmp_path: Path, caplog, kind: type[_ServerAdapter]
):
    adapter = _server_adapter(kind, tmp_path, orders=14_999)

    adapter.handle_existing_database()

    assert len(adapter.drop_calls) == 1
    assert sum(REBUILDING in record.getMessage() for record in caplog.records) == 1


def test_a_new_or_complete_database_gets_neither_message(tmp_path: Path, caplog):
    database = _file_database(tmp_path)
    adapter = _file_adapter(database)

    adapter.create_connection().close()

    assert adapter.database_was_reused is True
    assert not [record for record in caplog.records if REBUILDING in record.getMessage()]


def test_a_complete_refreshed_database_keeps_its_own_rule(tmp_path: Path, monkeypatch):
    adapter = _file_adapter(_file_database(tmp_path, orders=15_001))
    refreshed = DatabaseValidationResult(
        is_valid=False,
        can_reuse=False,
        issues=["refreshed"],
        warnings=[],
        tables_valid=True,
        refreshed=True,
        extra_rows=("orders",),
    )
    monkeypatch.setattr(adapter, "_validate_database_compatibility", lambda **_: refreshed)

    with pytest.raises(RuntimeError, match="Refusing to reuse or recreate database"):
        adapter.handle_existing_database()
