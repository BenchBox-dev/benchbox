from __future__ import annotations

import importlib
import inspect
import pkgutil
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import benchbox.platforms
from benchbox import TPCH
from benchbox.core.tuning.metadata import TuningMetadataManager
from benchbox.platforms.azure_synapse import AzureSynapseAdapter
from benchbox.platforms.base import PlatformAdapter
from benchbox.platforms.base.connection_lifecycle import ConnectionLifecycleMixin
from tests.unit.platforms.test_base_adapter_database_management import _TrackingAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

REFUSES_EVERY_DROP = {"AthenaAdapter", "FabricWarehouseAdapter", "PrestoTrinoAdapterBase"}


class _ServerAdapter(_TrackingAdapter):
    marks_server_database = True

    def __init__(self, storage: Path, **config: Any):
        super().__init__(database="shop", **config)
        self.database = "shop"
        self.storage = storage
        self.benchmark_instance = TPCH(scale_factor=0.01, output_dir=storage.parent / "data")

    def get_database_path(self, **connection_config: Any) -> str | None:
        return None

    def check_server_database_exists(self, **connection_config: Any) -> bool:
        return self.storage.exists()

    def create_connection(self, **connection_config: Any) -> sqlite3.Connection:
        self.handle_existing_database(**connection_config)
        return sqlite3.connect(self.storage)

    def execute_query(self, connection: sqlite3.Connection, query: str, query_id: str, **kwargs: Any) -> dict[str, Any]:
        return {"status": "SUCCESS", "result": connection.execute(query).fetchall()}

    def _get_existing_tables(self, connection: sqlite3.Connection) -> list[str]:
        return [name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]

    def drop_database(self, **connection_config: Any) -> None:
        self.drop_calls.append(connection_config)
        self.storage.unlink()


def _sql(storage: Path, *statements: str) -> list[tuple]:
    with closing(sqlite3.connect(storage)) as connection, connection:
        return [connection.execute(statement).fetchall() for statement in statements][-1]


def _user_tables(storage: Path) -> None:
    _sql(
        storage,
        "CREATE TABLE orders (id INTEGER)",
        "CREATE TABLE customer (id INTEGER)",
        "INSERT INTO orders VALUES (7)",
    )


def _interrupted_load(storage: Path, monkeypatch: pytest.MonkeyPatch, **config: Any) -> _ServerAdapter:
    adapter = _ServerAdapter(storage, **config)

    def create_one_table(benchmark: Any, connection: sqlite3.Connection) -> float:
        connection.execute("CREATE TABLE orders (id INTEGER)")
        raise KeyboardInterrupt

    monkeypatch.setattr(adapter, "create_schema", create_one_table)
    with pytest.raises(KeyboardInterrupt):
        adapter.open_loaded_database(adapter.benchmark_instance)
    return adapter


def test_users_own_tables_are_refused_by_name_and_left_intact(tmp_path: Path) -> None:
    storage = tmp_path / "server"
    _user_tables(storage)
    adapter = _ServerAdapter(storage)

    with pytest.raises(
        RuntimeError,
        match=r"database 'shop'.*no BenchBox marker.*left unchanged.*another database name.*--force datagen",
    ):
        adapter.create_connection()

    assert adapter.drop_calls == []
    assert _sql(storage, "SELECT id FROM orders") == [(7,)]


def test_a_users_database_is_never_marked(tmp_path: Path) -> None:
    storage = tmp_path / "server"
    _user_tables(storage)
    with closing(sqlite3.connect(storage)) as connection:
        _ServerAdapter(storage).write_database_marker(connection)

    assert _sql(storage, "SELECT name FROM sqlite_master ORDER BY name") == [("customer",), ("orders",)]


def test_an_interrupted_load_is_replaced_by_the_next_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    storage = tmp_path / "server"
    _interrupted_load(storage, monkeypatch)
    adapter = _ServerAdapter(storage)

    adapter.create_connection().close()

    assert len(adapter.drop_calls) == 1
    assert _sql(storage, "SELECT count(*) FROM sqlite_master") == [(0,)]


def test_force_replaces_a_database_without_a_marker(tmp_path: Path) -> None:
    storage = tmp_path / "server"
    _user_tables(storage)
    adapter = _ServerAdapter(storage, force_recreate=True)

    adapter.create_connection().close()

    assert len(adapter.drop_calls) == 1


def test_a_platform_that_cannot_store_the_marker_warns_and_then_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    storage = tmp_path / "server"
    monkeypatch.setattr("benchbox.core.tuning.metadata.TuningMetadataManager.create_metadata_table", lambda self: False)
    with caplog.at_level("WARNING"):
        _interrupted_load(storage, monkeypatch)
    assert "Could not mark this database as made by BenchBox" in caplog.text
    adapter = _ServerAdapter(storage)

    with pytest.raises(RuntimeError, match="no BenchBox marker"):
        adapter.create_connection()

    assert adapter.drop_calls == []


def test_doris_gets_a_table_definition_it_accepts() -> None:
    statement = TuningMetadataManager(SimpleNamespace(platform_name="Apache Doris"))._get_create_table_sql()

    assert "created_at DATETIME NOT NULL" in statement
    assert "DISTRIBUTED BY HASH (table_name)" in statement
    assert "'replication_num'='1'" in statement


def test_the_refusal_names_the_schema_on_a_platform_without_databases() -> None:
    adapter = _ServerAdapter(Path("unused"))
    adapter.database = None
    adapter.schema = "tpch_sf1"

    assert adapter._server_database_name(schema=None) == "tpch_sf1"


@pytest.mark.parametrize(("schema", "marked"), [("dbo", True), ("bench", False)])
def test_synapse_marks_only_the_schema_its_marker_is_created_in(schema: str, marked: bool) -> None:
    adapter = AzureSynapseAdapter.__new__(AzureSynapseAdapter)
    adapter.schema = schema

    assert adapter.marks_server_database is marked


def test_every_platform_that_drops_a_server_database_marks_the_ones_it_makes() -> None:
    adapters = set()
    for module in pkgutil.walk_packages(benchbox.platforms.__path__, "benchbox.platforms."):
        try:
            members = vars(importlib.import_module(module.name)).values()
        except ImportError:
            continue
        adapters |= {c for c in members if inspect.isclass(c) and issubclass(c, PlatformAdapter)}
    base = ConnectionLifecycleMixin
    droppers = {
        adapter
        for adapter in adapters
        if adapter.check_server_database_exists is not base.check_server_database_exists
        and adapter.__name__ not in REFUSES_EVERY_DROP
    }

    assert {"PostgreSQLAdapter", "StarRocksAdapter", "TrinoAdapter"} <= {adapter.__name__ for adapter in droppers}
    assert sorted(adapter.__name__ for adapter in droppers if not adapter.marks_server_database) == []
