from __future__ import annotations

import importlib
from typing import Any
from unittest.mock import MagicMock

import pytest

from benchbox.platforms.base.validation import DatabaseValidator

pytestmark = [pytest.mark.fast, pytest.mark.unit]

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


def test_redshift_checks_and_drops_on_the_host_it_connects_to(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _adapter(monkeypatch, "redshift", "RedshiftAdapter", {**SERVER, "database": "own"})
    hosts = _hosts_used(monkeypatch, adapter, "_connect_with_driver")

    adapter.drop_database(host="their-host", connect_timeout=5)

    assert hosts == ["their-host", "their-host"]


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
