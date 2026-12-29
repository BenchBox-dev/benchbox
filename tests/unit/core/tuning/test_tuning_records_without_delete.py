from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from benchbox.core.tuning.interface import TableTuning, TuningColumn, UnifiedTuningConfiguration
from benchbox.core.tuning.metadata import TuningMetadataManager
from benchbox.platforms.sqlite import SQLiteAdapter
from tests.utilities.tuning_life_cycle import assert_tuning_life_cycle

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.fixture
def connection() -> Iterator[sqlite3.Connection]:
    def refuse_delete(action: int, *_details: Any) -> int:
        return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_DELETE else sqlite3.SQLITE_OK

    with closing(sqlite3.connect(":memory:")) as opened:
        opened.set_authorizer(refuse_delete)
        yield opened


@pytest.fixture
def manager(connection: sqlite3.Connection) -> TuningMetadataManager:
    adapter = SQLiteAdapter(database_path=":memory:")
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"orders": {}})
    return TuningMetadataManager(adapter, connection=connection)


def _age_records(connection: sqlite3.Connection) -> None:
    connection.execute("UPDATE benchbox_tuning_metadata SET created_at = '2026-01-01 00:00:00'")


def test_a_saved_tuned_run_is_recognised_although_its_first_record_remains(
    manager: TuningMetadataManager, connection: sqlite3.Connection
) -> None:
    settings = UnifiedTuningConfiguration()
    with pytest.raises(sqlite3.DatabaseError):
        manager.create_metadata_table()
        connection.execute("DELETE FROM benchbox_tuning_metadata")

    assert manager.write_tuned_run_marker() is True
    assert manager.validate_unified_tunings(settings).is_valid is False
    assert manager.save_unified_tunings(settings) is True

    assert manager.validate_unified_tunings(settings).errors == []


def test_a_later_interrupted_tuned_run_is_not_mistaken_for_the_saved_one(
    manager: TuningMetadataManager, connection: sqlite3.Connection
) -> None:
    settings = UnifiedTuningConfiguration()
    manager.write_tuned_run_marker()
    manager.save_unified_tunings(settings)
    _age_records(connection)

    assert manager.write_tuned_run_marker() is True

    assert manager.validate_unified_tunings(settings).is_valid is False


def test_the_latest_saved_settings_count(manager: TuningMetadataManager, connection: sqlite3.Connection) -> None:
    first, second = UnifiedTuningConfiguration(), UnifiedTuningConfiguration()
    second.primary_keys.enabled = not first.primary_keys.enabled
    manager.save_unified_tunings(first)
    _age_records(connection)
    manager.save_unified_tunings(second)

    assert manager._tuned_tables() == {"orders": manager._settings_fingerprint(second)}


def _sorted_settings(table: str, column: str, *, keys: bool = False) -> UnifiedTuningConfiguration:
    settings = UnifiedTuningConfiguration()
    settings.primary_keys.enabled = keys
    settings.table_tunings[table] = TableTuning(table_name=table, sorting=[TuningColumn(column, "INTEGER", 1)])
    return settings


@pytest.mark.parametrize("partial", [False, True])
def test_column_validation_rejects_incomplete_saved_columns(manager, connection, partial):
    connection.set_authorizer(None)
    settings = _sorted_settings("orders", "price")
    settings.table_tunings["orders"].sorting.append(TuningColumn(name="quantity", type="INT", order=2))
    assert manager.save_unified_tunings(settings)
    expected = _sorted_settings("orders", "price") if partial else UnifiedTuningConfiguration()
    connection.execute(
        "DELETE FROM benchbox_tuning_metadata WHERE configuration_hash = 'g:1' AND (? OR column_name = 'quantity')",
        (not partial,),
    )
    assert not manager.validate_tunings(manager._as_benchmark_tunings(expected)).is_valid
    assert not manager.validate_unified_tunings(expected).is_valid


def test_disjoint_generations_do_not_prove_empty_settings(manager):
    assert manager.save_unified_tunings(_sorted_settings("orders", "price"))
    manager.platform_adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"sales": {}})
    assert not manager.validate_tunings(manager._as_benchmark_tunings(UnifiedTuningConfiguration())).is_valid
    assert not manager.tuned_records_apply_to_this_benchmark()


