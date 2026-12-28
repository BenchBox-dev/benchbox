from __future__ import annotations

from unittest.mock import Mock, patch

import pytest

from benchbox.core.run_service import RunRefusedError
from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tpcdi.hooks import TPCDIRuntime
from benchbox.core.tpcdi.phases import run_initialization
from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.platforms.clickhouse.client import ClickHouseServerConnection
from benchbox.platforms.clickhouse_server import ClickHouseServerAdapter
from benchbox.platforms.clickhouse_server_tpcdi import ClickHouseServerTPCDIHooks

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]


def _server(version: str) -> tuple[ClickHouseServerTPCDIHooks, ClickHouseServerConnection, Mock]:
    driver = Mock()
    driver.execute.side_effect = lambda sql, *args, **kwargs: [(version,)] if sql == "SELECT version()" else []
    adapter = Mock()
    adapter.user_tuning_configuration.return_value = None
    return ClickHouseServerTPCDIHooks(adapter), ClickHouseServerConnection(driver), driver


@pytest.mark.parametrize("found", ["26.8.1.1374", "26.10.39.10"])
def test_an_older_server_is_refused_before_any_table_is_touched(found):
    hooks, connection, driver = _server(found)
    runtime = TPCDIRuntime(profile_for("clickhouse-server"), hooks)

    with pytest.raises(RunRefusedError) as refused:
        run_initialization(connection, runtime=runtime)

    message = str(refused.value)
    assert f"found {found}" in message
    assert "tested: 26.11" in message
    assert "clickhouse/clickhouse-server:26.11" in message
    assert [call.args[0] for call in driver.execute.call_args_list] == ["SELECT version()"]


@pytest.mark.parametrize("found", ["26.11.29.11", "26.12.5.12"])
def test_a_tested_or_newer_server_gets_the_session_settings(found):
    hooks, connection, driver = _server(found)

    hooks.prepare_session(connection)

    statements = [call.args[0] for call in driver.execute.call_args_list]
    assert "SET session_timezone = 'UTC'" in statements
    assert "SET join_use_nulls = 1" in statements


def test_row_counts_find_the_lowercased_tables_the_load_created():
    answers = {"EXISTS TABLE DimAccount": [(0,)], "SELECT COUNT(*) FROM dimaccount": [(4941,)]}
    driver = Mock()
    driver.execute.side_effect = lambda sql, *args, **kwargs: answers[sql]
    adapter = ClickHouseServerAdapter(password="benchbox")

    assert adapter.get_table_row_count(ClickHouseServerConnection(driver), "DimAccount") == 4941


def test_a_tuned_table_layout_is_refused_for_tpcdi() -> None:
    adapter = ClickHouseServerAdapter.__new__(ClickHouseServerAdapter)
    tuning = Mock(**{"has_any_tuning.return_value": True})
    adapter.user_tuning_configuration = Mock(return_value=Mock(table_tunings={"facttrade": tuning}))

    with pytest.raises(RunRefusedError, match="ClickHouse Server table layout; remove table tuning for facttrade"):
        adapter.tpcdi_hooks()


def test_tpcdi_creates_its_schema_only_after_the_server_checks() -> None:
    adapter = ClickHouseServerAdapter.__new__(ClickHouseServerAdapter)
    benchmark = Mock(spec=TPCDIBenchmark)
    benchmark.run_skipped_data_load.return_value = {}
    connection = Mock()

    with patch("benchbox.platforms.clickhouse_local.is_data_loading_skipped", return_value=True):
        loader = adapter._benchmark_schema_loader(benchmark)

    assert loader is not None
    loader(connection)
    benchmark.run_skipped_data_load.assert_called_once_with(adapter, connection)
