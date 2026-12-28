from __future__ import annotations

from types import SimpleNamespace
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


def test_cloud_reset_preserves_a_user_table_named_sqlite_sequence() -> None:
    adapter = _make_adapter(database="benchdb", force_recreate=True)
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"orders": {}})
    admin = _StubAdminClient(["default", "benchdb"])
    with (
        patch.object(adapter, "_create_admin_client", return_value=admin),
        patch.object(adapter, "_cloud_client", return_value=admin),
        patch.object(adapter, "_get_existing_tables", return_value=["orders", "sqlite_sequence"]),
        patch.object(adapter, "unlisted_objects_in_database", return_value=[]),
        pytest.raises(RuntimeError, match="refusing to drop.*sqlite_sequence"),
    ):
        adapter.create_connection()

    assert not any(sql.startswith(("DROP", "CREATE")) for sql in admin.executed)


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


def test_cloud_reset_refuses_the_default_database_before_issuing_ddl() -> None:
    adapter = _make_adapter(database="default", force_recreate=True, drop_unrelated_tables=True)
    with patch.object(adapter, "_create_admin_client") as admin:
        for operation in (adapter.create_connection, adapter.drop_database):
            with pytest.raises(RuntimeError, match="dedicated database"):
                operation()
    admin.assert_not_called()


def test_pending_reset_cannot_follow_an_overridden_host_into_a_new_run() -> None:
    adapter = _make_adapter(database="benchdb", force_recreate=True, drop_unrelated_tables=True)
    admin = _StubAdminClient(["default", "other"])
    with (
        patch.object(adapter, "_create_admin_client", return_value=admin),
        patch.object(admin, "command", side_effect=[None, RuntimeError("failed")]) as command,
    ):
        with pytest.raises(RuntimeError, match="failed"):
            adapter.create_connection(host="other.example", database="other")
        adapter._reset_run_scoped_state()
        with pytest.raises(RuntimeError, match="change the ClickHouse Cloud target"):
            adapter.create_connection()
    assert command.call_count == 2
    assert adapter.database == "benchdb"


def test_cloud_reset_does_not_open_a_database_recreated_by_another_client() -> None:
    adapter = _make_adapter(database="benchdb", force_recreate=True, drop_unrelated_tables=True)
    admin = _StubAdminClient(["default", "benchdb"])
    with (
        patch.object(adapter, "_create_admin_client", return_value=admin),
        patch.object(
            admin, "command", side_effect=[None, RuntimeError("already exists"), RuntimeError("already exists"), None]
        ) as command,
        patch("benchbox.platforms.clickhouse.setup.ClickHouseCloudClient") as client,
    ):
        for _ in range(2):
            with pytest.raises(RuntimeError, match="already exists"):
                adapter.create_connection()
        client.assert_not_called()
        adapter._reset_run_scoped_state()
        with pytest.raises(RuntimeError, match="change the ClickHouse Cloud target"):
            adapter.create_connection(host="another.example")
        adapter.create_connection()
        client.assert_called_once()
    assert [item.args[0] for item in command.call_args_list] == [
        "DROP DATABASE IF EXISTS `benchdb`",
        *(["CREATE DATABASE `benchdb`"] * 3),
    ]


def test_second_connection_does_not_drop_again() -> None:
    adapter = _make_adapter(database="benchdb", force_recreate=True, drop_unrelated_tables=True)
    admin_client = _StubAdminClient(["default", "benchdb"])

    with patch.object(adapter, "_create_admin_client", return_value=admin_client):
        adapter._reset_run_scoped_state()
        adapter.handle_existing_database()
        admin_client.executed.clear()
        adapter.handle_existing_database()

    assert admin_client.executed == []