@pytest.mark.parametrize("ambiguous", [False, True])
def test_legacy_refusal_cannot_borrow_complete_sections(manager, connection, ambiguous):
    settings = _sorted_settings("orders", "price")
    metadata = manager._build_section_marker_records(settings, "sqlite", datetime.now())
    metadata.extend(manager._build_tuned_run_records("tuned", datetime.now(), 0))
    if ambiguous:
        metadata.extend(manager._build_tuned_run_records(manager._settings_fingerprint(settings), datetime.now(), 0))
    assert manager.create_metadata_table()
    manager._batch_insert_records(metadata)
    assert not manager.validate_tunings(manager._as_benchmark_tunings(UnifiedTuningConfiguration())).is_valid


def test_column_names_do_not_establish_ownership_of_an_unscoped_generation(manager, connection):
    connection.set_authorizer(None)
    manager.platform_adapter.benchmark_instance = None
    settings = _sorted_settings("orders", "price")
    assert manager.save_unified_tunings(settings)
    assert manager.validate_unified_tunings(settings).is_valid
    for sql in manager.forget_tunings_statements("benchbox_tuning_metadata", {"sales"}, {"orders"}):
        connection.execute(sql)
    assert not manager.validate_unified_tunings(settings).is_valid
    manager.platform_adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"sales": {}})
    assert not manager.validate_unified_tunings(settings).is_valid
    assert manager.tuned_records_apply_to_this_benchmark()


def test_legacy_unscoped_attempt_cannot_borrow_an_earlier_completion(manager):
    manager.platform_adapter.benchmark_instance = None
    settings = _sorted_settings("orders", "price")
    assert manager.create_metadata_table()
    manager._save_column_tunings(manager._as_benchmark_tunings(settings), "legacy")
    manager._batch_insert_records(manager._build_section_marker_records(settings, "sqlite", datetime.now()))
    writer = manager._build_tuned_run_records("tuned", datetime.now(), 0)[0]
    manager._batch_insert_records([writer])
    assert manager.validate_unified_tunings(settings).is_valid
    manager._batch_insert_records([writer])
    assert not manager.validate_unified_tunings(settings).is_valid
    assert not manager.validate_tunings(manager._as_benchmark_tunings(settings)).is_valid


def test_validation_cannot_combine_two_different_saves(manager, connection, monkeypatch):
    previous = _sorted_settings("orders", "price")
    current = _sorted_settings("orders", "price")
    current.unique_constraints.enabled = not previous.unique_constraints.enabled
    assert manager.save_unified_tunings(previous)
    writer = TuningMetadataManager(SQLiteAdapter(database_path=":memory:"), connection=connection)
    writer.platform_adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"orders": {}, "sales": {}})
    connection.execute(
        "CREATE TRIGGER interrupt_completion BEFORE INSERT ON benchbox_tuning_metadata "
        "WHEN NEW.tuning_type = 'tuned_table' AND NEW.column_name = 'sales' AND NEW.configuration_hash <> 'tuned' "
        "BEGIN SELECT RAISE(IGNORE); END"
    )
    read = manager._snapshot_records

    def start_next_save():
        rows = read()
        assert writer.save_unified_tunings(current)
        return rows

    with monkeypatch.context() as patch:
        patch.setattr(manager, "_snapshot_records", start_next_save)
        result = manager.validate_unified_tunings(current)
        assert result.drifted_sections == {manager._CONSTRAINTS_SECTION}
        assert not result.is_valid
    assert not manager.validate_unified_tunings(current).is_valid


@pytest.mark.parametrize("when", ["during", "after"])
@pytest.mark.parametrize("prior", [False, True])
def test_later_legacy_refusal_invalidates_numbered_completion(manager, when, prior):
    settings = _sorted_settings("orders", "price")
    assert manager.create_metadata_table()
    refusal = manager._build_tuned_run_records("tuned", datetime(2026, 1, 1), 0)
    if prior:
        manager._batch_insert_records(refusal)
    assert manager.write_tuned_run_marker()
    if when == "during":
        manager._batch_insert_records(refusal)
    assert manager.save_unified_tunings(settings)
    if when == "after":
        assert manager.validate_unified_tunings(settings).is_valid
        manager._batch_insert_records(refusal)
    assert not manager.validate_unified_tunings(settings).is_valid
    assert not manager.validate_tunings(manager._as_benchmark_tunings(settings)).is_valid


