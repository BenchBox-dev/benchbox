from __future__ import annotations

import time
from unittest.mock import Mock, patch

import pytest

from benchbox.core.results.fetch_mode import ConversionClock
from tests.unit.platforms.test_cloud_warehouse_timing_contract import (
    SETUP_DELAY_SECONDS,
    _RedshiftCursor,
    redshift_adapter,
)

pytestmark = [pytest.mark.unit, pytest.mark.medium]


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
