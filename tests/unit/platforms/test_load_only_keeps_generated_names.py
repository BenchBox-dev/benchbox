from __future__ import annotations

from unittest.mock import MagicMock

import pytest

import benchbox.security.credentials as credentials
from benchbox.core.hooks.platform_hooks import PlatformHookRegistry
from benchbox.core.platform_config import get_platform_config
from benchbox.core.platform_registry import PlatformRegistry

pytestmark = [pytest.mark.medium, pytest.mark.unit]


def _configured(monkeypatch, platform, saved):
    class SavedCredentials:
        def __init__(self, *args, **kwargs):
            pass

        def get_platform_credentials(self, name):
            return dict(saved)

    monkeypatch.setattr(credentials, "CredentialManager", SavedCredentials)
    adapter_class = PlatformRegistry.get_adapter_class(platform)
    database_config = PlatformHookRegistry.build_database_config(
        platform, {}, {"benchmark": "tpch", "scale_factor": 0.01}
    )
    platform_config = get_platform_config(database_config, None, benchmark_name="tpch", scale_factor=0.01)
    return platform_config, adapter_class.from_config(platform_config)


def test_load_only_creates_the_generated_schema_on_trino(monkeypatch):
    import trino

    driver = MagicMock()
    cursor = driver.return_value.cursor.return_value
    cursor.fetchone.return_value = None
    cursor.fetchall.return_value = [("hive",)]
    monkeypatch.setattr(trino.dbapi, "connect", driver)
    platform_config, adapter = _configured(monkeypatch, "trino", {"host": "h", "catalog": "hive"})

    adapter.create_connection(**platform_config)

    statements = [call.args[0] for call in cursor.execute.call_args_list]
    assert [s for s in statements if s.startswith("CREATE SCHEMA")] == [
        f"CREATE SCHEMA IF NOT EXISTS hive.{adapter.schema}"
    ]
    assert adapter.schema and adapter.schema != "None"


def test_load_only_opens_the_generated_database_on_starrocks(monkeypatch):
    import pymysql

    driver = MagicMock()
    monkeypatch.setattr(pymysql, "connect", driver)
    platform_config, adapter = _configured(monkeypatch, "starrocks", {"host": "h", "username": "u", "password": "p"})

    adapter.create_connection(**platform_config)

    assert adapter.database
    assert driver.call_args.kwargs["database"] == adapter.database


def test_load_only_reads_the_dataset_from_the_configured_bigquery_project(monkeypatch):
    import benchbox.platforms.bigquery as bigquery

    monkeypatch.setattr(bigquery, "bigquery", MagicMock())
    monkeypatch.setattr(bigquery, "storage", MagicMock())
    monkeypatch.setattr(bigquery, "google_auth", MagicMock(default=lambda: (None, "default-project")), raising=False)
    monkeypatch.setattr(bigquery.google.auth, "default", lambda: (None, "default-project"), raising=False)
    platform_config, adapter = _configured(monkeypatch, "bigquery", {})
    adapter._load_credentials = lambda path: None

    adapter.create_connection(**platform_config)

    assert bigquery.bigquery.Client.call_args.kwargs["project"] == "default-project"
    assert bigquery.bigquery.Client.call_args.kwargs["location"] == adapter.location


def test_a_name_the_user_set_is_passed_through(monkeypatch):
    platform_config, adapter = _configured(
        monkeypatch, "trino", {"host": "h", "catalog": "hive", "schema": "analytics"}
    )

    assert platform_config["schema"] == adapter.schema == "analytics"