def test_superseded_legacy_markers_do_not_poison_new_settings(manager):
    settings = _sorted_settings("orders", "price")
    assert manager.create_metadata_table()
    for _ in range(2):
        manager._batch_insert_records(manager._build_tuned_run_records("tuned", datetime.now(), 0))
    assert not manager.validate_unified_tunings(settings).is_valid
    assert manager.save_unified_tunings(settings)
    assert manager.validate_unified_tunings(settings).is_valid
    assert manager.validate_tunings(manager._as_benchmark_tunings(settings)).is_valid


@pytest.mark.parametrize("with_current", [False, True])
def test_scoped_clear_cannot_remove_legacy_evidence_without_table_names(manager, connection, with_current):
    connection.set_authorizer(None)
    orders = _sorted_settings("orders", "price")
    assert manager.create_metadata_table()
    manager._save_column_tunings(manager._as_benchmark_tunings(orders), "legacy")
    manager._batch_insert_records(manager._build_section_marker_records(orders, "sqlite", datetime.now()))
    manager.platform_adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"sales": {}})
    if with_current:
        assert manager.save_unified_tunings(_sorted_settings("sales", "id"))
    assert not manager.clear_tunings()
    assert connection.execute(
        "SELECT column_name FROM benchbox_tuning_metadata WHERE table_name = 'orders'"
    ).fetchall() == [("price",)]


@pytest.mark.parametrize("with_columns", [False, True])
def test_scope_free_snapshot_cannot_certify_replaced_tables(manager, connection, with_columns):
    connection.set_authorizer(None)
    adapter = manager.platform_adapter
    sales = _sorted_settings("sales", "id")
    adapter.benchmark_instance = None
    settings = _sorted_settings("orders", "price") if with_columns else UnifiedTuningConfiguration()
    assert manager.save_unified_tunings(settings)
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"sales": {}})
    assert manager.save_unified_tunings(sales)
    for sql in manager.forget_tunings_statements("benchbox_tuning_metadata", {"orders"}, {"sales"}):
        connection.execute(sql)
    adapter.benchmark_instance = None
    assert not manager.validate_unified_tunings(settings).is_valid
    assert manager.has_tuned_run_marker()
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"sales": {}})
    assert manager.validate_unified_tunings(sales).is_valid
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"orders": {}})
    assert not manager.validate_unified_tunings(settings).is_valid
    assert manager.save_unified_tunings(settings)
    assert manager.validate_unified_tunings(settings).is_valid


@pytest.mark.parametrize("completed", [False, True])
def test_reset_cannot_restore_a_snapshot_older_than_an_unscoped_attempt(manager, connection, completed):
    connection.set_authorizer(None)
    adapter = manager.platform_adapter
    sales = _sorted_settings("sales", "id")
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"sales": {}})
    assert manager.save_unified_tunings(sales)
    adapter.benchmark_instance = None
    assert manager.write_tuned_run_marker()
    if completed:
        assert manager.save_unified_tunings(UnifiedTuningConfiguration())
    for sql in manager.forget_tunings_statements("benchbox_tuning_metadata", {"orders"}, {"sales"}):
        connection.execute(sql)
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"sales": {}})
    fresh = TuningMetadataManager(adapter, connection=connection)
    assert not fresh.validate_unified_tunings(sales).is_valid
    assert fresh.save_unified_tunings(sales)
    assert fresh.validate_unified_tunings(sales).is_valid


