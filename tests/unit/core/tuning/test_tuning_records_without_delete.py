from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from benchbox.core.tuning.interface import TableTuning, TuningColumn, UnifiedTuningConfiguration
from benchbox.core.tuning.metadata import TuningMetadataManager
from benchbox.platforms.sqlite import SQLiteAdapter
from tests.utilities.tuning_life_cycle import assert_tuning_life_cycle

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.fixture
def connection() -> Iterator[sqlite3.Connection]:
    def refuse_delete(action: int, *_details: Any) -> int:
        return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_DELETE else sqlite3.SQLITE_OK

    with closing(sqlite3.connect(":memory:")) as opened:
        opened.set_authorizer(refuse_delete)
        yield opened


@pytest.fixture
def manager(connection: sqlite3.Connection) -> TuningMetadataManager:
    adapter = SQLiteAdapter(database_path=":memory:")
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"orders": {}})
    return TuningMetadataManager(adapter, connection=connection)


def _age_records(connection: sqlite3.Connection) -> None:
    connection.execute("UPDATE benchbox_tuning_metadata SET created_at = '2026-01-01 00:00:00'")


def test_a_saved_tuned_run_is_recognised_although_its_first_record_remains(
    manager: TuningMetadataManager, connection: sqlite3.Connection
) -> None:
    settings = UnifiedTuningConfiguration()
    with pytest.raises(sqlite3.DatabaseError):
        manager.create_metadata_table()
        connection.execute("DELETE FROM benchbox_tuning_metadata")

    assert manager.write_tuned_run_marker() is True
    assert manager.validate_unified_tunings(settings).is_valid is False
    assert manager.save_unified_tunings(settings) is True

    assert manager.validate_unified_tunings(settings).errors == []


def test_a_later_interrupted_tuned_run_is_not_mistaken_for_the_saved_one(
    manager: TuningMetadataManager, connection: sqlite3.Connection
) -> None:
    settings = UnifiedTuningConfiguration()
    manager.write_tuned_run_marker()
    manager.save_unified_tunings(settings)
    _age_records(connection)

    assert manager.write_tuned_run_marker() is True

    assert manager.validate_unified_tunings(settings).is_valid is False


def test_the_latest_saved_settings_count(manager: TuningMetadataManager, connection: sqlite3.Connection) -> None:
    first, second = UnifiedTuningConfiguration(), UnifiedTuningConfiguration()
    second.primary_keys.enabled = not first.primary_keys.enabled
    manager.save_unified_tunings(first)
    _age_records(connection)
    manager.save_unified_tunings(second)

    assert manager._tuned_tables() == {"orders": manager._settings_fingerprint(second)}


def _sorted_settings(table: str, column: str, *, keys: bool = False) -> UnifiedTuningConfiguration:
    settings = UnifiedTuningConfiguration()
    settings.primary_keys.enabled = keys
    settings.table_tunings[table] = TableTuning(table_name=table, sorting=[TuningColumn(column, "INTEGER", 1)])
    return settings


@pytest.mark.parametrize("backdated", [False, True])
@pytest.mark.parametrize("store", ["normal", "append_only", "truncate_only"])
def test_completed_tuning_snapshots_survive_clock_ties_and_interruptions(
    manager: TuningMetadataManager,
    connection: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    backdated: bool,
    store: str,
) -> None:
    if store == "normal":
        connection.set_authorizer(None)
    elif store == "truncate_only":
        monkeypatch.setattr("benchbox.core.tuning.metadata._TRUNCATE_ONLY_PLATFORMS", frozenset({"sqlite"}))

    class Clock(datetime):
        current = datetime(2026, 12, 20)

        @classmethod
        def now(cls):
            return cls.current

    monkeypatch.setattr("benchbox.core.tuning.metadata.datetime", Clock)
    adapter = manager.platform_adapter
    first = _sorted_settings("orders", "order_id")
    changed = _sorted_settings("orders", "customer_id", keys=True)
    unrelated = _sorted_settings("sales", "sale_id")

    def select(table: str) -> TuningMetadataManager:
        adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {table: {}})
        return TuningMetadataManager(adapter, connection=connection)

    sales = select("sales")
    assert sales.save_unified_tunings(unrelated)
    assert sales.write_refresh_marker()

    orders = select("orders")
    assert orders.write_tuned_run_marker()
    assert orders.save_unified_tunings(first)
    assert orders.save_unified_tunings(first)
    assert select("orders").validate_unified_tunings(first).errors == []

    if backdated:
        Clock.current = datetime(2026, 1, 1)
    assert orders.write_tuned_run_marker()

    def interrupt_columns(*_args) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(orders, "_save_column_tunings", interrupt_columns)
        with pytest.raises(KeyboardInterrupt):
            orders.save_unified_tunings(first)
    assert not select("orders").validate_unified_tunings(first).is_valid

    insert = orders._batch_insert_records

    def interrupt_completion(records) -> None:
        if any(record.tuning_type == "tuned_table" and record.configuration_hash != "tuned" for record in records):
            raise KeyboardInterrupt
        insert(records)

    with monkeypatch.context() as patch:
        patch.setattr(orders, "_batch_insert_records", interrupt_completion)
        with pytest.raises(KeyboardInterrupt):
            orders.save_unified_tunings(changed)

    fresh = select("orders")
    assert not fresh.validate_unified_tunings(first).is_valid
    assert not fresh.validate_unified_tunings(changed).is_valid
    assert fresh.save_unified_tunings(changed)
    assert fresh.save_unified_tunings(changed)
    assert fresh.validate_unified_tunings(changed).errors == []
    assert not fresh.validate_unified_tunings(first).is_valid
    section_drift = fresh.validate_unified_tunings(_sorted_settings("orders", "customer_id"))
    assert section_drift.drifted_sections == {"constraints"}
    loaded = fresh.load_unified_tunings()
    assert loaded is not None
    sorting = loaded.table_tunings["orders"].sorting
    assert sorting is not None
    assert [column.name for column in sorting] == ["customer_id"]

    sales = select("sales")
    assert sales.validate_unified_tunings(unrelated).errors == []
    assert sales.has_refresh_marker()
    assert not select("orders").has_refresh_marker()


def test_legacy_pending_and_completed_markers_are_ambiguous(
    manager: TuningMetadataManager, connection: sqlite3.Connection
) -> None:
    settings = UnifiedTuningConfiguration()
    assert manager.create_metadata_table()
    connection.executemany(
        "INSERT INTO benchbox_tuning_metadata VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            ("__benchbox_tuning_sections__", "tuned_table", "orders", 0, fingerprint, date, "sqlite")
            for fingerprint, date in [
                (manager._settings_fingerprint(settings), "2026-12-20 00:00:00"),
                ("tuned", "2026-01-01 00:00:00"),
            ]
        ],
    )
    connection.commit()
    assert not manager.validate_unified_tunings(settings).is_valid
    assert manager.save_unified_tunings(settings)
    assert manager.validate_unified_tunings(settings).errors == []


@pytest.mark.parametrize("rejects", ["nothing", "DELETE", "DELETE and TRUNCATE"])
def test_the_tuning_life_cycle_does_not_depend_on_removing_rows(
    connection: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, rejects: str
) -> None:
    if rejects == "nothing":
        connection.set_authorizer(None)
    if rejects == "DELETE and TRUNCATE":
        monkeypatch.setattr("benchbox.core.tuning.metadata._TRUNCATE_ONLY_PLATFORMS", frozenset({"sqlite"}))

    assert_tuning_life_cycle(SQLiteAdapter(database_path=":memory:"), connection)
