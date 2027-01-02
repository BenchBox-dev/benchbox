from __future__ import annotations

import sqlite3
import types
from datetime import datetime
from pathlib import Path

import pytest

from benchbox.cli.tuning_runtime import build_baseline_unified_config, infer_runtime_tuning_mode
from benchbox.core.tuning.interface import TableTuning, TuningColumn, UnifiedTuningConfiguration
from benchbox.core.tuning.metadata import TuningMetadataManager
from benchbox.platforms.sqlite import SQLiteAdapter

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]

REFUSAL = "Refusing to reuse a tuned database for a notuning run"


def _db_path(tmp_path: Path) -> str:
    return str(tmp_path / "marker.db")


def _tuned_adapter(db: str, config: UnifiedTuningConfiguration) -> SQLiteAdapter:
    return SQLiteAdapter(database_path=db, tuning_enabled=True, tuning_config=config)


def _notuning_adapter(db: str) -> SQLiteAdapter:
    return SQLiteAdapter(database_path=db)


def _column_tuned_config() -> UnifiedTuningConfiguration:
    config = UnifiedTuningConfiguration()
    config.table_tunings["orders"] = TableTuning(
        table_name="orders",
        sorting=[TuningColumn(name="o_orderkey", type="INTEGER", order=1)],
    )
    return config


def _sorted_ingestion_only_config() -> UnifiedTuningConfiguration:
    config = UnifiedTuningConfiguration()
    config.disable_all_constraints()
    config.platform_optimizations.sorted_ingestion_mode = "auto"
    return config


def _fresh_benchmark(tmp_path: Path) -> types.SimpleNamespace:
    return types.SimpleNamespace(output_dir=str(tmp_path))


def test_failed_metadata_save_still_refuses_notuning_reuse(tmp_path, monkeypatch):
    db = _db_path(tmp_path)
    tuned = _tuned_adapter(db, _column_tuned_config())
    conn = tuned.create_connection()
    try:
        assert tuned.ensure_tuned_run_marker(conn) is True
        monkeypatch.setattr(TuningMetadataManager, "save_unified_tunings", lambda self, config: False)
        assert tuned.save_tuning_metadata(conn) is False
    finally:
        tuned.close_connection(conn)

    plain = _notuning_adapter(db)
    result = plain._validate_database_tunings(database_path=db)
    assert any(REFUSAL in error for error in result.errors)


def test_crash_between_apply_and_save_refuses_notuning_reuse(tmp_path):
    db = _db_path(tmp_path)
    tuned = _tuned_adapter(db, _column_tuned_config())
    conn = tuned.create_connection()
    try:
        assert tuned.ensure_tuned_run_marker(conn) is True
    finally:
        tuned.close_connection(conn)

    plain = _notuning_adapter(db)
    result = plain._validate_database_tunings(database_path=db)
    assert any(REFUSAL in error for error in result.errors)


def test_notuning_handle_existing_database_recreates_marker_db(tmp_path):
    db = _db_path(tmp_path)
    tuned = _tuned_adapter(db, _column_tuned_config())
    conn = tuned.create_connection()
    try:
        assert tuned.ensure_tuned_run_marker(conn) is True
    finally:
        tuned.close_connection(conn)

    plain = _notuning_adapter(db)
    plain.benchmark = _fresh_benchmark(tmp_path)
    plain.benchmark.get_schema = lambda: {"orders": {}}
    plain.handle_existing_database(database_path=db)
    assert plain.database_was_reused is False
    assert not Path(db).exists()