@pytest.mark.parametrize("operation", ["reset", "clear"])
@pytest.mark.parametrize("kept", ["writer", "section", "column", "partial_scope"])
def test_scoped_removal_cannot_revive_an_older_generation(manager, connection, operation, kept):
    connection.set_authorizer(None)
    adapter = manager.platform_adapter
    sales = _sorted_settings("sales", "id")
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"sales": {}})
    assert manager.save_unified_tunings(sales)
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"orders": {}, "sales": {}})
    assert manager.save_unified_tunings(sales)
    evidence = {
        "writer": "column_order = 2 AND tuning_type = 'run_kind'",
        "section": "column_order = -2",
        "column": "configuration_hash = 'g:2'",
        "partial_scope": "tuning_type <> 'tuned_table' OR column_name <> 'sales'",
    }
    connection.execute(
        "DELETE FROM benchbox_tuning_metadata WHERE (configuration_hash = 'g:2' OR ABS(column_order) = 2) "
        f"AND NOT ({evidence[kept]})"
    )
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"orders": {}})
    if operation == "clear":
        assert not manager.clear_tunings()
    else:
        for sql in manager.forget_tunings_statements("benchbox_tuning_metadata", {"orders"}, {"sales"}):
            connection.execute(sql)
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"sales": {}})
    assert not manager.validate_unified_tunings(sales).is_valid
    assert not manager.validate_tunings(manager._as_benchmark_tunings(sales)).is_valid


def test_scoped_reset_does_not_retire_table_named_like_refresh_marker(manager, connection):
    connection.set_authorizer(None)
    adapter = manager.platform_adapter
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"refresh_state": {}})
    settings = _sorted_settings("refresh_state", "id")
    assert manager.save_unified_tunings(settings)
    assert manager.write_load_layout("parts=3")
    for sql in manager.forget_tunings_statements("benchbox_tuning_metadata", {"orders"}, {"refresh_state", "sales"}):
        connection.execute(sql)
    fresh = TuningMetadataManager(adapter, connection=connection)
    assert fresh.has_tuned_run_marker()
    assert fresh.tuned_records_apply_to_this_benchmark()
    assert fresh.validate_unified_tunings(settings).is_valid
    assert fresh.loaded_layouts() == {"parts=3"}
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"sales": {}})
    assert fresh.loaded_layouts() == {fresh.UNRECORDED_LOAD_LAYOUT}


@pytest.mark.parametrize("operation", ["loss", "reset", "clear"])
def test_shared_snapshot_distinguishes_lost_tables_from_retired_tables(manager, connection, operation):
    connection.set_authorizer(None)
    adapter = manager.platform_adapter
    orders = adapter.benchmark_instance
    previous = UnifiedTuningConfiguration()
    assert manager.save_unified_tunings(previous)
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"orders": {}, "sales": {}})
    current = _sorted_settings("sales", "id")
    assert manager.save_unified_tunings(current)
    adapter.benchmark_instance = orders
    if operation == "loss":
        connection.execute(
            "DELETE FROM benchbox_tuning_metadata WHERE tuning_type = 'tuned_table' "
            "AND column_order = 2 AND column_name = 'orders'"
        )
    elif operation == "reset":
        for sql in manager.forget_tunings_statements("benchbox_tuning_metadata", {"orders"}, {"sales"}):
            connection.execute(sql)
    else:
        assert manager.clear_tunings()
    assert not manager.validate_unified_tunings(previous).is_valid
    assert not manager.validate_tunings(manager._as_benchmark_tunings(previous)).is_valid
    adapter.benchmark_instance = None
    assert not manager.validate_unified_tunings(current).is_valid
    assert not manager.validate_tunings(manager._as_benchmark_tunings(current)).is_valid
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"sales": {}})
    assert manager.validate_unified_tunings(current).is_valid is (operation != "loss")


@pytest.mark.parametrize("operation", ["clear", "reset"])
def test_scoped_removal_keeps_a_legacy_snapshot(manager, connection, operation):
    connection.set_authorizer(None)
    orders = _sorted_settings("orders", "price")
    assert manager.create_metadata_table()
    manager._save_column_tunings(manager._as_benchmark_tunings(orders), "legacy")
    manager._batch_insert_records(manager._build_section_marker_records(orders, "sqlite", datetime.now()))
    manager._batch_insert_records(manager._build_tuned_run_records("tuned", datetime.now(), 0)[:1])
    manager._batch_insert_records(
        manager._build_tuned_run_records(manager._settings_fingerprint(orders), datetime.now(), 0)
    )
    manager.platform_adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"sales": {}})
    sales = _sorted_settings("sales", "id")
    assert manager.save_unified_tunings(sales)
    if operation == "clear":
        assert not manager.clear_tunings()
    else:
        for sql in manager.forget_tunings_statements("benchbox_tuning_metadata", {"sales"}, {"orders"}):
            connection.execute(sql)
        assert not manager.validate_unified_tunings(sales).is_valid
    manager.platform_adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"orders": {}})
    assert manager.validate_unified_tunings(orders).is_valid


