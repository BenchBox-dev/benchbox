from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchbox.core.tuning.interface import UnifiedTuningConfiguration
from benchbox.core.tuning.metadata import TuningMetadataManager
from benchbox.platforms.sqlite import SQLiteAdapter

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _manager(path: Path) -> tuple[TuningMetadataManager, sqlite3.Connection]:
    connection = sqlite3.connect(str(path))
    return TuningMetadataManager(SQLiteAdapter(database_path=str(path)), connection=connection), connection


def test_a_database_with_no_metadata_table_is_not_marked(tmp_path: Path) -> None:
    manager, connection = _manager(tmp_path / "a.sqlite")
    try:
        assert manager.has_refresh_marker() is False
    finally:
        connection.close()


def test_the_marker_is_written_once_and_read_back(tmp_path: Path) -> None:
    manager, connection = _manager(tmp_path / "a.sqlite")
    try:
        assert manager.write_refresh_marker() is True
        assert manager.write_refresh_marker() is True
        assert manager.has_refresh_marker() is True
        rows = connection.execute("SELECT COUNT(*) FROM benchbox_tuning_metadata").fetchone()[0]
        assert rows == 1
    finally:
        connection.close()


def test_the_marker_is_not_mistaken_for_tuning_metadata(tmp_path: Path) -> None:
    manager, connection = _manager(tmp_path / "a.sqlite")
    try:
        manager.write_refresh_marker()
        assert manager.load_tunings() is None
        assert manager.load_unified_tunings() is None
        assert manager.has_tuned_run_marker() is False
    finally:
        connection.close()


def test_clearing_the_marker_leaves_the_database_unmarked(tmp_path: Path) -> None:
    manager, connection = _manager(tmp_path / "a.sqlite")
    try:
        manager.write_refresh_marker()
        assert manager.clear_refresh_marker() is True
        assert manager.has_refresh_marker() is False
    finally:
        connection.close()


def test_clearing_a_database_without_a_metadata_table_is_a_no_op(tmp_path: Path) -> None:
    manager, connection = _manager(tmp_path / "a.sqlite")
    try:
        assert manager.clear_refresh_marker() is True
    finally:
        connection.close()


def test_an_unrelated_row_with_the_marker_table_name_does_not_count(tmp_path: Path) -> None:
    manager, connection = _manager(tmp_path / "a.sqlite")
    try:
        manager.create_metadata_table()
        connection.execute(
            "INSERT INTO benchbox_tuning_metadata VALUES "
            "('__benchbox_refresh_state__', 'refresh_state', 'refresh_state', 0, 'something-else', "
            "'2026-11-17 00:00:00', 'sqlite')"
        )
        connection.commit()
        assert manager.has_refresh_marker() is False
    finally:
        connection.close()


def test_the_adapter_drops_a_stale_marker_when_a_managed_database_has_no_benchmark_tables(tmp_path: Path) -> None:
    path = tmp_path / "managed.sqlite"
    manager, connection = _manager(path)
    manager.write_refresh_marker()
    connection.close()
    adapter = SQLiteAdapter(database_path=str(path))
    adapter.skip_database_management = True
    adapter.check_benchmark_tables_exist = lambda **_: False

    adapter.handle_existing_database()

    assert adapter.database_was_reused is False
    after, after_connection = _manager(path)
    try:
        assert after.has_refresh_marker() is False
    finally:
        after_connection.close()


def test_the_adapter_refuses_to_reuse_a_managed_database_a_refresh_run_modified(tmp_path: Path) -> None:
    path = tmp_path / "managed.sqlite"
    manager, connection = _manager(path)
    manager.write_refresh_marker()
    connection.close()
    adapter = SQLiteAdapter(database_path=str(path))
    adapter.skip_database_management = True
    adapter.check_benchmark_tables_exist = lambda **_: True

    with pytest.raises(RuntimeError, match="refresh functions"):
        adapter.handle_existing_database()


