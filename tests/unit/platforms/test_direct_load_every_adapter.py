from __future__ import annotations

import contextlib
import importlib
import inspect
import logging
import pkgutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

import benchbox.platforms
from benchbox.platforms.base.adapter import PlatformAdapter
from benchbox.platforms.base.data_loading import DataSource, DataSourceResolver

pytestmark = [pytest.mark.unit, pytest.mark.medium]

_REGISTERS_EXTERNAL = "registers external locations over its own staged files and refuses to replace other tables"
_DOES_NOT_INSERT = {
    "AWSGlueAdapter": _REGISTERS_EXTERNAL,
    "AthenaSparkAdapter": _REGISTERS_EXTERNAL,
    "DataprocAdapter": _REGISTERS_EXTERNAL,
    "DataprocServerlessAdapter": _REGISTERS_EXTERNAL,
    "EMRServerlessAdapter": _REGISTERS_EXTERNAL,
    "FabricSparkAdapter": _REGISTERS_EXTERNAL,
    "QuantonAdapter": _REGISTERS_EXTERNAL,
    "SynapseSparkAdapter": _REGISTERS_EXTERNAL,
    "DataFusionAdapter": "registers session tables over files; it writes no existing table",
    "PolarsAdapter": "registers in-memory frames in its own session; it writes no existing table",
    "FabricLakehouseAdapter": "is read-only and raises on load",
}

_MUTATIONS = ("insert", "copy", "put", "truncate", "delete", "update", "drop", "remove", "merge")


def _subclasses(cls: type) -> set[type]:
    return {found for child in cls.__subclasses__() for found in (child, *_subclasses(child))}


def _concrete_adapters() -> list[type]:
    for module in pkgutil.walk_packages(benchbox.platforms.__path__, "benchbox.platforms."):
        importlib.import_module(module.name)
    return sorted(
        (
            cls
            for cls in _subclasses(PlatformAdapter)
            if cls.__module__.startswith("benchbox.") and not inspect.isabstract(cls)
        ),
        key=lambda cls: cls.__name__,
    )


class _Connection:
    def __init__(self, calls: list[str], name: str = "connection") -> None:
        self._calls = calls
        self._name = name

    def __getattr__(self, name: str) -> _Connection:
        return _Connection(self._calls, name)

    def __call__(self, *args: Any, **_: Any) -> _Connection:
        self._calls.append(f"{self._name} {args[0] if args else ''}")
        return self

    def __iter__(self) -> Any:
        return iter(())


def _changes(calls: list[str]) -> list[str]:
    changed = []
    for call in calls:
        name, _, argument = call.partition(" ")
        words = argument.split()
        if name in ("write_table", "adbc_ingest", "insertInto") or (words and words[0].lower() in _MUTATIONS):
            changed.append(call)
    return changed


_TRINO = {"catalog": "hive", "schema": "s", "source_catalog": None}
_BEFORE_THE_CHECK: dict[str, dict[str, Any]] = {
    "ClickHouseAdapter": {"deployment_mode": "server"},
    "DorisAdapter": {"database": "db", "_creation_target": lambda _: ("db",)},
    "PrestoAdapter": _TRINO,
    "PrestoTrinoAdapterBase": _TRINO,
    "StarburstAdapter": _TRINO,
    "TrinoAdapter": _TRINO,
    "QuestDBAdapter": {"loading_method": "rest", "_keep_connection_alive": lambda _: contextlib.nullcontext()},
    "StarRocksAdapter": {
        "host": "h",
        "http_port": 1,
        "port": 2,
        "database": "db",
        "username": "u",
        "password": "p",
        "_creation_target": lambda _: ("db",),
    },
    "AthenaAdapter": {
        "s3_bucket": "bucket",
        "data_format": "tbl",
        "_get_s3_client": lambda: None,
        "_check_load_folders": lambda *_: None,
    },
    "DatabricksAdapter": {"table_format": "delta"},
    "DatabricksDataFrameAdapter": {"table_format": "delta"},
    "GizmoSQLAdapter": {
        "require_writable": lambda *_: None,
        "_connect": lambda **_: _Connection([]),
        "_configure_session": lambda _: None,
    },
    "ClickHouseCloudAdapter": {"s3_staging_url": None, "gcs_staging_url": None},
    "DatabendAdapter": {"database": "db"},
    "FireboltAdapter": {"deployment_mode": "core", "core_native_load": False, "database": "db"},
    "SnowflakeAdapter": {
        "allow_greybeam_inline_load": False,
        "query_tag": None,
        "warehouse": "w",
        "database": "db",
        "schema": "s",
    },
    "SnowparkConnectAdapter": {"database": "db", "schema": "s", "_session": None},
}