def test_partial_completion_cannot_certify_an_earlier_table_in_the_same_batch(manager, connection, monkeypatch):
    adapter = manager.platform_adapter
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"orders": {}, "sales": {}})
    settings = _sorted_settings("orders", "price")
    insert = manager._batch_insert_records

    def interrupt_completion(records):
        if records[0].tuning_type == "tuned_table" and records[0].configuration_hash != "tuned":
            insert(records[:1])
            raise KeyboardInterrupt
        insert(records)

    monkeypatch.setattr(manager, "_batch_insert_records", interrupt_completion)
    with pytest.raises(KeyboardInterrupt):
        manager.save_unified_tunings(settings)
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"orders": {}})
    fresh = TuningMetadataManager(adapter, connection=connection)
    assert not fresh.validate_tunings(fresh._as_benchmark_tunings(settings)).is_valid
    assert not fresh.validate_unified_tunings(settings).is_valid
    assert fresh.save_unified_tunings(settings)
    assert fresh.validate_unified_tunings(settings).is_valid


@pytest.mark.parametrize("missing", ["completion", "table_records", "all_markers"])
def test_empty_expectations_cannot_hide_an_incomplete_generation(manager, connection, missing):
    connection.set_authorizer(None)
    assert manager.save_unified_tunings(_sorted_settings("orders", "price"))
    if missing == "completion":
        connection.execute(
            "DELETE FROM benchbox_tuning_metadata WHERE tuning_type = 'tuned_table' AND configuration_hash <> 'tuned'"
        )
    elif missing == "table_records":
        connection.execute("DELETE FROM benchbox_tuning_metadata WHERE tuning_type = 'tuned_table'")
    else:
        connection.execute("DELETE FROM benchbox_tuning_metadata WHERE table_name = '__benchbox_tuning_sections__'")
    expected = UnifiedTuningConfiguration()
    assert not manager.validate_tunings(manager._as_benchmark_tunings(expected)).is_valid
    assert not manager.validate_unified_tunings(expected).is_valid


@pytest.mark.parametrize("kept", ["column", "section", "writer", "tables"])
def test_later_orphans_cannot_fall_back_to_earlier_completion(manager, connection, kept):
    connection.set_authorizer(None)
    settings = _sorted_settings("orders", "price")
    assert manager.save_unified_tunings(settings)
    assert manager.save_unified_tunings(settings)
    evidence = {
        "column": "configuration_hash = 'g:2'",
        "section": "column_order = -2",
        "writer": "column_order = 2 AND tuning_type = 'run_kind'",
        "tables": "column_order = 2 AND tuning_type = 'tuned_table'",
    }
    connection.execute(
        "DELETE FROM benchbox_tuning_metadata WHERE (configuration_hash = 'g:2' OR ABS(column_order) = 2) "
        f"AND NOT ({evidence[kept]})"
    )
    assert not manager.validate_tunings(manager._as_benchmark_tunings(settings)).is_valid
    assert not manager.validate_unified_tunings(settings).is_valid


@pytest.mark.parametrize("marker", ["run_kind", "constraints_hash", "schema_version"])
def test_lone_legacy_markers_cannot_prove_empty_column_settings(manager, connection, marker):
    assert manager.create_metadata_table()
    connection.execute(
        "INSERT INTO benchbox_tuning_metadata VALUES ('__benchbox_tuning_sections__', ?, ?, 0, ?, '2026-01-01', 'sqlite')",
        (marker, marker, "2" if marker == "schema_version" else "tuned"),
    )
    settings = UnifiedTuningConfiguration()
    assert not manager.validate_tunings(manager._as_benchmark_tunings(settings)).is_valid
    assert not manager.validate_unified_tunings(settings).is_valid


