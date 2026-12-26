from __future__ import annotations

import importlib
import inspect
import pkgutil
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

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


def _load(adapter: _ServerAdapter) -> list[str]:
    created: list[str] = []
    adapter.create_schema = lambda benchmark, connection: created.append("schema") or 0.0
    adapter.load_data = lambda benchmark, connection, data_dir: (dict.fromkeys(benchmark.get_schema(), 1), 0.0, None)
    adapter.open_loaded_database(adapter.benchmark_instance).close()
    return created


def _tables(storage: Path) -> set[str]:
    return {name for (name,) in _sql(storage, "SELECT name FROM sqlite_master WHERE type = 'table'")}


def test_users_tables_survive_an_existence_check_that_missed_the_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "server"
    _user_tables(storage)
    adapter = _ServerAdapter(storage)
    monkeypatch.setattr(adapter, "check_server_database_exists", lambda **connection_config: False)
    monkeypatch.setattr(adapter, "create_schema", lambda benchmark, connection: pytest.fail("tables were replaced"))

    with pytest.raises(
        RuntimeError, match=r"customer, orders in database 'shop'.*--force datagen to drop the whole database"
    ):
        adapter.open_loaded_database(adapter.benchmark_instance)

    assert _tables(storage) == {"customer", "orders"}
    assert _sql(storage, "SELECT id FROM orders") == [(7,)]


@pytest.mark.parametrize("seen", [True, False])
def test_a_database_whose_tables_cannot_be_listed_is_neither_reused_nor_loaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seen: bool
) -> None:
    storage = tmp_path / "server"
    _user_tables(storage)
    adapter = _ServerAdapter(storage)

    def fail(connection: Any) -> list[str]:
        raise ConnectionError("503 backend error")

    monkeypatch.setattr(adapter, "_get_existing_tables", fail)
    monkeypatch.setattr(adapter, "check_server_database_exists", lambda **connection_config: seen)
    monkeypatch.setattr(adapter, "create_schema", lambda benchmark, connection: pytest.fail("tables were replaced"))

    with pytest.raises(RuntimeError, match="Could not check.*503 backend error"):
        adapter.open_loaded_database(adapter.benchmark_instance)

    assert adapter.drop_calls == []
    assert _tables(storage) == {"customer", "orders"}


class _SharedSchemaAdapter(_ServerAdapter):
    resets_tables_in_place = True

    def reset_database_in_place(self, **connection_config: Any) -> bool:
        for table in _tables(self.storage) & set(self._benchmark_table_names()):
            _sql(self.storage, f"DELETE FROM {table}")
        return True


@pytest.mark.parametrize("other_tables", [(), ("ledger",)])
def test_a_forced_reset_marks_only_a_schema_without_other_tables(tmp_path: Path, other_tables: tuple[str, ...]) -> None:
    storage = tmp_path / "server"
    _user_tables(storage)
    for name in other_tables:
        _sql(storage, f"CREATE TABLE {name} (id INTEGER)")

    _load(_SharedSchemaAdapter(storage, force_recreate=True))

    assert ("benchbox_tuning_metadata" in _tables(storage)) is (not other_tables)
    assert _tables(storage) >= {"customer", "orders", *other_tables}


def test_a_shared_schema_without_benchmark_tables_is_loaded_and_left_unmarked(tmp_path: Path) -> None:
    storage = tmp_path / "server"
    _sql(storage, "CREATE TABLE ledger (id INTEGER)", "INSERT INTO ledger VALUES (7)")

    assert _load(_SharedSchemaAdapter(storage)) == ["schema"]

    assert _sql(storage, "SELECT id FROM ledger") == [(7,)]
    assert _tables(storage) == {"ledger"}


def test_a_shared_schema_refusal_names_the_tables_that_would_be_replaced(tmp_path: Path) -> None:
    storage = tmp_path / "server"
    _user_tables(storage)
    _sql(storage, "CREATE TABLE ledger (id INTEGER)")

    with pytest.raises(RuntimeError) as refusal:
        _SharedSchemaAdapter(storage).create_connection()

    assert "customer, orders in database 'shop'" in str(refusal.value)
    assert "--force datagen to replace only these tables" in str(refusal.value)
    assert "ledger" not in str(refusal.value)
    assert _sql(storage, "SELECT id FROM orders") == [(7,)]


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


def _marks(adapter: _ServerAdapter, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    steps: list[str] = []
    monkeypatch.setattr(adapter, "_create_database_container", lambda connection: steps.append("container"))
    monkeypatch.setattr(TuningMetadataManager, "create_metadata_table", lambda self: not steps.append("marker"))
    with closing(sqlite3.connect(adapter.storage)) as connection:
        adapter.write_database_marker(connection)
    return steps


def test_an_external_run_does_not_mark_the_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _ServerAdapter(tmp_path / "shop.db")
    adapter.table_mode = "external"

    assert _marks(adapter, monkeypatch) == []


@pytest.mark.parametrize(("schema", "marked"), [("dbo", True), ("bench", False)])
def test_synapse_marks_only_the_schema_its_marker_is_created_in(schema: str, marked: bool) -> None:
    adapter = AzureSynapseAdapter.__new__(AzureSynapseAdapter)
    adapter.schema = schema

    assert adapter.marks_server_database is marked


def test_synapse_keeps_a_users_tables_in_a_schema_it_cannot_mark(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("benchbox.platforms.azure_synapse.check_platform_dependencies", lambda *a, **k: (True, []))
    adapter = AzureSynapseAdapter(server="h", username="u", password="p", database="shop", schema="bench")
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"orders": {}})
    connection = MagicMock()
    connection.cursor.return_value.fetchall.return_value = [("ORDERS",)]

    with pytest.raises(RuntimeError, match="refusing to replace.*orders"):
        adapter.write_database_marker(connection)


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
