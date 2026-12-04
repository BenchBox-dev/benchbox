from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from benchbox.core.tpcds import maintenance_test
from benchbox.core.tpcds.maintenance_functions import MAINTENANCE_FUNCTIONS_BY_NAME
from benchbox.core.tpcds.maintenance_test import TPCDSMaintenanceTest
from benchbox.core.tpch import refresh

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcds]


class _Connection:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.platform_adapter = SimpleNamespace(record_refresh_applied=lambda _connection: events.append("marker"))
        self._counts = iter([10, 15])
        self._last = ""

    def execute(self, statement: str) -> Any:
        self.events.append("count" if statement.startswith("SELECT COUNT(*)") else "change")
        self._last = statement
        return self

    def fetchone(self) -> tuple[int] | None:
        return (next(self._counts),) if self._last.startswith("SELECT COUNT(*)") else None

    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        pass

    def close(self) -> None:
        pass


def test_maintenance_records_the_refresh_marker_before_it_changes_any_data(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(maintenance_test, "record_refresh_applied", refresh.record_refresh_applied)
    monkeypatch.setattr(maintenance_test, "create_staging_tables", lambda connection, tables: None)
    monkeypatch.setattr(maintenance_test, "drop_staging_tables", lambda connection, tables: None)
    monkeypatch.setattr(maintenance_test, "load_refresh_file", lambda connection, table, path, rows: rows)
    events: list[str] = []
    connection = _Connection(events)
    harness = TPCDSMaintenanceTest(benchmark=None, connection_factory=lambda: connection, dialect="duckdb")
    refresh_set = SimpleNamespace(set_id=1, row_counts={"s_inventory": 5}, path_for=lambda name: name)

    harness._execute_function(MAINTENANCE_FUNCTIONS_BY_NAME["LF_I"], refresh_set)

    assert "change" in events
    assert events.index("marker") < events.index("change")


def test_maintenance_refuses_to_change_data_when_the_marker_cannot_be_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(maintenance_test, "record_refresh_applied", refresh.record_refresh_applied)
    events: list[str] = []
    connection = _Connection(events)
    del connection.platform_adapter
    harness = TPCDSMaintenanceTest(benchmark=None, connection_factory=lambda: connection, dialect="duckdb")
    refresh_set = SimpleNamespace(set_id=1, row_counts={"s_inventory": 5}, path_for=lambda name: name)

    operation = harness._execute_function(MAINTENANCE_FUNCTIONS_BY_NAME["LF_I"], refresh_set)

    assert operation.success is False
    assert "change" not in events
