from __future__ import annotations

import importlib
import inspect
import pkgutil
import sqlite3
from contextlib import closing, nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

import benchbox.platforms
from benchbox import TPCH, TransactionPrimitives
from benchbox.cli.tuning_runtime import build_baseline_unified_config
from benchbox.clickbench import ClickBench
from benchbox.core.tuning.interface import TableTuning, TuningColumn, UnifiedTuningConfiguration
from benchbox.core.tuning.metadata import TuningMetadataManager
from benchbox.joinorder import JoinOrder
from benchbox.platforms.azure_synapse import AzureSynapseAdapter
from benchbox.platforms.base import PlatformAdapter
from benchbox.platforms.base.connection_lifecycle import DATABASE_MARKER
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.write_primitives import WritePrimitives
from tests.unit.platforms.test_base_adapter_database_management import _TrackingAdapter
from tests.unit.platforms.test_snowflake_shared_database import _ExistingTablesAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

NEVER_REPLACES_NATIVE_TABLES = {
    "AWSGlueAdapter",
    "AthenaSparkAdapter",
    "DataFusionAdapter",
    "DataprocAdapter",
    "DataprocServerlessAdapter",
    "EMRServerlessAdapter",
    "FabricLakehouseAdapter",
    "FabricSparkAdapter",
    "InfluxDBAdapter",
    "PolarsAdapter",
    "PrestoTrinoAdapterBase",
    "QuantonAdapter",
    "SynapseSparkAdapter",
}


TUNING_RECORDS_DDL = (
    "CREATE TABLE benchbox_tuning_metadata (table_name TEXT, tuning_type TEXT, column_name TEXT, "
    "column_order INTEGER, configuration_hash TEXT, created_at TEXT, platform TEXT)"
)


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


def _deny_object_types(monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(*_args: Any) -> dict[str, str]:
        raise PermissionError("catalog access denied")

    monkeypatch.setattr(_ServerAdapter, "relation_kinds", denied)


def test_an_incomplete_database_whose_object_types_cannot_be_read_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "server"
    _interrupted_load(storage, monkeypatch)
    _sql(storage, "CREATE VIEW customer AS SELECT 7 AS id")
    before = storage.read_bytes()
    _deny_object_types(monkeypatch)
    adapter = _ServerAdapter(storage)

    with pytest.raises(RuntimeError, match="catalog access denied.*will not drop a database it could not inspect"):
        adapter.create_connection()

    assert adapter.drop_calls == []
    assert storage.read_bytes() == before


@pytest.mark.parametrize(
    ("in_place", "extra", "named"),
    [(False, ["payroll"], True), (False, [], False), (True, ["payroll"], False)],
    ids=["whole-database", "nothing-to-lose", "resets-own-tables-only"],
)
def test_a_refusal_names_the_tables_that_forcing_a_rebuild_would_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_place: bool, extra: list[str], named: bool
) -> None:
    storage = tmp_path / "server"
    _interrupted_load(storage, monkeypatch)
    _sql(storage, "SELECT 1", *(f"CREATE TABLE {name} (id INTEGER)" for name in extra))
    _deny_object_types(monkeypatch)
    monkeypatch.setattr(_ServerAdapter, "resets_tables_in_place", in_place, raising=False)

    with pytest.raises(RuntimeError, match="could not inspect") as refusal:
        _ServerAdapter(storage).create_connection()

    assert ("would also delete objects that do not belong to this benchmark: payroll." in str(refusal.value)) is named


@pytest.mark.parametrize("tuned", [False, True])
def test_a_complete_database_is_reused_when_object_types_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tuned: bool
) -> None:
    storage = tmp_path / "server"
    _open_loaded(storage, tuned=tuned)
    _deny_object_types(monkeypatch)

    assert _is_reused(storage, tuned=tuned)


