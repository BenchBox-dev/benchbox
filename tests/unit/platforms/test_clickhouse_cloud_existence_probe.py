from __future__ import annotations

from unittest.mock import patch

import pytest

from benchbox.platforms.clickhouse_cloud import ClickHouseCloudAdapter

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


def _make_adapter(**overrides):
    config = {"host": "abc123.us-east-2.aws.clickhouse.cloud", "password": "secret"}
    config.update(overrides)
    return ClickHouseCloudAdapter(**config)


def test_cloud_adapter_sets_send_receive_timeout_by_default() -> None:
    adapter = _make_adapter()

    assert adapter.send_receive_timeout == 300


def test_cloud_adapter_respects_explicit_send_receive_timeout() -> None:
    adapter = _make_adapter(send_receive_timeout=900)

    assert adapter.send_receive_timeout == 900


class _StubAdminClient:
    def __init__(self, databases: list[str]) -> None:
        self._databases = databases
        self.executed: list[str] = []

    def command(self, statement: str) -> None:
        self.executed.append(statement)

    def disconnect(self) -> None:
        self.connected = False

    def execute(self, statement: str):
        self.executed.append(statement)
        if statement == "SHOW DATABASES":
            return [(name,) for name in self._databases]
        return []


def test_cloud_probe_reports_real_existence() -> None:
    adapter = _make_adapter(database="benchdb")

    with patch.object(adapter, "_create_admin_client", return_value=_StubAdminClient(["default", "benchdb"])):
        assert adapter.check_server_database_exists() is True

    with patch.object(adapter, "_create_admin_client", return_value=_StubAdminClient(["default"])):
        assert adapter.check_server_database_exists() is False


def test_cloud_probe_does_not_swallow_attribute_error() -> None:
    adapter = _make_adapter()

    with patch.object(adapter, "_create_admin_client", side_effect=AttributeError("missing attr")):
        with pytest.raises(AttributeError):
            adapter.check_server_database_exists()


def test_cloud_probe_still_returns_false_on_connection_errors() -> None:
    adapter = _make_adapter()

    with patch.object(adapter, "_create_admin_client", side_effect=RuntimeError("connection refused")):
        assert adapter.check_server_database_exists() is False


def test_force_recreate_drops_existing_cloud_database_at_first_connection() -> None:
    adapter = _make_adapter(database="benchdb", force_recreate=True, drop_unrelated_tables=True)
    admin_client = _StubAdminClient(["default", "benchdb"])

    with patch.object(adapter, "_create_admin_client", return_value=admin_client):
        adapter._reset_run_scoped_state()
        adapter.handle_existing_database()

    drops = [statement for statement in admin_client.executed if "DROP DATABASE" in statement]
    assert drops == ["DROP DATABASE IF EXISTS `benchdb`"]
    assert admin_client.executed[-1] == "CREATE DATABASE `benchdb`"
    assert adapter._existing_db_decided is True


def test_cloud_reset_creates_the_overridden_database_before_opening_it() -> None:
    adapter = _make_adapter(database="own", oauth_token="token", force_recreate=True, drop_unrelated_tables=True)
    admin = _StubAdminClient(["default", "requested"])
    opened = []

    def connect(**params):
        assert params["access_token"] == "token"
        if params["database"] != "default":
            assert admin.executed[-1] == "CREATE DATABASE `requested`"
            opened.append(params["database"])
            return _StubAdminClient([])
        return admin

    with patch("benchbox.platforms.clickhouse.setup.ClickHouseCloudClient", side_effect=connect):
        adapter.create_connection(database="requested")
        adapter.create_connection(database="requested")

    assert opened == ["requested", "requested"]
    assert admin.executed.count("CREATE DATABASE `requested`") == 1


def test_cloud_reset_does_not_open_a_database_recreated_by_another_client() -> None:
    adapter = _make_adapter(database="benchdb", force_recreate=True, drop_unrelated_tables=True)
    admin = _StubAdminClient(["default", "benchdb"])
    with (
        patch.object(adapter, "_create_admin_client", return_value=admin),
        patch.object(admin, "command", side_effect=[None, RuntimeError("already exists")]),
        patch("benchbox.platforms.clickhouse.setup.ClickHouseCloudClient") as client,
        pytest.raises(RuntimeError, match="already exists"),
    ):
        adapter.create_connection()
    client.assert_not_called()


def test_second_connection_does_not_drop_again() -> None:
    adapter = _make_adapter(database="benchdb", force_recreate=True, drop_unrelated_tables=True)
    admin_client = _StubAdminClient(["default", "benchdb"])

    with patch.object(adapter, "_create_admin_client", return_value=admin_client):
        adapter._reset_run_scoped_state()
        adapter.handle_existing_database()
        admin_client.executed.clear()
        adapter.handle_existing_database()

    assert admin_client.executed == []