@pytest.mark.parametrize("kind", ["refresh", "layout"])
def test_truncation_cannot_erase_load_evidence(manager, monkeypatch, kind):
    if kind == "refresh":
        assert manager.write_refresh_marker()
    else:
        assert manager.write_load_layout("parquet")
    monkeypatch.setattr("benchbox.core.tuning.metadata._TRUNCATE_ONLY_PLATFORMS", frozenset({"sqlite"}))
    assert not manager.clear_tunings()
    if kind == "refresh":
        assert manager.has_refresh_marker()
    else:
        assert manager.loaded_layouts() == {"parquet"}


@pytest.mark.parametrize("truncate_only", [False, True])
def test_scoped_clear_preserves_another_benchmarks_snapshot(manager, connection, monkeypatch, truncate_only):
    connection.set_authorizer(None)
    adapter = manager.platform_adapter
    orders = _sorted_settings("orders", "price")
    sales = _sorted_settings("sales", "sale_id")
    assert manager.save_unified_tunings(orders)
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"sales": {}})
    assert manager.save_unified_tunings(sales)
    if truncate_only:
        monkeypatch.setattr("benchbox.core.tuning.metadata._TRUNCATE_ONLY_PLATFORMS", frozenset({"sqlite"}))
    assert manager.clear_tunings() is not truncate_only
    assert manager.validate_unified_tunings(sales).is_valid is truncate_only
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"orders": {}})
    assert manager.validate_unified_tunings(orders).is_valid


@pytest.mark.parametrize("same_generation", [False, True])
def test_an_interrupted_writer_cannot_borrow_another_completion(
    manager: TuningMetadataManager,
    connection: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    same_generation: bool,
) -> None:
    settings = UnifiedTuningConfiguration()
    other = TuningMetadataManager(manager.platform_adapter, connection=connection)
    assert manager.write_tuned_run_marker()
    if same_generation:
        with monkeypatch.context() as patch:
            patch.setattr(other, "_snapshot_records", list)
            assert not other.write_tuned_run_marker()
    else:
        assert not other.write_tuned_run_marker()
        assert not other.save_unified_tunings(settings)
        assert not other.validate_unified_tunings(settings).is_valid
    assert manager.save_unified_tunings(settings) is not same_generation
    assert other.validate_unified_tunings(settings).is_valid is not same_generation