def test_an_empty_database_is_loaded_when_object_types_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "server"
    _sql(storage, "CREATE TABLE placeholder (id INTEGER)", "DROP TABLE placeholder")
    _deny_object_types(monkeypatch)

    _open_loaded(storage, tuned=False)

    assert _sql(storage, "SELECT id FROM orders") == [(1,)]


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
        return 0.0

    def interrupt(*args: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(adapter, "create_schema", create_one_table)
    monkeypatch.setattr(adapter, "load_data", interrupt)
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


def _next_run_after_an_interrupted_load(storage: Path, benchmark_class: type) -> _ServerAdapter:
    adapter, next_run = _ServerAdapter(storage), _ServerAdapter(storage)
    benchmark = benchmark_class(scale_factor=1.0, output_dir=storage.parent / "data")
    adapter.benchmark_instance = next_run.benchmark_instance = benchmark

    def interrupt(*args: Any) -> Any:
        raise KeyboardInterrupt

    adapter.create_schema = lambda benchmark, connection: 0.0
    adapter.load_data = interrupt
    with pytest.raises(KeyboardInterrupt):
        adapter.open_loaded_database(benchmark)
    assert _tables(storage) == {"benchbox_database_marker"}
    return next_run


@pytest.mark.parametrize("benchmark_class", [ClickBench, JoinOrder])
def test_one_failed_listing_never_drops_a_marked_database_with_a_users_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, benchmark_class: type
) -> None:
    storage = tmp_path / "server"
    adapter = _next_run_after_an_interrupted_load(storage, benchmark_class)
    _sql(storage, "CREATE TABLE mine (id INTEGER)", "INSERT INTO mine VALUES (7)")
    list_tables = adapter._get_existing_tables
    failures = [ValueError("listing failed")]

    def fail_once(connection: sqlite3.Connection) -> list[str]:
        if failures:
            raise failures.pop()
        return list_tables(connection)

    monkeypatch.setattr(adapter, "_get_existing_tables", fail_once)

    with pytest.raises(RuntimeError, match="Could not check.*listing failed"):
        adapter.create_connection()

    assert adapter.drop_calls == []
    assert _sql(storage, "SELECT id FROM mine") == [(7,)]


@pytest.mark.parametrize("benchmark_class", [ClickBench, JoinOrder])
def test_an_interrupted_load_is_not_reused_whatever_form_the_schema_takes(
    tmp_path: Path, benchmark_class: type
) -> None:
    next_run = _next_run_after_an_interrupted_load(tmp_path / "server", benchmark_class)
    next_run.load_data = lambda benchmark, connection, data_dir: ({"hits": 1}, 0.0, None)
    created: list[str] = []
    next_run.create_schema = lambda benchmark, connection: created.append("schema") or 0.0

    next_run.open_loaded_database(next_run.benchmark_instance).close()

    assert created == ["schema"]


@pytest.mark.parametrize("entry_point", ["run_benchmark", "open_loaded_database"])
def test_a_python_run_keeps_a_users_table_in_a_marked_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry_point: str
) -> None:
    storage = tmp_path / "server"
    benchmark = _interrupted_load(storage, monkeypatch).benchmark_instance
    _sql(storage, "CREATE TABLE mine (id INTEGER)", "INSERT INTO mine VALUES (7)")
    adapter = _ServerAdapter(storage)
    adapter.benchmark = adapter.benchmark_instance = None
    monkeypatch.setattr(adapter, "_create_enhanced_data_generation_phase", lambda benchmark: None)

    with pytest.raises(RuntimeError, match="mine"):
        getattr(adapter, entry_point)(benchmark)

    assert adapter.drop_calls == []
    assert _sql(storage, "SELECT id FROM mine") == [(7,)]


