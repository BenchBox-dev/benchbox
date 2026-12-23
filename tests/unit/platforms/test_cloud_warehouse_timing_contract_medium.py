from __future__ import annotations

import time

import pytest

from benchbox.core.results.fetch_mode import ConversionClock
from tests.unit.platforms.test_cloud_warehouse_timing_contract import (
    SETUP_DELAY_SECONDS,
    _RedshiftSession,
    redshift_adapter,
)

pytestmark = [pytest.mark.unit, pytest.mark.medium]


class TestRedshiftTimingContract:
    def test_history_lookup_runs_after_timer_stops(self, redshift_adapter):
        session = _RedshiftSession()
        original = session.execute

        def slow_execute(sql, params=None):
            if "sys_query_history" in sql:
                time.sleep(SETUP_DELAY_SECONDS)
            original(sql, params)

        session.execute = slow_execute

        clock = ConversionClock().start()
        try:
            result = redshift_adapter.execute_query(session, "SELECT 1", "Q1")
        finally:
            excluded = clock.finish()

        assert result["execution_time_seconds"] < SETUP_DELAY_SECONDS
        assert excluded >= SETUP_DELAY_SECONDS
