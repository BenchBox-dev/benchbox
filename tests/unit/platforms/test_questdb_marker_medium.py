from __future__ import annotations

import re
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import duckdb
import pytest

import benchbox.platforms.questdb as questdb_module
from benchbox import TPCH
from benchbox.core.tuning.interface import UnifiedTuningConfiguration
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
        elif match := re.match(r'SELECT COUNT\(\*\) FROM "?(\w+)', sql):
            self.rows = [(len(tables[match[1]]),)]
        elif match := re.match(r'\s*CREATE TABLE (?:IF NOT EXISTS )?"?(\w+)', sql):
            tables.setdefault(match[1].lower(), [])
        elif match := re.match(r'DROP TABLE IF EXISTS "(\w+)"', sql):
            tables.pop(match[1].lower(), None)

    def fetchone(self) -> tuple | None:
        return self.rows[0] if self.rows else None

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
    monkeypatch.setattr(questdb_module, "psycopg", SimpleNamespace(__version__="3.1.0", Error=RuntimeError))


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

    def connect():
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

    monkeypatch.setattr(adapter, "_open_connection", connect)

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


class _ManagedConnection:
    def __init__(self, database):
        self.database = database
        self.fail_on = None

    def close(self):
        pass

    def commit(self):
        pass

    def cursor(self):
        cursor = MagicMock()
        cursor.__enter__.return_value = cursor

        def execute(sql, params=None):
            if self.fail_on and self.fail_on in sql:
                raise OSError("interrupted replacement")
            if sql == "SELECT table_name FROM tables()":
                sql = "SELECT table_name FROM duckdb_tables()"
            if params is not None:
                sql = sql.replace("%s", "?")
            cursor.fetchall.return_value = self.database.execute(sql, params).fetchall()
            cursor.fetchone.return_value = next(iter(cursor.fetchall.return_value), None)

        cursor.execute.side_effect = execute
        return cursor


@pytest.mark.parametrize("with_unrelated", [False, True])
def test_managed_reload_invalidates_previous_tuning(monkeypatch, with_unrelated):
    with closing(duckdb.connect()) as database:
        connection = _ManagedConnection(database)

        def adapter(tuned, *, force=False, table="orders", with_primary_key=False):
            result = QuestDBAdapter(force_recreate=force)
            result.benchmark_instance = SimpleNamespace(tables={table: None})
            result.tuning_enabled = tuned
            result.unified_tuning_configuration = UnifiedTuningConfiguration()
            result.unified_tuning_configuration.primary_keys.enabled = with_primary_key
            monkeypatch.setattr(result, "_open_connection", lambda: connection)
            monkeypatch.setattr(result, "_check_load_source", lambda _benchmark: None)
            monkeypatch.setattr(
                result, "_create_schema_with_tuning", lambda *_args, **_kw: f"CREATE TABLE {table} (id INT)"
            )
            return result

        def load(result, table="orders", *, complete=True):
            result.handle_existing_database()
            assert not result.database_was_reused
            result.write_database_marker(connection)
            if result.tuning_enabled:
                result._prepare_tuned_schema(result.benchmark_instance, connection)
            result.create_schema(result.benchmark_instance, connection)
            database.execute(f"INSERT INTO {table} VALUES (1)")
            if result.tuning_enabled and complete:
                assert result.save_tuning_metadata(connection)

        def check(tuned, table="orders", *, with_primary_key=False):
            result = adapter(tuned, table=table, with_primary_key=with_primary_key)
            result.handle_existing_database()
            return result.database_was_reused

        load(adapter(True, force=True))
        assert check(True)
        if with_unrelated:
            load(adapter(True, force=True, table="invoices"), "invoices")

        load(adapter(False, force=True))
        assert check(False)
        with pytest.raises(RuntimeError, match="Refusing to reuse"):
            check(True)

        load(adapter(True, force=True, with_primary_key=True))
        assert check(True, with_primary_key=True)
        with pytest.raises(RuntimeError, match="Refusing to reuse"):
            check(True)
        if with_unrelated:
            assert check(True, "invoices")
            assert database.execute("SELECT * FROM invoices").fetchall() == [(1,)]

        connection.fail_on = "TRUNCATE TABLE" if not with_unrelated else "UPDATE benchbox_tuning_metadata"
        with pytest.raises(OSError, match="interrupted replacement"):
            load(adapter(False, force=True))
        connection.fail_on = None
        assert not check(True)
        assert not check(False)

        load(adapter(True, force=True), complete=False)
        with pytest.raises(RuntimeError, match="Refusing to reuse"):
            check(True)
        with pytest.raises(RuntimeError, match="Refusing to reuse"):
            check(False)
        if with_unrelated:
            assert check(True, "invoices")


@pytest.mark.parametrize("complete", [False, True])
def test_a_marked_load_keeps_added_rows_even_with_a_missing_table(tpch: TPCH, complete: bool) -> None:
    tables: dict[str, list[int]] = {key: [1] for key in tpch.get_schema()} if complete else {}
    tables.update({MARKER: [], "orders": [3] * 15_001})
    database = _Database(tables)
    adapter = QuestDBAdapter()
    adapter.benchmark_instance = tpch
    with pytest.raises(RuntimeError, match=r"orders \(15,001 rows, at most 15,000 expected"):
        adapter.create_schema(tpch, database)
    assert database.tables == tables
    assert not any(sql.startswith(("DROP", "CREATE")) for sql in database.statements)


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


@pytest.mark.parametrize("rows", [[], [7]], ids=["empty", "filled"])
def test_tuned_preparation_keeps_a_users_unmarked_table(tpch: TPCH, rows: list[int]) -> None:
    database = _Database({"orders": list(rows)})
    adapter = QuestDBAdapter()
    adapter.benchmark = adapter.benchmark_instance = tpch

    with pytest.raises(RuntimeError, match="refusing to replace table.*orders"):
        adapter._prepare_tuned_schema(tpch, database)

    assert database.tables == {"orders": rows}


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