@pytest.mark.parametrize("adapter_class", [DuckDBAdapter, _ServerAdapter])
def test_an_untuned_run_never_reuses_a_tuned_database(tmp_path: Path, adapter_class: type) -> None:
    storage = tmp_path / "bench.db"
    benchmark = SimpleNamespace(name="tiny", scale_factor=1.0, get_schema=lambda: {"orders": {}})

    def open_for_run(tuned: bool) -> tuple[Any, Any]:
        if adapter_class is _ServerAdapter:
            adapter = _ServerAdapter(storage, tuning_enabled=tuned)
        else:
            adapter = adapter_class(database_path=str(storage), tuning_enabled=tuned)
        adapter.unified_tuning_configuration = (
            UnifiedTuningConfiguration() if tuned else build_baseline_unified_config()
        )
        adapter.benchmark_instance = benchmark
        return adapter, adapter.create_connection()

    tuned_adapter, connection = open_for_run(tuned=True)
    tuned_adapter.write_database_marker(connection)
    connection.execute("CREATE TABLE orders (id INTEGER)")
    connection.commit()
    assert tuned_adapter.save_tuning_metadata(connection) is True
    connection.close()

    untuned_adapter, connection = open_for_run(tuned=False)
    with closing(connection):
        assert untuned_adapter.database_was_reused is False
        assert any("notuning" in error for error in untuned_adapter._drift_validation_result.errors)
        assert untuned_adapter._get_existing_tables(connection) == []


@pytest.mark.parametrize("open_database", ["create_connection", "test_connection"])
def test_opening_a_database_without_a_benchmark_never_replaces_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, open_database: str
) -> None:
    storage = tmp_path / "server"
    benchmark = _interrupted_load(storage, monkeypatch).benchmark_instance
    _sql(storage, TUNING_RECORDS_DDL)
    adapter = _ServerAdapter(storage)
    adapter.benchmark = adapter.benchmark_instance = None

    assert getattr(adapter, open_database)()
    assert adapter.drop_calls == []
    assert adapter.database_was_reused is True

    adapter.benchmark_instance = benchmark
    adapter.create_connection().close()
    assert len(adapter.drop_calls) == 1
    assert adapter.database_was_reused is False


class _SharedSchemaAdapter(_ServerAdapter):
    resets_tables_in_place = True

    def reset_database_in_place(self, **connection_config: Any) -> bool:
        existing = _tables(self.storage)
        for table in existing & self._tables_to_reset():
            _sql(self.storage, f"DELETE FROM {table}")
        if "benchbox_tuning_metadata" in existing:
            clear = self._clear_tuning_records_statements("benchbox_tuning_metadata", existing)
            _sql(self.storage, *(statement.replace("TRUNCATE TABLE", "DELETE FROM") for statement in clear))
        return True


def test_a_shared_schema_with_only_other_tables_is_loaded_when_object_types_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "server"
    _sql(storage, "CREATE TABLE ledger (id INTEGER)", "INSERT INTO ledger VALUES (7)")
    _deny_object_types(monkeypatch)

    _SharedSchemaAdapter(storage).create_connection().close()

    assert _sql(storage, "SELECT id FROM ledger") == [(7,)]


def test_a_shared_schema_with_only_tuning_records_is_loaded_when_object_types_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "server"
    _open_loaded(storage, tuned=True)
    _sql(storage, "DROP TABLE orders")
    remaining = _tables(storage)
    assert "benchbox_tuning_metadata" in remaining
    _deny_object_types(monkeypatch)

    _SharedSchemaAdapter(storage).create_connection().close()

    assert _tables(storage) == remaining


def test_a_shared_schema_with_a_partial_load_is_kept_when_object_types_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "server"
    _interrupted_load(storage, monkeypatch)
    _sql(storage, "INSERT INTO orders VALUES (7)")
    _deny_object_types(monkeypatch)

    with pytest.raises(RuntimeError, match="catalog access denied.*will not drop a database it could not inspect"):
        _SharedSchemaAdapter(storage).create_connection()

    assert _sql(storage, "SELECT id FROM orders") == [(7,)]


def test_a_database_with_only_bookkeeping_tables_is_not_dropped_when_object_types_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "server"
    _interrupted_load(storage, monkeypatch)
    _sql(
        storage,
        "DROP TABLE orders",
        "DROP TABLE IF EXISTS benchbox_tuning_metadata",
        TUNING_RECORDS_DDL,
        "CREATE VIEW orders AS SELECT 7 AS id",
    )
    _deny_object_types(monkeypatch)
    adapter = _ServerAdapter(storage)

    with pytest.raises(RuntimeError, match="catalog access denied"):
        adapter.create_connection()

    assert adapter.drop_calls == []
    assert _sql(storage, "SELECT id FROM orders") == [(7,)]