def test_delayed_writer_cannot_claim_a_superseded_generation(
    manager: TuningMetadataManager, connection: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = UnifiedTuningConfiguration()
    assert manager.save_unified_tunings(settings)
    assert manager.save_unified_tunings(settings)
    stale = TuningMetadataManager(manager.platform_adapter, connection=connection)
    monkeypatch.setattr(stale, "_snapshot_records", list)
    assert not stale.write_tuned_run_marker()
    assert manager.validate_unified_tunings(settings).is_valid


def test_completion_cannot_attach_to_a_reused_generation_number(
    manager: TuningMetadataManager, connection: sqlite3.Connection
) -> None:
    connection.set_authorizer(None)
    settings = UnifiedTuningConfiguration()
    assert manager.write_tuned_run_marker()
    connection.execute("DELETE FROM benchbox_tuning_metadata")
    next_writer = TuningMetadataManager(manager.platform_adapter, connection=connection)
    assert next_writer.write_tuned_run_marker()
    assert not manager.save_unified_tunings(settings)
    assert not manager.save_unified_tunings(settings)
    assert not next_writer.validate_unified_tunings(settings).is_valid
    assert next_writer.save_unified_tunings(settings)
    assert next_writer.validate_unified_tunings(settings).is_valid


def test_standalone_save_cannot_complete_a_competing_generation(manager, connection, monkeypatch):
    begin = manager._begin_tuned_generation

    def begin_with_competitor():
        generation, writer = begin()
        connection.execute(
            "INSERT INTO benchbox_tuning_metadata SELECT table_name, tuning_type, 'competitor', "
            "column_order, configuration_hash, created_at, platform FROM benchbox_tuning_metadata "
            "WHERE tuning_type = 'run_kind'"
        )
        return generation, writer

    monkeypatch.setattr(manager, "_begin_tuned_generation", begin_with_competitor)
    assert not manager.save_unified_tunings(_sorted_settings("orders", "price"))
    assert not manager.validate_unified_tunings(_sorted_settings("orders", "price")).is_valid
    assert not connection.execute(
        "SELECT 1 FROM benchbox_tuning_metadata WHERE tuning_type NOT IN ('run_kind', 'tuned_table')"
    ).fetchall()


def test_third_generation_ignores_the_legacy_version_number(
    manager: TuningMetadataManager, connection: sqlite3.Connection
) -> None:
    assert manager.create_metadata_table()
    connection.execute(
        "INSERT INTO benchbox_tuning_metadata VALUES "
        "('__benchbox_tuning_sections__', 'schema_version', 'schema_version', 3, '3', '2026-01-01', 'sqlite')"
    )
    settings = UnifiedTuningConfiguration()
    for _ in range(3):
        assert manager.save_unified_tunings(settings)
    assert manager.validate_unified_tunings(settings).is_valid


@pytest.mark.parametrize("append_only", [True, False])
def test_column_save_replaces_unified_settings(
    manager: TuningMetadataManager, connection: sqlite3.Connection, append_only: bool
) -> None:
    if not append_only:
        connection.set_authorizer(None)
    original = _sorted_settings("orders", "id")
    changed = _sorted_settings("orders", "price")
    assert manager.save_unified_tunings(original)
    assert manager.save_tunings(manager._as_benchmark_tunings(changed))
    assert manager.validate_unified_tunings(changed).is_valid
    assert not manager.validate_unified_tunings(original).is_valid


@pytest.mark.parametrize("remaining", ["legacy", "completed", "pair"])
def test_lone_completed_fingerprint_is_not_settings_evidence(
    manager: TuningMetadataManager, connection: sqlite3.Connection, remaining: str
) -> None:
    connection.set_authorizer(None)
    settings = UnifiedTuningConfiguration()
    assert manager.save_unified_tunings(settings)
    connection.execute("DELETE FROM benchbox_tuning_metadata WHERE tuning_type <> 'tuned_table'")
    if remaining != "pair":
        connection.execute("DELETE FROM benchbox_tuning_metadata WHERE configuration_hash = 'tuned'")
    if remaining == "legacy":
        connection.execute("UPDATE benchbox_tuning_metadata SET column_order = 0")
    assert not manager.validate_tunings(manager._as_benchmark_tunings(settings)).is_valid
    assert not manager.validate_unified_tunings(settings).is_valid


def test_managed_query_mapping_rows_preserve_tuning_and_layout(connection: sqlite3.Connection) -> None:
    def execute_query(_connection, sql, _query_id):
        cursor = connection.execute(sql)
        fields = [field[0] for field in cursor.description or ()]
        rows = [dict(zip(reversed(fields), reversed(row), strict=True)) for row in cursor]
        return {"status": "SUCCESS", "results": rows}

    adapter = SimpleNamespace(
        platform_name="sqlite",
        execute_query=execute_query,
        _current_benchmark=lambda: SimpleNamespace(get_schema=lambda: {"orders": {}}),
    )
    manager = TuningMetadataManager(adapter, connection={"session_id": "s"})
    settings = _sorted_settings("orders", "price")
    assert manager.write_tuned_run_marker()
    assert not manager.validate_unified_tunings(settings).is_valid
    assert manager.save_unified_tunings(settings)
    assert manager.validate_unified_tunings(settings).is_valid
    assert not manager.validate_unified_tunings(_sorted_settings("orders", "id")).is_valid
    assert manager.write_load_layout("sorted")
    assert manager.loaded_layouts() == {"sorted"}
    assert manager.get_metadata_summary()["unique_tables"] == 2


@pytest.mark.parametrize("backdated", [False, True])
@pytest.mark.parametrize("store", ["normal", "append_only", "truncate_only"])
def test_completed_tuning_snapshots_survive_clock_ties_and_interruptions(
    manager: TuningMetadataManager,
    connection: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    backdated: bool,
    store: str,
) -> None:
    if store == "normal":
        connection.set_authorizer(None)
    elif store == "truncate_only":
        monkeypatch.setattr("benchbox.core.tuning.metadata._TRUNCATE_ONLY_PLATFORMS", frozenset({"sqlite"}))

    class Clock(datetime):
        current = datetime(2026, 12, 20)

        @classmethod
        def now(cls):
            return cls.current

    monkeypatch.setattr("benchbox.core.tuning.metadata.datetime", Clock)
    adapter = manager.platform_adapter
    first = _sorted_settings("orders", "order_id")
    changed = _sorted_settings("orders", "customer_id", keys=True)
    unrelated = _sorted_settings("sales", "sale_id")

    def select(table: str) -> TuningMetadataManager:
        adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {table: {}})
        return TuningMetadataManager(adapter, connection=connection)

    sales = select("sales")
    assert sales.save_unified_tunings(unrelated)
    assert sales.write_refresh_marker()

    orders = select("orders")
    assert orders.write_tuned_run_marker()
    assert orders.save_unified_tunings(first)
    assert orders.save_unified_tunings(first)
    assert select("orders").validate_unified_tunings(first).errors == []

    if backdated:
        Clock.current = datetime(2026, 1, 1)
    committed = connection.serialize()
    assert orders.write_tuned_run_marker()

    def interrupt_columns(*_args) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(orders, "_save_column_tunings", interrupt_columns)
        with pytest.raises(KeyboardInterrupt):
            orders.save_unified_tunings(first)
    assert not select("orders").validate_unified_tunings(first).is_valid
    assert not select("orders").save_unified_tunings(changed)

    connection.deserialize(committed)
    orders = select("orders")
    insert = orders._batch_insert_records

    def interrupt_completion(records) -> None:
        if any(record.tuning_type == "tuned_table" and record.configuration_hash != "tuned" for record in records):
            raise KeyboardInterrupt
        insert(records)

    with monkeypatch.context() as patch:
        patch.setattr(orders, "_batch_insert_records", interrupt_completion)
        with pytest.raises(KeyboardInterrupt):
            orders.save_unified_tunings(changed)

    fresh = select("orders")
    assert not fresh.validate_unified_tunings(first).is_valid
    assert not fresh.validate_unified_tunings(changed).is_valid
    assert not fresh.save_unified_tunings(changed)

    connection.deserialize(committed)
    fresh = select("orders")
    assert fresh.save_unified_tunings(changed)
    assert fresh.save_unified_tunings(changed)
    assert fresh.validate_unified_tunings(changed).errors == []
    assert not fresh.validate_unified_tunings(first).is_valid
    section_drift = fresh.validate_unified_tunings(_sorted_settings("orders", "customer_id"))
    assert section_drift.drifted_sections == {"constraints"}
    loaded = fresh.load_unified_tunings()
    assert loaded is not None
    sorting = loaded.table_tunings["orders"].sorting
    assert sorting is not None
    assert [column.name for column in sorting] == ["customer_id"]

    sales = select("sales")
    assert sales.validate_unified_tunings(unrelated).errors == []
    assert sales.has_refresh_marker()
    assert not select("orders").has_refresh_marker()