def test_interruption_in_populating_schema_loader_refuses_untuned_reuse(tmp_path, monkeypatch):
    db = _db_path(tmp_path)
    config = _column_tuned_config()
    tuned = _tuned_adapter(db, config)
    conn = tuned.create_connection()

    def populate(connection):
        connection.execute("CREATE TABLE orders AS SELECT 1 AS id")
        connection.commit()
        raise KeyboardInterrupt

    monkeypatch.setattr(tuned, "_benchmark_schema_loader", lambda _: populate)
    try:
        with pytest.raises(KeyboardInterrupt):
            tuned._setup_fresh_database_phases(_fresh_benchmark(tmp_path), conn, config)
    finally:
        tuned.close_connection(conn)

    result = _notuning_adapter(db)._validate_database_tunings(database_path=db)
    assert any(REFUSAL in error for error in result.errors)


@pytest.mark.parametrize("platform", ["sqlite", "spark"])
def test_interruption_replacing_tuning_records_refuses_untuned_reuse(tmp_path, monkeypatch, platform):
    db = _db_path(tmp_path)
    config = _column_tuned_config()
    tuned = _tuned_adapter(db, config)
    conn = tuned.create_connection()
    manager = TuningMetadataManager(tuned, connection=conn)

    def interrupt(_records):
        conn.commit()
        raise KeyboardInterrupt

    try:
        assert manager.write_tuned_run_marker()
        monkeypatch.setattr(manager, "_platform_key", lambda: platform)
        monkeypatch.setattr(manager, "_batch_insert_records", interrupt)
        with pytest.raises(KeyboardInterrupt):
            manager.save_unified_tunings(config)
    finally:
        tuned.close_connection(conn)

    result = _notuning_adapter(db)._validate_database_tunings(database_path=db)
    assert any(REFUSAL in error for error in result.errors)


def test_native_fresh_path_writes_marker_before_apply(tmp_path):
    db = _db_path(tmp_path)
    tuned = _tuned_adapter(db, _column_tuned_config())
    conn = tuned.create_connection()
    tuned.create_schema = lambda benchmark, connection: 0.0
    tuned.load_data = lambda benchmark, connection, data_dir: ({"orders": 5}, 0.0, None)
    seen: dict[str, bool] = {}

    def _fake_apply(config, connection):
        seen["marker_at_apply"] = TuningMetadataManager(tuned, connection=connection).has_tuned_run_marker()

    tuned.apply_unified_tuning = _fake_apply
    try:
        tuned._setup_fresh_database_phases(_fresh_benchmark(tmp_path), conn, tuned.get_effective_tuning_configuration())
    finally:
        tuned.close_connection(conn)
    assert seen.get("marker_at_apply") is True


def test_marker_write_failure_fails_tuned_run_before_apply(tmp_path):
    db = _db_path(tmp_path)
    tuned = _tuned_adapter(db, _column_tuned_config())
    conn = tuned.create_connection()
    tuned.create_schema = lambda benchmark, connection: 0.0
    applied: list[bool] = []
    tuned.apply_unified_tuning = lambda config, connection: applied.append(True)
    tuned.ensure_tuned_run_marker = lambda connection: False
    try:
        with pytest.raises(RuntimeError, match="tuned-run marker"):
            tuned._setup_fresh_database_phases(
                _fresh_benchmark(tmp_path), conn, tuned.get_effective_tuning_configuration()
            )
    finally:
        tuned.close_connection(conn)
    assert applied == []


def test_external_tuned_path_writes_marker_first(tmp_path):
    db = _db_path(tmp_path)
    tuned = _tuned_adapter(db, _column_tuned_config())
    tuned.table_mode = "external"
    tuned.supports_external_tables = True
    created: list[bool] = []
    tuned.create_external_tables = lambda benchmark, connection, data_dir: (
        created.append(True),
        ({"orders": 5}, 0.0, None),
    )[1]
    conn = tuned.create_connection()
    try:
        tuned._setup_fresh_database_phases(_fresh_benchmark(tmp_path), conn, tuned.get_effective_tuning_configuration())
    finally:
        tuned.close_connection(conn)
    assert created == [True]
    check = sqlite3.connect(db)
    try:
        rows = check.execute(
            "SELECT COUNT(*) FROM benchbox_tuning_metadata "
            "WHERE table_name = '__benchbox_tuning_sections__' AND tuning_type = 'run_kind'"
        ).fetchone()
    finally:
        check.close()
    assert rows[0] == 1