def test_force_replaces_a_partial_load_when_object_types_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "server"
    _interrupted_load(storage, monkeypatch)
    _deny_object_types(monkeypatch)
    adapter = _ServerAdapter(storage, force_recreate=True)

    adapter.create_connection().close()

    assert len(adapter.drop_calls) == 1


@pytest.mark.parametrize(("other_tables", "reused"), [((), True), (("store_sales",), False)])
def test_an_older_tuned_schema_is_reused_only_if_no_other_table_shares_it(
    tmp_path: Path, other_tables: tuple[str, ...], reused: bool
) -> None:
    storage = tmp_path / "server"
    adapter = _SharedSchemaAdapter(storage, tuning_enabled=True)
    adapter.unified_tuning_configuration = UnifiedTuningConfiguration()
    adapter.benchmark_instance = SimpleNamespace(name="tiny", scale_factor=1.0, get_schema=lambda: {"orders": {}})
    _sql(storage, *(f"CREATE TABLE {table} (id INTEGER)" for table in ("orders", *other_tables)))
    with closing(sqlite3.connect(storage)) as connection:
        assert adapter.save_tuning_metadata(connection) is True
        connection.execute("DELETE FROM benchbox_tuning_metadata WHERE tuning_type = 'tuned_table'")
        connection.commit()
        assert not adapter._validate_database_tunings().is_valid
        connection.execute(
            "UPDATE benchbox_tuning_metadata SET column_order = "
            "CASE WHEN tuning_type = 'schema_version' THEN CAST(configuration_hash AS INTEGER) ELSE 0 END"
        )
        connection.commit()
        assert adapter._validate_database_tunings().is_valid is reused
        connection.execute("DELETE FROM benchbox_tuning_metadata WHERE tuning_type <> 'run_kind'")
        connection.commit()
        assert not adapter._validate_database_tunings().is_valid


def _reused(
    storage: Path,
    table: str,
    *,
    tuned: bool,
    force: bool = False,
    marked: bool = True,
    adapter_class: type[_ServerAdapter] = _SharedSchemaAdapter,
) -> bool:
    adapter = adapter_class(storage, tuning_enabled=tuned, force_recreate=force)
    adapter.unified_tuning_configuration = UnifiedTuningConfiguration() if tuned else build_baseline_unified_config()
    adapter.benchmark_instance = SimpleNamespace(
        name=table, _name=table, scale_factor=1.0, get_schema=lambda: {table: {}}
    )
    with closing(adapter.create_connection()) as connection:
        if not adapter.database_was_reused:
            if marked:
                adapter.write_database_marker(connection)
            connection.execute(f"CREATE TABLE IF NOT EXISTS {table} (id INTEGER)")
            connection.execute(f"INSERT INTO {table} VALUES (1)")
            connection.commit()
            if tuned:
                assert adapter.save_tuning_metadata(connection) is True
    return adapter.database_was_reused


def test_reset_keeps_the_other_benchmarks_column_settings(tmp_path: Path) -> None:
    storage = tmp_path / "server"
    adapter = _SharedSchemaAdapter(storage, tuning_enabled=True)
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"orders": {}})
    _sql(storage, "CREATE TABLE orders (id INTEGER)", "CREATE TABLE store_sales (id INTEGER)")
    config = UnifiedTuningConfiguration()
    config.table_tunings["orders"] = TableTuning(table_name="orders", sorting=[TuningColumn("id", "INTEGER", 1)])
    with closing(sqlite3.connect(storage)) as connection:
        assert TuningMetadataManager(adapter, connection=connection).save_unified_tunings(config)
        adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"store_sales": {}})
        adapter.reset_database_in_place()
        adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"orders": {}})
        manager = TuningMetadataManager(adapter, connection=connection)
        assert manager.validate_unified_tunings(config).is_valid
        assert manager.load_tunings().table_tunings["orders"].sorting[0].name == "id"


