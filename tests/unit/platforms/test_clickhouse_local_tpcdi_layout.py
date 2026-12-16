from __future__ import annotations

import re
from pathlib import Path
from shutil import copyfile
from unittest.mock import Mock

import pytest

from benchbox.core.run_service import RunRefusedError
from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tuning.applied_ledger import PHASE_DDL
from benchbox.core.tuning.interface import TableTuning, TuningColumn, UnifiedTuningConfiguration
from benchbox.platforms import clickhouse_local_tpcdi
from benchbox.platforms.clickhouse_local import ClickHouseLocalAdapter
from benchbox.sql_compat.context import CompatibilityContext, Phase
from benchbox.sql_compat.decision import RewriteDDLPayload
from benchbox.sql_compat.inventory import check_ddl_drift
from benchbox.sql_compat.registry import REGISTRY

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcdi]


@pytest.mark.parametrize("layout", ["sorting", "partitioning", "clustering", "distribution", "reference", "columnar"])
def test_requested_layout_is_refused_before_sql_or_ledger_writes(tmp_path, layout):
    pytest.importorskip("chdb")
    config = UnifiedTuningConfiguration()
    value = True if layout in {"reference", "columnar"} else [TuningColumn(name="SK_DateID", type="INT", order=1)]
    config.table_tunings["DimDate"] = TableTuning(table_name="DimDate", **{layout: value})
    db_path = tmp_path / "db"
    adapter = ClickHouseLocalAdapter(
        database_path=str(db_path), tuning_enabled=True, unified_tuning_configuration=config
    )
    benchmark = TPCDIBenchmark(output_dir=tmp_path / "data")

    with pytest.raises(RunRefusedError, match="remove table tuning for DimDate"):
        adapter.run_enhanced_benchmark(benchmark)

    assert not db_path.exists()
    assert adapter._applied_tuning_ledger is None

    connection = Mock()
    adapter._start_applied_tuning_ledger()

    with pytest.raises(RunRefusedError, match="remove table tuning for DimDate"):
        adapter._setup_fresh_database_phases(benchmark, connection, adapter.get_effective_tuning_configuration())

    assert connection.mock_calls == []
    assert adapter._applied_tuning_ledger.statements == []


def test_settings_only_run_creates_the_measured_schema_once(tmp_path, monkeypatch):
    pytest.importorskip("chdb")
    config = UnifiedTuningConfiguration()
    config.platform_optimizations.clickhouse_settings["max_threads"] = 2
    adapter = ClickHouseLocalAdapter(
        database_path=str(tmp_path / "db"), tuning_enabled=True, unified_tuning_configuration=config
    )
    benchmark = TPCDIBenchmark(output_dir=tmp_path / "data")
    monkeypatch.setattr("benchbox.core.tpcdi.benchmark.check_staging", lambda *args, **kwargs: {})
    connection = adapter.create_connection()
    execute = Mock(wraps=connection.execute)
    monkeypatch.setattr(connection, "execute", execute)
    adapter._start_applied_tuning_ledger()
    try:
        _, _, _, _, load_phase, _ = adapter._setup_fresh_database_phases(
            benchmark, connection, adapter.get_effective_tuning_configuration()
        )
        assert load_phase.status == "SKIPPED"
        assert benchmark.take_initialization_record() is not None
        dimdate_creates = [
            call.args[0]
            for call in execute.call_args_list
            if call.args[0].upper().startswith("CREATE TABLE") and "DIMDATE" in call.args[0].upper()
        ]
        assert len(dimdate_creates) == 1
        ddl = connection.execute("SHOW CREATE TABLE dimdate").fetchone()[0]
        assert re.search(r"\bORDER BY (?:tuple\(\)|\(tuple\(\)\))", ddl)
        assert not any(entry.phase == PHASE_DDL for entry in adapter._applied_tuning_ledger.statements)
        adapter.configure_for_benchmark(adapter._session_recording_connection(connection), "tpcdi")
        assert connection.execute("SELECT value FROM system.settings WHERE name = 'max_threads'").fetchone()[0] == "2"
    finally:
        connection.close()


def test_tpcdi_create_table_uses_registered_identifier_rewrite():
    pytest.importorskip("chdb")
    context = CompatibilityContext("clickhouse-local", None, "tpcdi", None, Phase.DDL_OPTIMIZE, "sql", "clickhouse")
    adapter = ClickHouseLocalAdapter()
    hooks = adapter.tpcdi_hooks()
    connection = Mock()
    hooks.execute(connection, "CREATE TABLE DimDate (DateValue Date32) ENGINE = MergeTree ORDER BY tuple()")

    rule = REGISTRY.resolve(context)
    assert rule is not None
    assert isinstance(rule.payload, RewriteDDLPayload)
    assert rule.payload.transformer_id == "apply_rewrite:lowercase_identifiers"
    statement = connection.execute.call_args.args[0]
    assert "dimdate" in statement
    assert "datevalue" in statement


def test_ddl_inventory_flags_the_tpcdi_rewrite_without_its_rule(tmp_path, monkeypatch):
    platforms = tmp_path / "benchbox" / "platforms"
    platforms.mkdir(parents=True)
    source = Path(clickhouse_local_tpcdi.__file__)
    copyfile(source, platforms / source.name)
    root = platforms.parent
    assert check_ddl_drift(root) == []

    registrations = list(REGISTRY.all_rules())
    monkeypatch.setattr(
        REGISTRY,
        "all_rules",
        lambda: (item for item in registrations if item[0][:3] != (Phase.DDL_OPTIMIZE, "clickhouse-local", "tpcdi")),
    )

    [entry] = check_ddl_drift(root)
    assert entry.inferred_platform_key == "clickhouse-local"
    assert entry.status == "unregistered_detected_behavior"
