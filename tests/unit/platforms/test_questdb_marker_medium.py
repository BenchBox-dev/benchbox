from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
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


@pytest.mark.parametrize(
    ("metadata_state", "error"),
    [
        ("absent", None),
        ("empty", None),
        ("interrupted", "Refusing to reuse a tuned database for a notuning run"),
        ("unreadable", "permission denied for metadata"),
    ],
)
def test_managed_questdb_reuse_checks_tuning_evidence(monkeypatch, metadata_state, error):
    adapter = QuestDBAdapter()
    adapter.benchmark_instance = SimpleNamespace(tables={"orders": None})
    adapter.tuning_enabled = False
    connections = []
    statements = []
    interrupted = metadata_state == "interrupted"

    def connect(**params):
        connection = MagicMock()
        cursor = connection.cursor.return_value
        cursor.__enter__.return_value = cursor
        connections.append(connection)

        def execute(sql):
            sql = " ".join(sql.split())
            statements.append(sql)
            if sql == "SELECT table_name FROM tables()":
                rows = [("orders",)]
            elif sql in {'SELECT 1 FROM "orders" LIMIT 1', "SELECT 1"}:
                rows = [(1,)]
            elif sql.startswith("SELECT COUNT(*) FROM benchbox_tuning_metadata"):
                if metadata_state == "absent":
                    raise RuntimeError("table does not exist [table=benchbox_tuning_metadata]")
                if metadata_state == "unreadable":
                    raise RuntimeError("permission denied for metadata")
                rows = [(2 if interrupted else 0,)]
            elif sql.startswith("SELECT table_name, tuning_type, column_name"):
                rows = (
                    [
                        ("__benchbox_tuning_sections__", kind, name, 1, "tuned", None, "questdb")
                        for kind, name in [("run_kind", "run_kind"), ("tuned_table", "orders")]
                    ]
                    if interrupted
                    else []
                )
            elif "tuning_type = 'run_kind'" in sql:
                rows = [(1,)] if interrupted else []
            elif "tuning_type = 'tuned_table'" in sql:
                rows = [("orders", 1, "tuned")] if interrupted else []
            else:
                pytest.fail(f"Unexpected SQL during managed reuse: {sql}")
            cursor.fetchall.return_value = rows
            cursor.fetchone.return_value = rows[0] if rows else None

        cursor.execute.side_effect = execute
        return connection

    monkeypatch.setattr(questdb_module.psycopg, "connect", connect)

    if error:
        with pytest.raises(RuntimeError, match=f"Refusing to reuse the managed database: .*{error}"):
            adapter.handle_existing_database()
        assert not adapter.database_was_reused
    else:
        adapter.handle_existing_database()
        assert adapter.database_was_reused

    assert statements.count('SELECT 1 FROM "orders" LIMIT 1') == 1
    assert len(connections) == 2
    assert all(connection.close.call_count == 1 for connection in connections)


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


def test_an_unlistable_database_is_left_unchanged(tpch: TPCH) -> None:
    database = MagicMock()
    database.cursor.return_value.execute.side_effect = OSError("lost connection")

    with pytest.raises(RuntimeError, match="Could not check which tables"):
        QuestDBAdapter().create_schema(tpch, database)

    statements = [call.args[0] for call in database.cursor.return_value.execute.call_args_list]
    assert statements == ["SELECT table_name FROM tables()"]