def test_two_benchmarks_in_one_schema_never_reuse_tables_tuned_another_way(tmp_path: Path) -> None:
    storage = tmp_path / "server"

    runs = [
        ("orders", True, False),
        ("orders", True, True),
        ("store_sales", False, False),
        ("store_sales", False, True),
        ("orders", False, False),
        ("orders", True, False),
        ("store_sales", False, True),
        ("orders", False, False),
        ("store_sales", True, False),
        ("orders", True, False),
        ("orders", True, True),
        ("store_sales", True, True),
        ("store_sales", False, False),
    ]

    assert [_reused(storage, table, tuned=tuned) for table, tuned, _ in runs] == [reused for *_, reused in runs]


@pytest.mark.parametrize("marks_run_first", [True, False])
def test_loading_beside_an_older_tuned_benchmark_keeps_that_one_from_untuned_reuse(
    tmp_path: Path, marks_run_first: bool
) -> None:
    storage = tmp_path / "server"
    _sql(storage, "CREATE TABLE ledger (id INTEGER)")
    assert _reused(storage, "orders", tuned=True, marked=False) is False
    _sql(
        storage,
        "DELETE FROM benchbox_tuning_metadata WHERE tuning_type = 'tuned_table'",
        "UPDATE benchbox_tuning_metadata SET column_order = CASE WHEN tuning_type = 'schema_version' THEN 3 ELSE 0 END",
    )

    adapter = _SharedSchemaAdapter(storage, tuning_enabled=True)
    adapter.unified_tuning_configuration = UnifiedTuningConfiguration()
    adapter.benchmark_instance = SimpleNamespace(name="web", scale_factor=1.0, get_schema=lambda: {"hits": {}})
    with closing(sqlite3.connect(storage)) as connection:
        connection.execute("CREATE TABLE hits (id INTEGER)")
        if marks_run_first:
            assert adapter.ensure_tuned_run_marker(connection) is True
        assert adapter.save_tuning_metadata(connection) is True
        connection.commit()

    assert _reused(storage, "hits", tuned=True) is True
    with pytest.raises(RuntimeError, match="no BenchBox marker"):
        _reused(storage, "orders", tuned=False)


@pytest.mark.parametrize(
    ("adapter_class", "other_tables", "marked"),
    [
        (_SharedSchemaAdapter, ("ledger",), False),
        (_SharedSchemaAdapter, (), False),
        (_SharedSchemaAdapter, (), True),
        (_ServerAdapter, (), True),
    ],
)
def test_records_of_tables_removed_by_hand_do_not_describe_their_replacements(
    tmp_path: Path, adapter_class: type[_ServerAdapter], other_tables: tuple[str, ...], marked: bool
) -> None:
    storage = tmp_path / "server"
    _sql(storage, *(f"CREATE TABLE {table} (id INTEGER)" for table in other_tables), "SELECT 1")

    def reused(*, tuned: bool) -> bool:
        return _reused(storage, "orders", tuned=tuned, marked=marked, adapter_class=adapter_class)

    assert reused(tuned=True) is False
    _sql(storage, "DROP TABLE orders")

    assert reused(tuned=False) is False
    assert reused(tuned=False) is True
    if marked:
        assert reused(tuned=True) is False
    else:
        with pytest.raises(RuntimeError, match="no BenchBox marker"):
            reused(tuned=True)


def test_a_benchmark_beside_a_users_table_can_change_from_tuned_to_untuned_and_back(tmp_path: Path) -> None:
    storage = tmp_path / "server"
    _sql(storage, "CREATE TABLE ledger (id INTEGER)")

    assert _reused(storage, "orders", tuned=True, marked=False) is False
    for tuned in (False, True):
        assert _reused(storage, "orders", tuned=tuned, force=True, marked=False) is False
        assert _reused(storage, "orders", tuned=tuned) is True
    with pytest.raises(RuntimeError, match="ledger|no BenchBox marker"):
        _reused(storage, "orders", tuned=False)


