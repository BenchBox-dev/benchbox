from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchbox.core.tuning.interface import UnifiedTuningConfiguration
from benchbox.core.tuning.metadata import TuningMetadataManager
from benchbox.platforms.sqlite import SQLiteAdapter
from tests.unit.core.tuning.test_refresh_marker import _manager

pytestmark = [pytest.mark.unit, pytest.mark.medium]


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
