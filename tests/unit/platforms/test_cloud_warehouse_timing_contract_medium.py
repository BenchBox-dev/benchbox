from __future__ import annotations

import time
from unittest.mock import MagicMock, Mock, patch

import pytest

from benchbox.core.results.fetch_mode import ConversionClock

pytestmark = [pytest.mark.unit, pytest.mark.medium]

SETUP_DELAY_SECONDS = 0.05


@pytest.fixture
def redshift_adapter(monkeypatch):
    monkeypatch.setattr("benchbox.platforms.redshift.redshift_connector", MagicMock(), raising=False)
    from benchbox.platforms.redshift import RedshiftAdapter

    adapter = RedshiftAdapter(host="localhost", username="test", password="test")
    adapter.deployment_type = "serverless"
    return adapter


class _RedshiftCursor:
    def __init__(self, history_rows=()):
        self.history_rows = list(history_rows)
        self.executed = []
        self._last = ""

    def execute(self, sql, params=None):
        self._last = sql
        self.executed.append((sql, params))

    def fetchone(self):
        return (42,) if "pg_last_query_id" in self._last else None

    def fetchall(self):
        return self.history_rows if "sys_query_history" in self._last else [(1,), (2,)]

    def close(self):
        pass


class TestRedshiftTimingContract:
    def test_pg_last_query_id_runs_after_timer_stops(self, redshift_adapter):
        cursor = _RedshiftCursor()

        original = cursor.execute

        def slow_execute(sql, params=None):
            if "pg_last_query_id" in sql:
                time.sleep(SETUP_DELAY_SECONDS)
            original(sql, params)

        cursor.execute = slow_execute
        connection = Mock()
        connection.cursor.return_value = cursor
        connection.autocommit = True

        clock = ConversionClock().start()
        try:
            with patch.object(redshift_adapter, "_get_query_statistics", return_value={}):
                result = redshift_adapter.execute_query(connection, "SELECT 1", "Q1")
        finally:
            excluded = clock.finish()

        assert result["execution_time_seconds"] < SETUP_DELAY_SECONDS
        assert excluded >= SETUP_DELAY_SECONDS