@pytest.mark.parametrize("other_tables", [(), ("ledger",)])
def test_a_forced_reset_marks_only_a_schema_without_other_tables(tmp_path: Path, other_tables: tuple[str, ...]) -> None:
    storage = tmp_path / "server"
    _user_tables(storage)
    for name in other_tables:
        _sql(storage, f"CREATE TABLE {name} (id INTEGER)")

    _load(_SharedSchemaAdapter(storage, force_recreate=True))

    assert ("benchbox_database_marker" in _tables(storage)) is (not other_tables)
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


def test_an_interrupted_schema_preserves_ambiguous_tables(tmp_path: Path) -> None:
    storage = tmp_path / "server"
    adapter = _ServerAdapter(storage)

    def interrupt(benchmark: Any, connection: sqlite3.Connection) -> float:
        connection.execute("CREATE TABLE orders (id INTEGER)")
        raise KeyboardInterrupt

    adapter.create_schema = interrupt
    with pytest.raises(KeyboardInterrupt):
        adapter.open_loaded_database(adapter.benchmark_instance)

    next_run = _ServerAdapter(storage)
    with pytest.raises(RuntimeError, match="no BenchBox marker"):
        next_run.create_connection()
    assert next_run.drop_calls == []
    assert _tables(storage) == {"orders"}


def test_force_replaces_a_database_without_a_marker(tmp_path: Path) -> None:
    storage = tmp_path / "server"
    _user_tables(storage)
    adapter = _ServerAdapter(storage, force_recreate=True)

    adapter.create_connection().close()

    assert len(adapter.drop_calls) == 1


def test_a_tuning_table_does_not_make_a_users_database_replaceable(tmp_path: Path) -> None:
    storage = tmp_path / "server"
    _user_tables(storage)
    _sql(storage, TUNING_RECORDS_DDL)
    adapter = _ServerAdapter(storage)

    with pytest.raises(RuntimeError, match="benchbox_database_marker; benchbox_tuning_metadata does not count"):
        adapter.create_connection()

    assert adapter.drop_calls == []
    assert _sql(storage, "SELECT id FROM orders") == [(7,)]


def test_a_table_created_only_by_the_schema_sql_is_protected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    storage = tmp_path / "server"
    _user_tables(storage)
    adapter = _SharedSchemaAdapter(storage)
    adapter.benchmark_instance = TransactionPrimitives(scale_factor=0.01, output_dir=tmp_path / "data")

    with pytest.raises(RuntimeError, match=r"refusing to replace table\(s\) customer, orders"):
        _load(adapter)

    assert _sql(storage, "SELECT id FROM orders") == [(7,)]


def test_a_platform_that_cannot_store_the_marker_warns_and_then_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    storage = tmp_path / "server"

    def reject(self: TuningMetadataManager, name: str) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(TuningMetadataManager, "create_marker_table", reject)
    with caplog.at_level("WARNING"):
        _interrupted_load(storage, monkeypatch)
    assert "Could not mark this database as made by BenchBox" in caplog.text
    adapter = _ServerAdapter(storage)

    with pytest.raises(RuntimeError, match="no BenchBox marker"):
        adapter.create_connection()

    assert adapter.drop_calls == []


@pytest.mark.parametrize(
    ("existing", "resets_in_place", "holds_tables"),
    [
        (["benchbox_tuning_metadata"], False, False),
        (["benchbox_tuning_metadata"], True, True),
        (["benchbox_tuning_metadata", "benchbox_database_marker"], False, True),
        (["benchbox_tuning_metadata", "users_table"], False, True),
    ],
)
def test_only_unmarked_bookkeeping_is_kept_and_loaded_into(
    existing: list[str], resets_in_place: bool, holds_tables: bool
) -> None:
    from benchbox.platforms.base.validation import SchemaValidator

    adapter = _ExistingTablesAdapter(existing, ["orders"])
    adapter.resets_tables_in_place = resets_in_place

    assert SchemaValidator(adapter, {}).validate(MagicMock()).holds_tables is holds_tables


