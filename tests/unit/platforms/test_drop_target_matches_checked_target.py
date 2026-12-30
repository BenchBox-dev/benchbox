from __future__ import annotations

import importlib
from typing import Any
from unittest.mock import MagicMock

import pytest

from benchbox.platforms.base.validation import DatabaseValidator

pytestmark = [pytest.mark.medium, pytest.mark.unit]

SERVER = {"host": "127.0.0.1", "port": 1, "username": "u", "password": "p"}


def _adapter(monkeypatch: pytest.MonkeyPatch, module_name: str, class_name: str, config: dict[str, Any]) -> Any:
    module = importlib.import_module(f"benchbox.platforms.{module_name}")
    if hasattr(module, "check_platform_dependencies"):
        monkeypatch.setattr(module, "check_platform_dependencies", lambda *_args, **_kwargs: (True, []))
    return getattr(module, class_name)(**config)


@pytest.mark.parametrize(
    ("module_name", "class_name", "config", "override"),
    [
        ("postgresql", "PostgreSQLAdapter", {**SERVER, "database": "own"}, {"database": "theirs"}),
        ("cedardb", "CedarDBAdapter", {**SERVER, "database": "own"}, {"database": "theirs"}),
        ("doris", "DorisAdapter", {**SERVER, "database": "own"}, {"database": "theirs"}),
        ("singlestore", "SingleStoreAdapter", {**SERVER, "database": "own"}, {"database": "theirs"}),
        ("databend.adapter", "DatabendAdapter", {**SERVER, "database": "own"}, {"database": "theirs"}),
        (
            "bigquery",
            "BigQueryAdapter",
            {"project_id": "own-project", "dataset_id": "own"},
            {"dataset": "theirs", "project_id": "their-project"},
        ),
        (
            "databricks.adapter",
            "DatabricksAdapter",
            {"server_hostname": "h", "http_path": "/x", "access_token": "t", "catalog": "own", "schema": "own"},
            {"catalog": "theirs", "schema": "theirs"},
        ),
    ],
)
def test_an_override_the_connection_ignores_never_redirects_the_drop(
    monkeypatch: pytest.MonkeyPatch, module_name: str, class_name: str, config: dict[str, Any], override: dict[str, Any]
) -> None:
    adapter = _adapter(monkeypatch, module_name, class_name, {**config, "force_recreate": True})
    targets: list[dict[str, Any]] = []

    def exists(**connection_config: Any) -> bool:
        targets.append(connection_config)
        return True

    def destroy(**connection_config: Any) -> bool:
        targets.append(connection_config)
        raise RuntimeError("stopped before destroying")

    def list_unrelated(validator: DatabaseValidator) -> tuple[str, ...]:
        targets.append(validator.connection_config)
        return ()

    monkeypatch.setattr(DatabaseValidator, "find_unrelated_tables", list_unrelated)
    monkeypatch.setattr(adapter, "check_server_database_exists", exists)
    monkeypatch.setattr(adapter, "reset_database_in_place", destroy)
    monkeypatch.setattr(adapter, "drop_database", destroy)

    with pytest.raises(RuntimeError, match="Could not remove existing database"):
        adapter.create_connection(**override)

    assert len(targets) >= (2 if adapter.resets_tables_in_place else 3)
    assert all(not override.keys() & target.keys() for target in targets)


def _hosts_used(monkeypatch: pytest.MonkeyPatch, adapter: Any, method: str) -> list[str]:
    hosts: list[str] = []

    def connect(params: dict[str, Any] | None = None, **connection_config: Any) -> MagicMock:
        hosts.append((params or connection_config).get("host", adapter.host))
        return MagicMock()

    monkeypatch.setattr(adapter, method, connect)
    return hosts


@pytest.mark.parametrize(
    ("module_name", "class_name", "driver"),
    [("trino", "TrinoAdapter", "trino"), ("presto", "PrestoAdapter", "prestodb")],
)
def test_the_trino_family_checks_and_drops_on_the_host_it_connects_to(
    monkeypatch: pytest.MonkeyPatch, module_name: str, class_name: str, driver: str
) -> None:
    module = importlib.import_module(f"benchbox.platforms.{module_name}")
    client = MagicMock()
    monkeypatch.setattr(module, driver, client)
    adapter = _adapter(monkeypatch, module_name, class_name, {**SERVER, "catalog": "own", "schema": "own"})
    monkeypatch.setattr(adapter, "_validate_catalog_exists", lambda catalog: catalog)
    checked = _hosts_used(monkeypatch, adapter, "_connect_with_params")

    adapter.drop_database(host="their-host", port=4321)

    dropped = client.dbapi.connect.call_args.kwargs
    assert checked == ["their-host"]
    assert (dropped["host"], dropped["port"]) == ("their-host", 4321)