def test_completed_external_load_can_register_again_but_cannot_certify_native_tables(tmp_path):
    db = _db_path(tmp_path)
    settings = _column_tuned_config()
    tuned = _tuned_adapter(db, settings)
    tuned.table_mode = "external"
    tuned.supports_external_tables = True
    tuned.create_external_tables = lambda benchmark, connection, data_dir: ({"orders": 5}, 0.0, None)
    conn = tuned.create_connection()
    try:
        for _ in range(2):
            *_, saved = tuned._setup_fresh_database_phases(_fresh_benchmark(tmp_path), conn, settings)
            assert saved
    finally:
        tuned.close_connection(conn)
    assert not _tuned_adapter(db, settings)._validate_database_tunings(database_path=db).is_valid
    assert not _notuning_adapter(db)._validate_database_tunings(database_path=db).is_valid


def test_external_tuned_path_marker_failure_blocks_run(tmp_path):
    db = _db_path(tmp_path)
    tuned = _tuned_adapter(db, _column_tuned_config())
    tuned.table_mode = "external"
    tuned.supports_external_tables = True
    created: list[bool] = []
    tuned.create_external_tables = lambda benchmark, connection, data_dir: (
        created.append(True),
        ({"orders": 5}, 0.0, None),
    )[1]
    tuned.ensure_tuned_run_marker = lambda connection: False
    conn = tuned.create_connection()
    try:
        with pytest.raises(RuntimeError, match="tuned-run marker"):
            tuned._setup_fresh_database_phases(
                _fresh_benchmark(tmp_path), conn, tuned.get_effective_tuning_configuration()
            )
    finally:
        tuned.close_connection(conn)
    assert created == []


@pytest.mark.parametrize("prior_reset", [False, True])
def test_interrupted_legacy_completion_cannot_authorize_an_omitted_table(tmp_path, prior_reset):
    db = _db_path(tmp_path)
    adapter = _notuning_adapter(db)
    connection = adapter.create_connection()
    try:
        metadata = TuningMetadataManager(adapter, connection=connection)
        assert metadata.create_metadata_table()
        if prior_reset:
            adapter.benchmark_instance = types.SimpleNamespace(get_schema=lambda: {"sales": {}})
            assert metadata.save_unified_tunings(UnifiedTuningConfiguration())
            for sql in metadata.forget_tunings_statements("benchbox_tuning_metadata", {"sales"}, {"orders"}):
                connection.execute(sql)
        adapter.benchmark_instance = types.SimpleNamespace(get_schema=lambda: {"orders": {}, "sales": {}})
        settings = UnifiedTuningConfiguration()
        settings.enable_all_constraints()
        now = datetime.now()
        metadata._batch_insert_records(metadata._build_section_marker_records(settings, "sqlite", now))
        metadata._batch_insert_records(metadata._build_tuned_run_records("tuned", now, 0)[:1])
        completion = metadata._build_tuned_run_records(metadata._settings_fingerprint(settings), now, 0)
        metadata._batch_insert_records(completion[:1])
        connection.commit()
    finally:
        adapter.close_connection(connection)
    plain = _notuning_adapter(db)
    plain.benchmark_instance = types.SimpleNamespace(get_schema=lambda: {"sales": {}})
    result = plain._validate_database_tunings(database_path=db)
    assert not result.is_valid
    assert any("No recorded reset" in error for error in result.errors)


