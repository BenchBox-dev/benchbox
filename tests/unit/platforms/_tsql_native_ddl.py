from __future__ import annotations

import re
from typing import Any
from unittest.mock import MagicMock

import pytest

from benchbox.core.benchmark_registry import get_benchmark_class
from benchbox.platforms.azure_synapse import AzureSynapseAdapter
from benchbox.platforms.base.connection_lifecycle import DATABASE_MARKER
from benchbox.platforms.fabric_warehouse import FabricWarehouseAdapter

UNSIZED_TEXT = re.compile(r"\b(?:N?VARCHAR|N?CHAR)\b(?!\s*\()")

on_both_platforms = pytest.mark.parametrize(
    "adapter_class", [AzureSynapseAdapter, FabricWarehouseAdapter], ids=["synapse", "fabric"]
)


def create_schema(adapter_class: type, benchmark: Any, monkeypatch: pytest.MonkeyPatch, connection: MagicMock) -> None:
    module = adapter_class.__module__
    monkeypatch.setattr(f"{module}.pyodbc", MagicMock(Error=type("Error", (Exception,), {})))
    monkeypatch.setattr(f"{module}.check_platform_dependencies", lambda *args, **kwargs: (True, []))
    adapter = adapter_class(
        server="test.example.net",
        workspace="workspace",
        database="testdb",
        username="admin",
        password="secret",
    )
    if isinstance(benchmark, str):
        benchmark = get_benchmark_class(benchmark)(scale_factor=1.0)
    adapter.create_schema(benchmark, connection)


def created_table_ddl(connection: MagicMock) -> list[str]:
    executed = [call.args[0] for call in connection.cursor.return_value.execute.call_args_list]
    return [statement for statement in executed if "CREATE TABLE" in statement and DATABASE_MARKER not in statement]


def native_ddl(adapter_class: type, benchmark: Any, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    connection = MagicMock()
    create_schema(adapter_class, benchmark, monkeypatch, connection)
    return created_table_ddl(connection)
