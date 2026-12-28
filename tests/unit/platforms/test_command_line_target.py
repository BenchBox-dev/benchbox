from __future__ import annotations

import importlib
from typing import Any
from unittest.mock import MagicMock

import pytest

from benchbox.core.platform_config import get_platform_config
from benchbox.platforms import PlatformHookRegistry

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def _command_line_config(platform: str, options: dict[str, Any]) -> dict[str, Any]:
    database_config = PlatformHookRegistry.build_database_config(platform, options, {})
    return get_platform_config(database_config, None, "tpch", 0.01)


@pytest.mark.parametrize("platform", ["trino", "presto", "snowflake", "databricks", "synapse", "starrocks", "firebolt"])
def test_a_setting_the_user_did_not_give_is_not_passed_on(platform: str, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))

    config = _command_line_config(platform, {})

    assert [name for name, value in config.items() if value is None] == []


@pytest.mark.parametrize(
    ("platform", "class_name", "driver"), [("trino", "TrinoAdapter", "trino"), ("presto", "PrestoAdapter", "prestodb")]
)
@pytest.mark.parametrize(
    ("override", "expected"),
    [
        ({}, "tpch_sf001_notuning_noconstraints"),
        ({"schema": None}, "tpch_sf001_notuning_noconstraints"),
        ({"schema": "mine"}, "mine"),
    ],
)
def test_a_command_line_run_opens_the_generated_schema_unless_one_is_given(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    platform: str,
    class_name: str,
    driver: str,
    override: dict[str, Any],
    expected: str,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    module = importlib.import_module(f"benchbox.platforms.{platform}")
    monkeypatch.setattr(module, driver, MagicMock())
    config = _command_line_config(platform, {"catalog": "iceberg", "port": 8080})
    adapter = getattr(module, class_name).from_config(config)
    opened: list[str | None] = []

    def connect(params: dict[str, Any]) -> MagicMock:
        opened.append(params.get("schema"))
        return MagicMock()

    monkeypatch.setattr(adapter, "_connect_with_params", connect)
    monkeypatch.setattr(adapter, "_validate_catalog_exists", lambda catalog: catalog)
    monkeypatch.setattr(adapter, "check_database_exists", lambda **_config: False)

    adapter.create_connection(**{**config, **override})

    assert opened[-1] == expected


@pytest.mark.parametrize(
    ("platform", "class_name", "driver"), [("trino", "TrinoAdapter", "trino"), ("presto", "PrestoAdapter", "prestodb")]
)
def test_an_explicit_target_is_checked_dropped_and_opened(
    monkeypatch: pytest.MonkeyPatch, platform: str, class_name: str, driver: str
) -> None:
    module = importlib.import_module(f"benchbox.platforms.{platform}")
    monkeypatch.setattr(module, driver, MagicMock())
    adapter = getattr(module, class_name)(
        host="own-host", port=1, username="u", catalog="hive", schema="own", force_recreate=True
    )
    targets: dict[str, set[tuple[str, str, str]]] = {"checked": set(), "dropped": set(), "opened": set()}

    def record(step: str) -> bool:
        targets[step].add((adapter.host, adapter.catalog, adapter.schema))
        return True

    def connect(params: dict[str, Any]) -> MagicMock:
        if params["schema"] != "information_schema":
            targets["opened"].add((params["host"], params["catalog"], params["schema"]))
        return MagicMock()

    monkeypatch.setattr(adapter, "_validate_catalog_exists", lambda catalog: catalog)
    monkeypatch.setattr(adapter, "check_database_exists", lambda **_config: record("checked"))
    monkeypatch.setattr(adapter, "drop_database", lambda **_config: record("dropped"))
    monkeypatch.setattr(adapter, "_connect_with_params", connect)

    adapter.create_connection(host="their-host", catalog="hive", schema="theirs")

    assert targets == dict.fromkeys(targets, {("their-host", "hive", "theirs")})


def _adapter_with_recorded_sql(
    monkeypatch: pytest.MonkeyPatch, platform: str, class_name: str, driver: str
) -> tuple[Any, MagicMock]:
    module = importlib.import_module(f"benchbox.platforms.{platform}")
    connector = MagicMock()
    monkeypatch.setattr(module, driver, connector)
    adapter = getattr(module, class_name)(host="own-host", username="u", catalog="hive", schema="own")
    monkeypatch.setattr(adapter, "_validate_catalog_exists", lambda catalog: catalog)
    cursor = connector.dbapi.connect.return_value.cursor.return_value
    cursor.fetchall.return_value = []
    return adapter, cursor


@pytest.mark.parametrize(
    ("platform", "class_name", "driver"), [("trino", "TrinoAdapter", "trino"), ("presto", "PrestoAdapter", "prestodb")]
)
@pytest.mark.parametrize(
    ("given", "dropped"),
    [
        ({}, "hive.own"),
        ({"host": "their-host"}, "hive.own"),
        ({"host": "their-host", "catalog": None, "schema": None}, "hive.own"),
        ({"schema": "theirs"}, "hive.theirs"),
        ({"catalog": "iceberg", "schema": None}, "iceberg.own"),
        ({"catalog": "iceberg", "schema": "theirs"}, "iceberg.theirs"),
    ],
)
def test_a_drop_uses_the_configured_target_unless_one_is_given(
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    class_name: str,
    driver: str,
    given: dict[str, Any],
    dropped: str,
) -> None:
    adapter, cursor = _adapter_with_recorded_sql(monkeypatch, platform, class_name, driver)

    adapter.drop_database(**given)

    statements = [call.args[0] for call in cursor.execute.call_args_list]
    assert [sql.split()[4] for sql in statements if sql.startswith("DROP SCHEMA")] == [dropped]


@pytest.mark.parametrize(
    ("platform", "class_name", "driver"), [("trino", "TrinoAdapter", "trino"), ("presto", "PrestoAdapter", "prestodb")]
)
@pytest.mark.parametrize(
    "given",
    [
        {"schema": ""},
        {"catalog": ""},
        {"host": "their-host", "catalog": "iceberg", "schema": ""},
        {"host": "their-host", "catalog": "", "schema": "theirs"},
    ],
)
def test_a_drop_with_an_empty_target_is_refused_before_any_sql(
    monkeypatch: pytest.MonkeyPatch, platform: str, class_name: str, driver: str, given: dict[str, Any]
) -> None:
    adapter, cursor = _adapter_with_recorded_sql(monkeypatch, platform, class_name, driver)

    with pytest.raises(ValueError, match="Invalid catalog or schema identifier"):
        adapter.drop_database(**given)

    cursor.execute.assert_not_called()