def test_resetting_legacy_table_preserves_disjoint_numbered_save(tmp_path):
    adapter = _notuning_adapter(_db_path(tmp_path))
    connection = adapter.create_connection()
    try:
        adapter.benchmark_instance = types.SimpleNamespace(get_schema=lambda: {"orders": {}})
        metadata = TuningMetadataManager(adapter, connection=connection)
        assert metadata.create_metadata_table()
        legacy = _column_tuned_config()
        now = datetime.now()
        metadata._save_column_tunings(metadata._as_benchmark_tunings(legacy), "legacy")
        metadata._batch_insert_records(metadata._build_section_marker_records(legacy, "sqlite", now))
        metadata._batch_insert_records(metadata._build_tuned_run_records("tuned", now, 0)[:1])
        metadata._batch_insert_records(
            metadata._build_tuned_run_records(metadata._settings_fingerprint(legacy), now, 0)
        )
        adapter.benchmark_instance = types.SimpleNamespace(get_schema=lambda: {"sales": {}})
        current = UnifiedTuningConfiguration()
        assert metadata.save_unified_tunings(current)
        for sql in metadata.forget_tunings_statements("benchbox_tuning_metadata", {"orders"}, {"sales"}):
            connection.execute(sql)
        assert metadata.validate_unified_tunings(current).is_valid
        metadata._batch_insert_records(metadata._build_tuned_run_records("tuned", now, 0)[:1])
        assert not metadata.validate_unified_tunings(current).is_valid
    finally:
        adapter.close_connection(connection)


@pytest.mark.parametrize("ownership", ["absent", "verified", "wrong_table", "duplicate"])
@pytest.mark.parametrize("retire", [False, True])
def test_disjoint_save_respects_legacy_orders_ownership(tmp_path, retire, ownership):
    db = _db_path(tmp_path)
    adapter = _notuning_adapter(db)
    connection = adapter.create_connection()
    try:
        metadata = TuningMetadataManager(adapter, connection=connection)
        assert metadata.create_metadata_table()
        settings = _column_tuned_config()
        metadata._save_column_tunings(metadata._as_benchmark_tunings(settings), "legacy")
        metadata._batch_insert_records(metadata._build_section_marker_records(settings, "sqlite", datetime.now()))
        if ownership != "absent":
            name = "products" if ownership == "wrong_table" else "orders"
            adapter.benchmark_instance = types.SimpleNamespace(get_schema=lambda: {name: {}})
            metadata._batch_insert_records(metadata._build_tuned_run_records("tuned", datetime.now(), 0)[:1])
            records = metadata._build_tuned_run_records(metadata._settings_fingerprint(settings), datetime.now(), 0)
            metadata._batch_insert_records(records)
            if ownership == "duplicate":
                metadata._batch_insert_records(records)
        adapter.benchmark_instance = types.SimpleNamespace(get_schema=lambda: {"sales": {}})
        assert metadata.save_unified_tunings(UnifiedTuningConfiguration())
        if retire:
            for sql in metadata.forget_tunings_statements("benchbox_tuning_metadata", {"sales"}, {"orders"}):
                connection.execute(sql)
        connection.commit()
    finally:
        adapter.close_connection(connection)
    plain = _notuning_adapter(db)
    plain.benchmark_instance = types.SimpleNamespace(get_schema=lambda: {"orders": {}})
    result = plain._validate_database_tunings(database_path=db)
    assert not result.is_valid
    if retire:
        plain.benchmark_instance = types.SimpleNamespace(get_schema=lambda: {"sales": {}})
        result = plain._validate_database_tunings(database_path=db)
        assert result.is_valid is (ownership == "verified")
    elif ownership in ("absent", "wrong_table"):
        assert any("legacy tunings" in error for error in result.errors)


