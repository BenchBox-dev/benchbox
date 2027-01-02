from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tests.unit.platforms.test_clickhouse_cloud_existence_probe import _make_adapter, _StubAdminClient

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_new_process_explains_a_missing_cloud_target_without_creating_it() -> None:
    adapter = _make_adapter(database="missing_orders")
    admin = _StubAdminClient(["default"])
    error = RuntimeError("Code: 81. Database missing_orders does not exist. (UNKNOWN_DATABASE)")
    with (
        patch.object(adapter, "_create_admin_client", return_value=admin),
        patch.object(adapter, "_cloud_client", side_effect=error),
        pytest.raises(RuntimeError, match="missing_orders.*administrator recreate") as refusal,
    ):
        adapter.create_connection()
    assert refusal.value.__cause__ is error
    assert not any(sql.startswith(("CREATE", "DROP")) for sql in admin.executed)


def test_cloud_denial_is_not_reported_as_a_missing_database() -> None:
    adapter = _make_adapter(database="private")
    admin = _StubAdminClient(["default"])
    denied = PermissionError("access denied")
    with (
        patch.object(adapter, "_create_admin_client", return_value=admin),
        patch.object(adapter, "_cloud_client", side_effect=denied),
        pytest.raises(PermissionError, match="access denied"),
    ):
        adapter.create_connection()
    assert not any(sql.startswith(("CREATE", "DROP")) for sql in admin.executed)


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


def test_an_unforced_cloud_run_never_drops_a_database_it_cannot_reuse() -> None:
    adapter = _make_adapter(database="benchdb")
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"orders": {}})
    admin = _StubAdminClient(["default", "benchdb"], tables=["orders", "benchbox_database_marker"])
    with (
        patch.object(adapter, "_cloud_client", return_value=admin),
        patch.object(adapter, "_validate_database_compatibility") as validate,
    ):
        validate.return_value = SimpleNamespace(
            is_valid=False, can_reuse=False, issues=["wrong row count"], warnings=[], foreign_tables=()
        )
        with pytest.raises(RuntimeError, match="Refusing to recreate ClickHouse database 'benchdb'"):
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