def _inserting_adapters() -> list[Any]:
    cases = [
        pytest.param(cls, _BEFORE_THE_CHECK.get(cls.__name__, {}), id=cls.__name__)
        for cls in _concrete_adapters()
        if cls.__name__ not in _DOES_NOT_INSERT
    ]
    cloud = next(case.values[0] for case in cases if case.id == "ClickHouseCloudAdapter")
    cases += [
        pytest.param(cloud, {"s3_staging_url": "s3://b", "gcs_staging_url": None}, id="ClickHouseCloudAdapter-s3"),
        pytest.param(cloud, {"s3_staging_url": None, "gcs_staging_url": "gs://b"}, id="ClickHouseCloudAdapter-gcs"),
    ]
    return cases


def _adapter(cls: type, attributes: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Any:
    adapter = object.__new__(cls)
    adapter.logger = logging.getLogger(__name__)
    silent = lambda *a, **k: None
    values = {
        "force_recreate": False,
        "dry_run": False,
        "dry_run_mode": False,
        "table_mode": "native",
        "platform_config": {},
        "schema": "bench",
        "requested_table_format": None,
        "tuning_enabled": False,
        "database_marker_replaceable_sql": None,
        "_creation_target": lambda _: ("here",),
        "log_operation_start": silent,
        "log_operation_complete": silent,
        "log_verbose": silent,
        "log_very_verbose": silent,
        **attributes,
    }
    for name, value in values.items():
        monkeypatch.setattr(adapter, name, value, raising=False)
    return adapter


_SOURCE_ONLY_NAME = {"InfluxDBAdapter": "cpu"}


@pytest.mark.parametrize("declared", [True, False], ids=["declared", "source_only"])
@pytest.mark.parametrize(("cls", "attributes"), _inserting_adapters())
def test_a_direct_load_refuses_a_users_table_before_changing_it(
    cls: type, attributes: dict[str, Any], declared: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    table = "orders" if declared else _SOURCE_ONLY_NAME.get(cls.__name__, "orders")
    data = tmp_path / f"{table}.csv"
    data.write_text("1|\n")
    source = DataSource(source_type="test", tables={table: [data]})
    monkeypatch.setattr(DataSourceResolver, "resolve", lambda *_: source)
    monkeypatch.setattr("benchbox.platforms.influxdb._dependencies.INFLUXDB3_AVAILABLE", True)
    for module in ("snowpark_connect", "motherduck"):
        monkeypatch.setattr(f"benchbox.platforms.{module}.parquet_loader_files", lambda *_: {table: [data]})
    monkeypatch.setattr("benchbox.platforms.snowpark_connect.require_native_sources", lambda *a, **k: None)
    adapter = _adapter(cls, attributes, monkeypatch)
    monkeypatch.setattr(adapter, "_get_existing_tables", lambda _: [table, "someone_elses"])
    for resolver in ("_resolve_data_files", "_resolve_databricks_data_files"):
        if hasattr(cls, resolver):
            resolved = source.tables if cls.__name__ == "AthenaAdapter" else source
            monkeypatch.setattr(adapter, resolver, lambda *_, resolved=resolved: resolved)
    if hasattr(cls, "_resolve_cloud_data_files"):
        monkeypatch.setattr(adapter, "_resolve_cloud_data_files", lambda *_: source.tables)
        monkeypatch.setattr(adapter, "_create_s3_client", MagicMock)
        monkeypatch.setattr(adapter, "_create_gcs_client", MagicMock)
    benchmark = SimpleNamespace(tables={table: data}, output_dir=tmp_path)
    if not declared:
        benchmark.get_table_names = lambda: ["lineitem"]
    calls: list[str] = []

    with pytest.raises(RuntimeError, match=rf"table\(s\) {table} .*add rows"):
        adapter.load_data(benchmark, _Connection(calls), tmp_path)

    assert _changes(calls) == []


def test_fabric_lakehouse_refuses_every_load(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cls = next(cls for cls in _concrete_adapters() if cls.__name__ == "FabricLakehouseAdapter")
    calls: list[str] = []

    with pytest.raises(Exception, match="LOAD DATA"):
        _adapter(cls, {}, monkeypatch).load_data(SimpleNamespace(), _Connection(calls), tmp_path)

    assert calls == []


def test_every_exemption_names_an_adapter() -> None:
    assert set(_DOES_NOT_INSERT) <= {cls.__name__ for cls in _concrete_adapters()}