def test_redshift_checks_drops_and_retries_on_the_host_it_connects_to(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _adapter(monkeypatch, "redshift", "RedshiftAdapter", {**SERVER, "database": "own"})
    hosts: list[str] = []
    drops: list[str] = []

    def execute(statement: str, *_args: Any) -> None:
        if statement.startswith("DROP DATABASE"):
            drops.append(statement)
            if len(drops) == 1:
                raise RuntimeError("database is being accessed by other users")

    def connect(**connection_config: Any) -> MagicMock:
        hosts.append(connection_config.get("host", adapter.host))
        connection = MagicMock()
        connection.cursor.return_value.execute.side_effect = execute
        return connection

    monkeypatch.setattr(adapter, "_connect_with_driver", connect)

    adapter.drop_database(host="their-host", connect_timeout=5)

    assert len(drops) == 2
    assert hosts == ["their-host"] * 3


@pytest.mark.parametrize(
    ("module_name", "class_name", "config", "override"),
    [
        ("redshift", "RedshiftAdapter", {**SERVER, "database": "own"}, {"host": "h2", "port": 2, "database": "d2"}),
        (
            "trino",
            "TrinoAdapter",
            {**SERVER, "catalog": "own", "schema": "own"},
            {"host": "h2", "port": 2, "catalog": "c2", "schema": "s2"},
        ),
        ("starrocks", "StarRocksAdapter", {**SERVER, "database": "own"}, {"host": "h2", "port": 2, "database": "d2"}),
        (
            "snowflake",
            "SnowflakeAdapter",
            {"account": "own", "username": "u", "password": "p", "database": "own", "schema": "own"},
            {"account": "a2", "database": "d2", "schema": "s2"},
        ),
        (
            "azure_synapse",
            "AzureSynapseAdapter",
            {"server": "own", "username": "u", "password": "p", "database": "own"},
            {"server": "s2", "port": 2, "database": "d2"},
        ),
    ],
)
def test_an_override_the_connection_honours_becomes_the_target_of_every_step(
    monkeypatch: pytest.MonkeyPatch, module_name: str, class_name: str, config: dict[str, Any], override: dict[str, Any]
) -> None:
    adapter = _adapter(monkeypatch, module_name, class_name, config)
    seen: list[dict[str, Any]] = []

    def check(**_config: Any) -> bool:
        seen.append({key: getattr(adapter, key) for key in override})
        raise RuntimeError("stopped at the check")

    monkeypatch.setattr(adapter, "check_database_exists", check)

    with pytest.raises(RuntimeError, match="stopped at the check"):
        adapter.create_connection(**override)

    assert seen == [override]


def test_bigquery_checks_loads_and_drops_in_one_project_whatever_project_the_client_bills(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = _adapter(monkeypatch, "bigquery", "BigQueryAdapter", {"project_id": "own-project", "dataset_id": "own"})
    projects: list[str] = []
    client = MagicMock()

    def dataset(dataset_id: str, project: str = "their-project") -> MagicMock:
        projects.append(project)
        return MagicMock()

    client.dataset = dataset
    monkeypatch.setattr(adapter, "_create_admin_client", lambda **_config: client)

    adapter._get_existing_tables(client)
    adapter._create_database_container(client)
    adapter._lookup_target_table(client, "orders")
    adapter.drop_database()

    assert projects == ["own-project"] * 4


def test_an_override_ends_with_its_run_and_a_blank_one_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _adapter(
        monkeypatch, "redshift", "RedshiftAdapter", {**SERVER, "database": "own", "force_recreate": True}
    )
    checked: list[tuple[str, str]] = []
    dropped: list[tuple[str, str]] = []

    def list_unrelated(_validator: DatabaseValidator) -> tuple[str, ...]:
        checked.append((adapter.host, adapter.database))
        return ()

    def drop(**_config: Any) -> None:
        dropped.append((adapter.host, adapter.database))
        raise RuntimeError("stopped before destroying")

    monkeypatch.setattr(adapter, "check_server_database_exists", lambda **_config: True)
    monkeypatch.setattr(adapter, "drop_database", drop)
    monkeypatch.setattr(DatabaseValidator, "find_unrelated_tables", list_unrelated)

    for override in ({"host": "their-host", "database": "theirs"}, {}, {"host": "", "database": ""}):
        adapter._reset_run_scoped_state()
        with pytest.raises(RuntimeError, match="Could not remove existing database"):
            adapter.create_connection(**override)

    assert dropped == [("their-host", "theirs"), ("127.0.0.1", "own"), ("127.0.0.1", "own")]
    assert checked == dropped


def test_clickhouse_server_opens_the_database_it_is_given(monkeypatch: pytest.MonkeyPatch) -> None:
    client = MagicMock()
    monkeypatch.setattr("benchbox.platforms.clickhouse.setup.ClickHouseClient", client)
    adapter = _adapter(monkeypatch, "clickhouse_server", "ClickHouseServerAdapter", {**SERVER, "database": "own"})
    monkeypatch.setattr(adapter, "check_database_exists", lambda **_config: False)
    monkeypatch.setattr(adapter, "_ensure_server_database_exists", lambda *_args, **_config: None)

    adapter.create_connection(host="their-host", database="theirs")

    assert client.call_args.kwargs["database"] == "theirs"
    assert (adapter.host, adapter.database) == ("their-host", "theirs")