def test_writing_the_marker_never_probes_a_missing_metadata_table(tmp_path: Path) -> None:
    class RecordingConnection:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self.inner = inner
            self.statements: list[str] = []

        def cursor(self):
            outer = self
            cursor = self.inner.cursor()

            class Recording:
                def execute(self, sql, params=None):
                    outer.statements.append(sql.strip().split("\n")[0])
                    return cursor.execute(sql, params) if params else cursor.execute(sql)

                def __getattr__(self, name):
                    return getattr(cursor, name)

            return Recording()

        def commit(self) -> None:
            self.inner.commit()

    inner = sqlite3.connect(str(tmp_path / "a.sqlite"))
    connection = RecordingConnection(inner)
    manager = TuningMetadataManager(SQLiteAdapter(database_path=str(tmp_path / "a.sqlite")), connection=connection)
    try:
        assert manager.write_refresh_marker() is True
    finally:
        inner.close()

    first_select = next(i for i, sql in enumerate(connection.statements) if sql.upper().startswith("SELECT"))
    first_create = next(i for i, sql in enumerate(connection.statements) if sql.upper().startswith("CREATE TABLE"))
    assert first_create < first_select


def _manager_for(connection: sqlite3.Connection, *tables: str) -> TuningMetadataManager:
    adapter = SQLiteAdapter(database_path=":memory:")
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: dict.fromkeys(tables))
    return TuningMetadataManager(adapter, connection=connection)


def _forget(manager: TuningMetadataManager, connection: sqlite3.Connection, *, reset: set[str], kept: set[str]) -> None:
    for statement in manager.forget_tunings_statements("benchbox_tuning_metadata", reset, kept):
        connection.execute(statement)


def test_a_refresh_counts_only_for_benchmarks_that_use_the_refreshed_tables() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        assert _manager_for(connection, "ORDERS", "LINEITEM").write_refresh_marker() is True

        assert _manager_for(connection, "orders", "extra").has_refresh_marker() is True
        assert _manager_for(connection, "store_sales").has_refresh_marker() is False


@pytest.mark.parametrize("cleared_by", ["reset", "fresh load"])
def test_rebuilding_one_benchmark_forgets_only_its_own_refresh(cleared_by: str) -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        rebuilt = _manager_for(connection, "orders", "lineitem")
        other = _manager_for(connection, "store_sales")
        rebuilt.write_refresh_marker()
        other.write_refresh_marker()

        if cleared_by == "reset":
            _forget(rebuilt, connection, reset={"orders", "lineitem"}, kept={"store_sales"})
        else:
            rebuilt.clear_refresh_marker()

        assert rebuilt.has_refresh_marker() is False
        assert other.has_refresh_marker() is True


def test_saving_one_benchmarks_settings_keeps_another_benchmarks_refresh() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        refreshed = _manager_for(connection, "orders")
        refreshed.write_refresh_marker()

        assert _manager_for(connection, "store_sales").save_unified_tunings(UnifiedTuningConfiguration()) is True

        assert refreshed.has_refresh_marker() is True


def test_a_refresh_recorded_without_table_names_counts_until_each_benchmark_is_rebuilt(tmp_path: Path) -> None:
    manager, connection = _manager(tmp_path / "a.sqlite")
    with closing(connection):
        manager.write_refresh_marker()
        rebuilt = _manager_for(connection, "orders")
        other = _manager_for(connection, "store_sales")
        assert rebuilt.has_refresh_marker() is True
        assert other.has_refresh_marker() is True

        _forget(rebuilt, connection, reset={"orders"}, kept={"store_sales"})
        assert rebuilt.has_refresh_marker() is False
        assert other.has_refresh_marker() is True

        _forget(other, connection, reset={"store_sales"}, kept={"orders"})
        assert rebuilt.has_refresh_marker() is False
        assert other.has_refresh_marker() is False
