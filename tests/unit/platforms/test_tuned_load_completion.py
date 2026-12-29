from __future__ import annotations

from types import SimpleNamespace

import pytest

from benchbox.core.runner.runner import _run_load_only_table_phase
from benchbox.core.tuning.interface import TableTuning, TuningColumn, UnifiedTuningConfiguration
from benchbox.core.tuning.metadata import TuningMetadataManager
from benchbox.platforms.sqlite import SQLiteAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.mark.parametrize("mode", ["external", "initializer", "load_only"])
@pytest.mark.parametrize("outcome", ["interrupted", "missing", "complete"])
def test_reused_mutations_need_a_complete_generation(tmp_path, mode, outcome):
    adapter = SQLiteAdapter(database_path=str(tmp_path / "database.db"))
    settings = UnifiedTuningConfiguration()
    settings.platform_optimizations.z_ordering_enabled = True
    adapter.unified_tuning_configuration = settings
    adapter.tuning_enabled = True
    adapter.database_was_reused = True
    adapter.supports_external_tables = True
    connection = adapter.create_connection()

    def mutate(*args):
        if outcome == "interrupted":
            raise RuntimeError("during registration")
        return {"orders": 0 if outcome == "missing" else 10}

    class Benchmark:
        output_dir = tmp_path

        def get_schema(self):
            return {"orders": {}}

    class InitializingBenchmark(Benchmark):
        run_skipped_data_load = mutate

    if mode != "initializer":
        adapter.table_mode = "external"
        adapter.create_external_tables = lambda *_: (mutate(), 0.1, {})
        benchmark = Benchmark()
    else:
        benchmark = InitializingBenchmark()
    adapter.benchmark_instance = benchmark

    def load():
        if mode == "load_only":
            return _run_load_only_table_phase(adapter, benchmark, connection, tmp_path, "external", True, settings)
        return adapter._setup_reused_database_phases(benchmark, connection)

    manager = TuningMetadataManager(adapter, connection=connection)
    try:
        assert manager.save_unified_tunings(settings)
        if outcome == "complete":
            phases = load()
            assert phases[-1]
            if mode == "load_only":
                assert phases[4]["status"] == "SKIPPED"
                assert phases[4]["duration_ms"] == 0
            assert manager.validate_unified_tunings(settings).is_valid
        else:
            with pytest.raises(RuntimeError, match="during registration|missing or empty"):
                load()
            assert not manager.validate_unified_tunings(settings).is_valid
    finally:
        adapter.close_connection(connection)


@pytest.mark.parametrize("elapsed", [0.0, 0.25])
def test_load_only_includes_executed_external_namespace_setup(tmp_path, elapsed):
    settings = UnifiedTuningConfiguration()
    settings.platform_optimizations.z_ordering_enabled = True
    adapter = SQLiteAdapter(database_path=str(tmp_path / "fresh.db"), tuning_enabled=True, tuning_config=settings)
    adapter.schema_is_namespace_only = True
    adapter.table_mode = "external"
    adapter.supports_external_tables = True
    adapter.create_schema = lambda *_: elapsed
    adapter.create_external_tables = lambda *_, namespace_ready: ({"orders": 1}, 0.5, {})
    benchmark = SimpleNamespace(output_dir=tmp_path, REQUIRED_LOADED_TABLES=("orders",))
    adapter.benchmark_instance = benchmark
    connection = adapter.create_connection()
    try:
        phases = _run_load_only_table_phase(adapter, benchmark, connection, tmp_path, "external", True, settings)
        assert phases[3] == elapsed
        assert phases[4] == {"status": "SUCCESS", "duration_ms": int(elapsed * 1000)}
    finally:
        adapter.close_connection(connection)