def test_a_tuned_load_that_stopped_before_its_first_table_loads_again(tmp_path: Path) -> None:
    storage = tmp_path / "server"

    def reused(*, marked: bool) -> bool:
        return _reused(storage, "orders", tuned=True, marked=marked, adapter_class=_ServerAdapter)

    assert reused(marked=False) is False
    _sql(storage, "DROP TABLE orders")

    assert reused(marked=True) is False
    assert reused(marked=True) is True


def _orders_adapter(storage: Path, *, tuned: bool) -> _ServerAdapter:
    adapter = _ServerAdapter(storage, tuning_enabled=tuned)
    adapter.unified_tuning_configuration = UnifiedTuningConfiguration() if tuned else build_baseline_unified_config()
    adapter.benchmark_instance = SimpleNamespace(
        name="orders", _name="orders", scale_factor=1.0, get_schema=lambda: {"orders": {}}
    )
    return adapter


def _is_reused(storage: Path, *, tuned: bool) -> bool:
    adapter = _orders_adapter(storage, tuned=tuned)
    adapter.create_connection().close()
    return adapter.database_was_reused


def _open_loaded(storage: Path, *, tuned: bool, stop: bool = False, unlisted: tuple[str, ...] = ()) -> None:
    adapter = _orders_adapter(storage, tuned=tuned)
    adapter.unlisted_objects_in_database = lambda connection: list(unlisted)

    def create_schema(benchmark: Any, connection: sqlite3.Connection) -> float:
        if stop:
            raise KeyboardInterrupt
        connection.execute("CREATE TABLE orders (id INTEGER)")
        return 0.0

    def load_data(benchmark: Any, connection: sqlite3.Connection, data_dir: Path) -> tuple[Any, ...]:
        connection.execute("INSERT INTO orders VALUES (1)")
        connection.commit()
        return {"orders": 1}, 0.0, None

    adapter.create_schema = create_schema
    adapter.load_data = load_data
    adapter.open_loaded_database(adapter.benchmark_instance).close()


def test_a_tuned_load_stopped_before_its_first_table_can_be_retried(tmp_path: Path) -> None:
    storage = tmp_path / "server"
    with pytest.raises(KeyboardInterrupt):
        _open_loaded(storage, tuned=True, stop=True)
    assert _tables(storage) == {"benchbox_tuning_metadata"}

    _open_loaded(storage, tuned=True)

    assert _is_reused(storage, tuned=True)


def test_records_of_removed_tuned_tables_do_not_describe_an_untuned_reload(tmp_path: Path) -> None:
    storage = tmp_path / "server"
    _open_loaded(storage, tuned=True)
    _sql(storage, "DROP TABLE orders")
    _sql(storage, "DROP TABLE benchbox_database_marker")

    _open_loaded(storage, tuned=False)

    assert _is_reused(storage, tuned=False)
    assert not _is_reused(storage, tuned=True)


@pytest.mark.parametrize(("force", "listings"), [(True, 0), (False, 1)])
def test_only_an_unforced_overwrite_lists_the_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, force: bool, listings: int
) -> None:
    adapter = _ServerAdapter(tmp_path / "server", force_recreate=force)
    calls: list[Any] = []
    monkeypatch.setattr(adapter, "_get_existing_tables", lambda connection: calls.append(connection) or [])

    with nullcontext() if force else pytest.raises(RuntimeError, match="orders"):
        adapter.require_ownership_to_overwrite(MagicMock(), ["orders"])

    assert len(calls) == listings


@pytest.mark.parametrize("tuned", [True, False])
def test_a_load_stops_when_leftover_records_sit_beside_other_objects(tmp_path: Path, tuned: bool) -> None:
    storage = tmp_path / "server"
    with pytest.raises(KeyboardInterrupt):
        _open_loaded(storage, tuned=True, stop=True)

    with pytest.raises(RuntimeError, match=r"benchbox_tuning_metadata.*view sales.*Nothing was changed"):
        _open_loaded(storage, tuned=tuned, unlisted=("view sales",))

    assert _tables(storage) == {"benchbox_tuning_metadata"}


