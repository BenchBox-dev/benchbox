# Copyright 2026 Joe Harris / BenchBox Project
# Licensed under the MIT License. See LICENSE file in the project root for details.


import pytest

from benchbox.platforms.clickhouse import ClickHouseAdapter

from .conftest import skip_unless_docker_service

pytestmark = [
    pytest.mark.integration,
    pytest.mark.docker_integration,
    pytest.mark.live_integration,
    pytest.mark.live_clickhouse,
]


@pytest.fixture
def clickhouse_adapter():
    skip_unless_docker_service("localhost", 9000, platform="ClickHouse")
    adapter = ClickHouseAdapter(
        host="localhost",
        port=9000,
        _deployment_selector="server",
        database="benchbox_test",
        password="benchbox",
    )
    adapter.skip_database_management = True
    yield adapter


class TestLiveClickHouseConnection:
    def test_connection(self, clickhouse_adapter):

        connection = clickhouse_adapter.create_connection()
        try:
            assert connection is not None
        finally:
            clickhouse_adapter.close_connection(connection)

    def test_platform_info(self, clickhouse_adapter):

        info = clickhouse_adapter.get_platform_info()
        assert info is not None
        assert info["platform_type"] == "clickhouse"


class TestLiveClickHouseQueryExecution:
    @pytest.mark.parametrize("obt", [False, True])
    def test_decimal_sales_totals(self, clickhouse_adapter, obt):
        from .sales_totals import assert_sales_totals

        connection = clickhouse_adapter.create_connection()
        try:
            assert_sales_totals(clickhouse_adapter, connection, "(SELECT number AS n FROM numbers(1, 30002)) AS t", obt)
        finally:
            clickhouse_adapter.close_connection(connection)

    def test_create_schema(self, clickhouse_adapter):

        connection = clickhouse_adapter.create_connection()
        try:
            clickhouse_adapter.execute_query(
                connection,
                "CREATE DATABASE IF NOT EXISTS benchbox_test",
                query_id="Q0",
                benchmark_type="tpch",
            )
            result = clickhouse_adapter.execute_query(
                connection,
                "SHOW DATABASES LIKE 'benchbox_test'",
                query_id="Q0",
                benchmark_type="tpch",
            )
            assert result is not None
        finally:
            clickhouse_adapter.close_connection(connection)

    def test_execute_query(self, clickhouse_adapter):
        connection = clickhouse_adapter.create_connection()
        try:
            result = clickhouse_adapter.execute_query(
                connection,
                "SELECT 1",
                query_id="Q0",
                benchmark_type="tpch",
            )
            assert result is not None
        finally:
            clickhouse_adapter.close_connection(connection)


class TestLiveClickHouseEffectiveSettings:
    def test_changed_settings_are_captured_for_the_session(self, clickhouse_adapter):
        connection = clickhouse_adapter.create_connection()
        try:
            clickhouse_adapter.capture_effective_session_config(connection, "after_configuration")
            connection.execute("SET join_use_nulls = 1")
            clickhouse_adapter.capture_effective_session_config(connection, "run_start")
            payload = clickhouse_adapter.effective_session_config_payload()
        finally:
            clickhouse_adapter.close_connection(connection)

        assert payload["snapshots"]["after_configuration"]["status"] == "captured"
        assert payload["snapshots"]["run_start"]["values"]["join_use_nulls"] == "1"

    def test_platform_info_reads_version_from_the_server_connection(self, clickhouse_adapter):
        connection = clickhouse_adapter.create_connection()
        try:
            info = clickhouse_adapter.get_platform_info(connection)
        finally:
            clickhouse_adapter.close_connection(connection)

        assert info["platform_version"]
        assert info["compute_configuration"]["system_settings"]["max_memory_usage"]
