from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from click.testing import CliRunner

from benchbox.cli.main import cli
from benchbox.core.platform_manifest import PLATFORM_MANIFEST_BY_KEY
from benchbox.core.platform_registry import PlatformRegistry
from benchbox.platforms.hardcharger import HardchargerAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def test_registry_and_driver_free_dry_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setitem(dic=sys.modules, name="adbc_driver_hardcharger", value=None)
    entry = PLATFORM_MANIFEST_BY_KEY["hardcharger"]
    assert entry.support_status == "beta"
    assert entry.capabilities["sql_dialect"] == "duckdb"
    assert PlatformRegistry.get_adapter_class(platform_name="hardcharger") is HardchargerAdapter
    with pytest.raises(expected_exception=ImportError, match=r"benchbox\[hardcharger\]"):
        HardchargerAdapter()
    result = CliRunner().invoke(
        cli=cli,
        args=[
            "run",
            "--dry-run",
            str(tmp_path),
            "--platform",
            "hardcharger",
            "--benchmark",
            "tpch",
            "--scale",
            "0.01",
            "--non-interactive",
            "--platform-option",
            "password=test-only-secret",
        ],
    )
    assert result.exit_code == 0, result.output
    artifact = next(tmp_path.glob(pattern="tpch_hardcharger_2*.json"))
    raw = artifact.read_text(encoding="utf-8")
    assert "test-only-secret" not in raw + result.output
    plan = json.loads(s=raw)
    assert plan["database_config"]["type"] == "hardcharger"
    assert plan["warnings"] == []
    assert len(plan["queries"]) == 22


def test_chargewire_driver_and_isolated_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(name="GIZMOSQL_PASSWORD", value="unrelated")
    monkeypatch.delenv(name="HARDCHARGER_PASSWORD", raising=False)
    monkeypatch.setenv(name="HARDCHARGER_AUTH_TOKEN", value="test-only-token")
    driver = Mock()
    with patch.object(target=HardchargerAdapter, attribute="_load_driver", return_value=driver):
        adapter = HardchargerAdapter.from_config(
            config={
                "host": "::1",
                "tls_ca_cert": "ca.pem",
                "port": 443,
                "username": "bench",
                "benchmark": "tpch",
                "scale_factor": 1,
            }
        )
    conn = adapter._connect(autocommit=False)
    conn.close()
    driver.connect.assert_called_once_with(
        uri="hardcharger://[::1]:443",
        username="bench",
        password=None,
        access_token="test-only-token",
        tls_root_certs="ca.pem",
        tls_skip_verify=False,
        autocommit=False,
    )
    assert adapter.schema.startswith("benchbox_")
    assert "test-only-token" not in str(adapter.get_platform_info())
    driver.connect.side_effect = RuntimeError("authentication failed for test-only-token")
    with pytest.raises(expected_exception=RuntimeError, match="Hardcharger") as failure:
        adapter.create_connection()
    assert "test-only-token" not in str(failure.value)


@pytest.mark.parametrize(
    argnames="config",
    argvalues=[
        {"tls": False},
        {"tls_skip_verify": True},
        {"host": "localhost?tls=false"},
        {"password": "test", "auth_token": "test"},
        {"port": 0},
        {"port": 65536},
    ],
)
def test_unsafe_connections_rejected(config: dict[str, object]) -> None:
    with pytest.raises(expected_exception=ValueError):
        HardchargerAdapter(dry_run=True, **config)


@pytest.mark.parametrize(argnames="version", argvalues=["2.14.9", "2.15.0rc1", "unknown"])
def test_server_floor(version: str) -> None:
    adapter = HardchargerAdapter(dry_run=True)
    with (
        patch.object(target=adapter, attribute="_first_row", return_value=(version, "v2.0.1")),
        pytest.raises(expected_exception=ValueError, match="Hardcharger"),
    ):
        adapter._server_identity(connection=Mock())


def test_cluster_settings_are_distinct_from_execution_evidence() -> None:
    adapter = HardchargerAdapter(dry_run=True)
    with (
        patch.object(target=adapter, attribute="_first_row", return_value=("v2.16.1", "v2.0.1")),
        patch.object(
            target=adapter,
            attribute="_all_rows",
            return_value=[("hardcharger.cluster_enabled", "true"), ("hardcharger.distribution", "auto")],
        ),
    ):
        identity = adapter._server_identity(connection=Mock())
    assert identity["hardcharger_version"] == "2.16.1"
    assert identity["cluster_enabled"] is True
    assert identity["distribution"] == "auto"
    assert "edition" not in identity
