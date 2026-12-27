from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from types import SimpleNamespace
from typing import Any

import pytest

from benchbox.core.tuning.interface import UnifiedTuningConfiguration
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


@pytest.mark.parametrize("rejects", ["nothing", "DELETE", "DELETE and TRUNCATE"])
def test_the_tuning_life_cycle_does_not_depend_on_removing_rows(
    connection: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, rejects: str
) -> None:
    if rejects == "nothing":
        connection.set_authorizer(None)
    if rejects == "DELETE and TRUNCATE":
        monkeypatch.setattr("benchbox.core.tuning.metadata._TRUNCATE_ONLY_PLATFORMS", frozenset({"sqlite"}))

    assert_tuning_life_cycle(SQLiteAdapter(database_path=":memory:"), connection)