def test_doris_gets_a_table_definition_it_accepts() -> None:
    statement = TuningMetadataManager(SimpleNamespace(platform_name="Apache Doris"))._get_create_table_sql()

    assert "created_at DATETIME NOT NULL" in statement
    assert "DISTRIBUTED BY HASH (table_name)" in statement
    assert "'replication_num'='1'" in statement


@pytest.mark.parametrize("platform", ["Trino", "Presto", "PostgreSQL", "Snowflake"])
def test_the_marker_needs_no_not_null_support(platform: str) -> None:
    assert "NOT NULL" not in _marker_statement(platform)


def test_clickhouse_accepts_the_marker_table() -> None:
    session = pytest.importorskip("chdb.session").Session()

    session.query("CREATE DATABASE bench")
    session.query("USE bench")
    session.query(_marker_statement("ClickHouse Server"))

    assert "benchbox_database_marker" in str(session.query("SHOW TABLES"))


def _marker_statement(platform: str) -> str:
    statements: list[str] = []
    adapter = SimpleNamespace(
        platform_name=platform, execute_query=lambda connection, sql, query_id: statements.append(sql) or {}
    )
    TuningMetadataManager(adapter, connection=MagicMock()).create_marker_table("benchbox_database_marker")
    return statements[0]


def test_the_refusal_names_the_schema_on_a_platform_without_databases() -> None:
    adapter = _ServerAdapter(Path("unused"))
    adapter.database = None
    adapter.schema = "tpch_sf1"

    assert adapter._server_database_name(schema=None) == "tpch_sf1"


def _marks(adapter: _ServerAdapter, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    steps: list[str] = []
    monkeypatch.setattr(adapter, "_create_database_container", lambda connection: steps.append("container"))
    monkeypatch.setattr(TuningMetadataManager, "create_marker_table", lambda self, name, schema: steps.append("marker"))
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


def test_every_platform_is_guarded_or_listed_with_the_reason_it_is_not() -> None:
    adapters = set()
    for module in pkgutil.walk_packages(benchbox.platforms.__path__, "benchbox.platforms."):
        try:
            members = vars(importlib.import_module(module.name)).values()
        except ImportError:
            continue
        adapters |= {c for c in members if inspect.isclass(c) and issubclass(c, PlatformAdapter)}
    unguarded = {
        adapter.__name__
        for adapter in adapters - {PlatformAdapter}
        if not (adapter.marks_server_database or adapter.guards_unmarked_tables or adapter.database_marker_write_sql)
    }

    assert unguarded == NEVER_REPLACES_NATIVE_TABLES


class _NestedSchemaAdapter(_ServerAdapter):
    def create_schema(self, benchmark: Any, connection: sqlite3.Connection) -> float:
        return super().create_schema(benchmark, connection)


@pytest.mark.parametrize("primitives", [TransactionPrimitives, WritePrimitives])
@pytest.mark.parametrize("unrelated", [(), ("ledger",)], ids=["new database", "holds another table"])
def test_a_schema_built_in_two_steps_warns_only_about_other_tables(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, primitives: type, unrelated: tuple[str, ...]
) -> None:
    storage = tmp_path / "server"
    _sql(storage, *(f"CREATE TABLE {name} (id INTEGER)" for name in unrelated), "SELECT 1")
    adapter = _NestedSchemaAdapter(storage)
    adapter.benchmark_instance = primitives(scale_factor=0.01, output_dir=tmp_path / "data")

    with closing(sqlite3.connect(storage)) as connection, caplog.at_level("WARNING"):
        adapter.create_schema(adapter.benchmark_instance, connection)
        connection.commit()

    assert "benchbox_staging_manifest_v3" in _tables(storage)
    assert (DATABASE_MARKER in _tables(storage)) is not bool(unrelated)
    assert ("Could not mark this database" in caplog.text) is bool(unrelated)
