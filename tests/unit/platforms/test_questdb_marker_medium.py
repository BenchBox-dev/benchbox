from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

import benchbox.platforms.questdb as questdb_module
from benchbox import TPCH
from benchbox.platforms.questdb import QuestDBAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

MARKER = "benchbox_database_marker"


class _Cursor:
    description: tuple[()] | None = None
    rowcount = 0

    def __init__(self, database: _Database) -> None:
        self.database = database
        self.rows: list[tuple] = []

    def execute(self, sql: str, params: Any = None) -> None:
        tables = self.database.tables
        self.database.statements.append(sql)
        self.rows = []
        if "FROM tables()" in sql:
            self.rows = [(name,) for name in tables]
        elif match := re.match(r'\s*CREATE TABLE (?:IF NOT EXISTS )?"?(\w+)', sql):
            tables.setdefault(match[1].lower(), [])
        elif match := re.match(r'DROP TABLE IF EXISTS "(\w+)"', sql):
            tables.pop(match[1].lower(), None)

    def fetchall(self) -> list[tuple]:
        return self.rows

    def close(self) -> None:
        pass


class _Database:
    def __init__(self, tables: dict[str, list[int]] | None = None) -> None:
        self.tables = dict(tables or {})
        self.statements: list[str] = []

    def cursor(self) -> _Cursor:
        return _Cursor(self)


@pytest.fixture(autouse=True)
def _driver(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(questdb_module, "psycopg", MagicMock(__version__="3.1.0"))


@pytest.fixture()
def tpch(tmp_path: Path) -> TPCH:
    return TPCH(scale_factor=0.01, output_dir=tmp_path)


def test_direct_schema_creation_keeps_a_users_unmarked_tables(tpch: TPCH) -> None:
    database = _Database({"orders": [7], "customer": [8]})

    with pytest.raises(
        RuntimeError, match="refusing to replace table.*customer, orders.*another server.*--force datagen"
    ):
        QuestDBAdapter().create_schema(tpch, database)

    assert database.tables == {"orders": [7], "customer": [8]}


def test_a_run_keeps_a_users_unmarked_tables(tpch: TPCH) -> None:
    database = _Database({"orders": [7], "customer": [8]})
    adapter = QuestDBAdapter()
    adapter.benchmark_instance = tpch

    with pytest.raises(RuntimeError, match="refusing to replace table.*customer, orders"):
        adapter._setup_fresh_database_phases(tpch, database, None)

    assert database.tables == {"orders": [7], "customer": [8]}


def test_a_fresh_database_is_marked_and_reloadable(tpch: TPCH) -> None:
    database = _Database()
    adapter = QuestDBAdapter()

    for _ in range(2):
        adapter.create_schema(tpch, database)

    assert {MARKER, "orders", "lineitem"} <= set(database.tables)


def test_force_replaces_an_earlier_load_once_and_keeps_other_tables(tpch: TPCH) -> None:
    database = _Database({"orders": [7]})

    QuestDBAdapter(force_recreate=True).create_schema(tpch, database)
    assert database.tables["orders"] == []
    QuestDBAdapter().create_schema(tpch, database)

    assert MARKER in database.tables


def test_force_keeps_unrelated_tables_and_leaves_the_database_unmarked(tpch: TPCH) -> None:
    database = _Database({"orders": [7], "invoices": [9]})

    QuestDBAdapter(force_recreate=True).create_schema(tpch, database)

    assert database.tables["invoices"] == [9]
    assert MARKER not in database.tables


def test_a_drop_in_the_schema_sql_is_skipped_in_an_unmarked_database(
    tpch: TPCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = _Database({"unrelated": [9]})
    adapter = QuestDBAdapter()
    ddl = "DROP TABLE unrelated; CREATE TABLE lineitem (id INT)"
    monkeypatch.setattr(adapter, "_create_schema_with_tuning", lambda *a, **k: ddl)

    adapter.create_schema(tpch, database)

    assert not any(sql.startswith("DROP TABLE") for sql in database.statements)
    assert database.tables == {"unrelated": [9], "lineitem": []}


def test_an_unlistable_database_is_left_unchanged(tpch: TPCH) -> None:
    database = MagicMock()
    database.cursor.return_value.execute.side_effect = OSError("lost connection")

    with pytest.raises(RuntimeError, match="Could not check which tables"):
        QuestDBAdapter().create_schema(tpch, database)

    statements = [call.args[0] for call in database.cursor.return_value.execute.call_args_list]
    assert statements == ["SELECT table_name FROM tables()"]