def test_constraints_only_config_refused_when_section_markers_swallowed(tmp_path, monkeypatch):
    db = _db_path(tmp_path)
    config = UnifiedTuningConfiguration()
    assert config.get_enabled_tuning_types()
    tuned = _tuned_adapter(db, config)
    conn = tuned.create_connection()
    try:
        assert tuned.ensure_tuned_run_marker(conn) is True

        attempted = []

        def _fail_section_markers(self, unified_config, attempt, columns_hash):
            attempted.append((attempt, columns_hash))
            self.marker_save_failed = True
            return False

        monkeypatch.setattr(TuningMetadataManager, "_save_section_markers", _fail_section_markers)
        assert tuned.save_tuning_metadata(conn) is False
        assert attempted
    finally:
        tuned.close_connection(conn)

    plain = _notuning_adapter(db)
    result = plain._validate_database_tunings(database_path=db)
    assert any(REFUSAL in error for error in result.errors)


@pytest.mark.parametrize("resume_pending_writer", [False, True])
def test_committed_clear_plus_failed_section_markers_rewrites_marker(tmp_path, monkeypatch, resume_pending_writer):
    db = _db_path(tmp_path)
    config = UnifiedTuningConfiguration()
    tuned = _tuned_adapter(db, config)
    conn = tuned.create_connection()
    try:
        assert tuned.ensure_tuned_run_marker(conn) is True
        manager = TuningMetadataManager(tuned, connection=conn)
        assert manager.has_tuned_run_marker() is True
        assert manager.clear_tunings() is True
        conn.commit()
        assert manager.has_tuned_run_marker() is False
        if not resume_pending_writer:
            tuned = _tuned_adapter(db, config)

        attempted = []

        def _fail_section_markers(self, unified_config, attempt, columns_hash):
            attempted.append((attempt, columns_hash))
            self.marker_save_failed = True
            return False

        monkeypatch.setattr(TuningMetadataManager, "_save_section_markers", _fail_section_markers)
        assert tuned.save_tuning_metadata(conn) is False
        assert bool(attempted) is not resume_pending_writer
        assert manager.has_tuned_run_marker() is True
    finally:
        tuned.close_connection(conn)

    plain = _notuning_adapter(db)
    result = plain._validate_database_tunings(database_path=db)
    assert any(REFUSAL in error for error in result.errors)


def test_sorted_ingestion_only_config_infers_tuned_and_refuses_reuse(tmp_path):
    config = _sorted_ingestion_only_config()
    assert not config.get_enabled_tuning_types()

    enabled, mode = infer_runtime_tuning_mode(config)
    assert enabled is True
    assert mode == "tuned"

    db = _db_path(tmp_path)
    tuned = _tuned_adapter(db, config)
    conn = tuned.create_connection()
    try:
        assert tuned.save_tuning_metadata(conn) is True
    finally:
        tuned.close_connection(conn)

    plain = _notuning_adapter(db)
    result = plain._validate_database_tunings(database_path=db)
    assert any(REFUSAL in error for error in result.errors)


def test_baseline_needs_no_metadata_table(tmp_path):
    db = _db_path(tmp_path)
    baseline = SQLiteAdapter(database_path=db, tuning_enabled=False, tuning_config=build_baseline_unified_config())
    conn = baseline.create_connection()
    try:
        assert baseline.ensure_tuned_run_marker(conn) is True
    finally:
        baseline.close_connection(conn)

    check = sqlite3.connect(db)
    try:
        tables = {row[0] for row in check.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        check.close()
    assert "benchbox_tuning_metadata" not in tables

    plain = _notuning_adapter(db)
    result = plain._validate_database_tunings(database_path=db)
    assert not any(REFUSAL in error for error in result.errors)


def test_tuned_with_full_metadata_refusal_unchanged(tmp_path):
    db = _db_path(tmp_path)
    tuned = _tuned_adapter(db, _column_tuned_config())
    conn = tuned.create_connection()
    try:
        assert tuned.save_tuning_metadata(conn) is True
        assert TuningMetadataManager(tuned, connection=conn).has_tuned_run_marker() is True
    finally:
        tuned.close_connection(conn)

    plain = _notuning_adapter(db)
    result = plain._validate_database_tunings(database_path=db)
    assert any(REFUSAL in error for error in result.errors)