def test_legacy_pending_and_completed_markers_are_ambiguous(
    manager: TuningMetadataManager, connection: sqlite3.Connection
) -> None:
    settings = UnifiedTuningConfiguration()
    assert manager.create_metadata_table()
    connection.executemany(
        "INSERT INTO benchbox_tuning_metadata VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            ("__benchbox_tuning_sections__", "tuned_table", "orders", 0, fingerprint, date, "sqlite")
            for fingerprint, date in [
                (manager._settings_fingerprint(settings), "2026-12-20 00:00:00"),
                ("tuned", "2026-01-01 00:00:00"),
            ]
        ],
    )
    connection.commit()
    assert not manager.validate_unified_tunings(settings).is_valid
    assert manager.save_unified_tunings(settings)
    assert manager.validate_unified_tunings(settings).errors == []


@pytest.mark.parametrize("rejects", ["nothing", "DELETE", "DELETE and TRUNCATE"])
def test_the_tuning_life_cycle_does_not_depend_on_removing_rows(
    connection: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, rejects: str
) -> None:
    if rejects == "nothing":
        connection.set_authorizer(None)
    if rejects == "DELETE and TRUNCATE":
        monkeypatch.setattr("benchbox.core.tuning.metadata._TRUNCATE_ONLY_PLATFORMS", frozenset({"sqlite"}))

    assert_tuning_life_cycle(SQLiteAdapter(database_path=":memory:"), connection)