@pytest.mark.parametrize(
    ("mode", "outcome"),
    [
        ("native", "interrupted"),
        ("native", "missing"),
        ("native", "complete"),
        ("loader", "interrupted"),
        ("loader", "missing"),
        ("loader", "complete"),
        ("hook", "interrupted"),
        ("hook", "complete"),
        ("materialize", "interrupted"),
        ("materialize", "complete"),
        ("external", "interrupted"),
        ("external", "missing"),
        ("external", "complete"),
    ],
)
def test_tuning_snapshot_follows_successful_load(mode, outcome, tmp_path, monkeypatch):
    class SkippedLoadBenchmark(SimpleNamespace):
        SKIP_DATA_LOADING = True

        def run_skipped_data_load(self, adapter, connection):
            return populate(connection)

    config = UnifiedTuningConfiguration()
    config.table_tunings["orders"] = TableTuning(
        table_name="orders", sorting=[TuningColumn(name="id", type="INTEGER", order=1)]
    )
    adapter = SQLiteAdapter(database_path=str(tmp_path / "load.db"), tuning_enabled=True, tuning_config=config)
    benchmark_type = SkippedLoadBenchmark if mode == "hook" else SimpleNamespace
    benchmark = benchmark_type(output_dir=tmp_path, REQUIRED_LOADED_TABLES=("orders", "lineitem"))
    messages = []
    monkeypatch.setattr("benchbox.platforms.base.adapter.quiet_console", SimpleNamespace(print=messages.append))
    monkeypatch.setattr(adapter, "create_schema", lambda benchmark, connection: 0.25)

    def populate(connection):
        connection.execute("CREATE TABLE orders AS SELECT 1 AS id")
        connection.commit()
        if outcome == "interrupted":
            raise KeyboardInterrupt
        if outcome == "missing":
            return {"orders": 1}
        connection.execute("CREATE TABLE lineitem AS SELECT 1 AS id")
        connection.commit()
        return {"orders": 1, "lineitem": 1}

    timings = {"orders": {"total_ms": 100}}

    def load(benchmark, connection, data_dir):
        return populate(connection), 0.5, timings

    if mode == "loader":
        monkeypatch.setattr(adapter, "_benchmark_schema_loader", lambda benchmark: populate)
    elif mode == "materialize":
        benchmark.SKIP_DATA_LOADING = True
        monkeypatch.setattr(
            adapter, "materialize_schema_only_tables", lambda benchmark, connection: populate(connection)
        )
    elif mode == "external":
        adapter.table_mode = "external"
        adapter.supports_external_tables = True
        monkeypatch.setattr(adapter, "create_external_tables", load)
    elif mode == "native":
        monkeypatch.setattr(adapter, "load_data", load)

    connection = adapter.create_connection()
    try:
        manager = TuningMetadataManager(adapter, connection=connection)
        if outcome == "complete":
            _, _, duration, _, phase, saved = adapter._setup_fresh_database_phases(benchmark, connection, config)
            skipped = mode not in {"native", "external"}
            assert saved
            assert (duration, phase.status, adapter._last_per_table_timings) == (
                (0.0, "SKIPPED", {}) if skipped else (0.5, "SUCCESS", timings)
            )
            assert manager.validate_unified_tunings(config).is_valid
            load_report = {
                "native": "✅ Data loading completed in 0.50s",
                "external": "✅ External tables created in 0.50s",
            }.get(mode, "Benchmark uses schema only; skipping data loading")
            assert messages.count(load_report) == 1
            assert messages.count("Saving tuning metadata...") == 1
            assert messages.count("✅ Tuning metadata saved") == 1
            assert messages.index(load_report) < messages.index("Saving tuning metadata...")
        else:
            if outcome == "interrupted":
                with pytest.raises(KeyboardInterrupt):
                    adapter._setup_fresh_database_phases(benchmark, connection, config)
            else:
                with pytest.raises(RuntimeError, match="lineitem was not loaded"):
                    adapter._setup_fresh_database_phases(benchmark, connection, config)
            assert connection.execute("SELECT COUNT(*) FROM orders").fetchone() == (1,)
            assert manager.has_tuned_run_marker()
            assert not manager.validate_unified_tunings(config).is_valid
            assert not any("tuning metadata" in message.lower() for message in messages)
    finally:
        adapter.close_connection(connection)
