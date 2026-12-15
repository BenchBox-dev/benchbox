from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from benchbox.cli.config import ConfigManager
from benchbox.core.tuning.applied_ledger import EXECUTED, HARNESS_DEFAULT, SESSION_CONFIG_MECHANISM, AppliedTuningLedger
from benchbox.core.tuning.interface import PlatformOptimizationConfiguration, UnifiedTuningConfiguration
from benchbox.platforms.clickhouse import ClickHouseAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

REPO_ROOT = Path(__file__).resolve().parents[3]
LEGACY_JOIN_EXAMPLE = REPO_ROOT / "examples" / "tunings" / "clickhouse" / "legacy_join_settings.yaml"


@pytest.fixture(autouse=True)
def clickhouse_dependencies():
    with patch("benchbox.platforms.clickhouse.adapter.check_platform_dependencies", return_value=(True, [])):
        yield


def _config(**platform_optimizations) -> UnifiedTuningConfiguration:
    config = UnifiedTuningConfiguration()
    config.platform_optimizations = PlatformOptimizationConfiguration(**platform_optimizations)
    return config


def _adapter(deployment_mode: str, tuning_config: UnifiedTuningConfiguration | None, tuning_enabled: bool = True):
    with patch("benchbox.platforms.clickhouse.setup.ClickHouseClient"):
        adapter = ClickHouseAdapter(_deployment_selector=deployment_mode, strict_validation=False)
    adapter.deployment_mode = deployment_mode
    adapter.tuning_enabled = tuning_enabled
    adapter.unified_tuning_configuration = tuning_config
    adapter.fetch_mode = "rows"
    adapter._applied_tuning_ledger = AppliedTuningLedger()
    return adapter


def _configure(adapter: ClickHouseAdapter, benchmark_type: str = "tpch") -> list[str]:
    raw = Mock()
    raw.execute.return_value = []
    adapter.configure_for_benchmark(adapter._session_recording_connection(raw), benchmark_type)
    return [call.args[0] for call in raw.execute.call_args_list]


def _run_query(adapter: ClickHouseAdapter, benchmark_type: str, query_id: str) -> str:
    connection = Mock()
    connection.execute.return_value = [(1,)]
    adapter.execute_query(connection, "SELECT 1", query_id, benchmark_type=benchmark_type, validate_row_count=False)
    return connection.execute.call_args_list[0].args[0]


def _query_entries(adapter: ClickHouseAdapter) -> list:
    return [
        entry for entry in adapter._applied_tuning_ledger.statements if not entry.statement.startswith("every query")
    ]


def _executed_tuning(adapter: ClickHouseAdapter) -> list[str]:
    return [statement.statement for statement in adapter._applied_tuning_ledger.tuning_statements]


@pytest.mark.parametrize("deployment_mode", ["server", "local"])
def test_session_settings_are_executed_and_recorded_as_tuning(deployment_mode):
    adapter = _adapter(
        deployment_mode,
        _config(
            clickhouse_settings={"join_algorithm": "grace_hash", "max_threads": 2, "optimize_read_in_order": False}
        ),
    )

    statements = _configure(adapter)

    assert "SET join_algorithm = 'grace_hash'" in statements
    assert "SET max_threads = 2" in statements
    assert statements.index("SET max_threads = 2") > statements.index("SET join_use_nulls = 1")
    assert "SET optimize_read_in_order = 0" in statements
    recorded = {entry.statement: entry for entry in adapter._applied_tuning_ledger.statements}
    for statement in ("SET join_algorithm = 'grace_hash'", "SET max_threads = 2", "SET optimize_read_in_order = 0"):
        assert recorded[statement].status == EXECUTED
        assert recorded[statement].mechanism == SESSION_CONFIG_MECHANISM
        assert statement in _executed_tuning(adapter)


def test_session_string_values_are_escaped_into_one_set_statement():
    adapter = _adapter("server", _config(clickhouse_settings={"join_algorithm": "'hash', join_use_nulls = '0'"}))

    statements = _configure(adapter)

    assert "SET join_algorithm = '\\'hash\\', join_use_nulls = \\'0\\''" in statements
    assert "SET join_use_nulls = 1" in statements
    assert not any(statement.startswith("SET join_use_nulls = 0") for statement in statements)


def test_session_settings_change_the_applied_ledger_hash():
    baseline = _adapter("server", _config())
    tuned = _adapter("server", _config(clickhouse_settings={"max_threads": 2}))
    _configure(baseline)
    _configure(tuned)

    assert tuned._applied_tuning_ledger.applied_ledger_hash() != baseline._applied_tuning_ledger.applied_ledger_hash()
    assert tuned._applied_tuning_ledger.applied_ledger_hash() is not None


def test_notuning_run_applies_no_user_settings():
    adapter = _adapter(
        "server",
        _config(
            clickhouse_settings={"max_threads": 2},
            clickhouse_query_settings={"tpch": {"3": {"join_algorithm": "hash"}}},
        ),
        tuning_enabled=False,
    )

    statements = _configure(adapter)
    query = _run_query(adapter, "tpch", "3")

    assert not any("max_threads = 2" in statement for statement in statements)
    assert "join_algorithm" not in query
    assert adapter._applied_tuning_ledger.tuning_statements == []


@pytest.mark.parametrize("query_id", ["7", "Q7", "q7"])
@pytest.mark.parametrize("benchmark_type", ["datavault", "data_vault"])
def test_query_settings_are_appended_and_recorded_as_executed_tuning(benchmark_type, query_id):
    adapter = _adapter(
        "server",
        _config(clickhouse_query_settings={"datavault": {"7": {"query_plan_optimize_join_order_limit": 0}}}),
    )

    statement = _run_query(adapter, benchmark_type, query_id)
    other_query = _run_query(adapter, benchmark_type, "8")

    assert "query_plan_optimize_join_order_limit = 0" in statement
    assert "query_plan_optimize_join_order_limit" not in other_query
    recorded = _query_entries(adapter)
    assert len(recorded) == 1
    assert recorded[0].status == EXECUTED
    assert recorded[0].mechanism == SESSION_CONFIG_MECHANISM
    assert "query_plan_optimize_join_order_limit = 0" in recorded[0].statement
    assert adapter._applied_tuning_ledger.tuning_statements == recorded


@pytest.fixture()
def tpch_q21_requirement(monkeypatch):
    from benchbox.platforms.clickhouse import statement_settings

    requirement = statement_settings.StatementSettingRequirement(
        benchmark=frozenset({"tpch"}),
        query_ids=frozenset({"21"}),
        deployment_mode="server",
        settings={"join_algorithm": "hash"},
        reason="test requirement",
    )
    monkeypatch.setattr(statement_settings, "HARNESS_STATEMENT_SETTINGS", (requirement,))


def test_harness_runs_tpch_q21_at_vendor_defaults():
    adapter = _adapter("server", _config())

    statement = _run_query(adapter, "tpch", "21")

    assert "join_algorithm" not in statement
    assert _query_entries(adapter) == []


@pytest.mark.usefixtures("tpch_q21_requirement")
def test_user_query_settings_replace_the_harness_requirement():
    adapter = _adapter("server", _config(clickhouse_query_settings={"tpch": {"21": {"join_algorithm": "grace_hash"}}}))

    statement = _run_query(adapter, "tpch", "21")

    assert "join_algorithm = 'grace_hash'" in statement
    assert "join_algorithm = 'hash'" not in statement
    assert [entry.status for entry in _query_entries(adapter)] == [EXECUTED]


@pytest.mark.usefixtures("tpch_q21_requirement")
def test_harness_requirement_stays_recorded_as_harness_without_user_settings():
    adapter = _adapter("server", _config())

    statement = _run_query(adapter, "tpch", "21")

    assert "join_algorithm = 'hash'" in statement
    assert [entry.status for entry in _query_entries(adapter)] == [HARNESS_DEFAULT]


def test_legacy_join_example_validates_and_reproduces_the_previous_join_settings():
    config = ConfigManager().load_unified_tuning_config(LEGACY_JOIN_EXAMPLE, platform="clickhouse-server")

    assert config.platform_optimizations.clickhouse_query_settings == {
        "datavault": {
            "5": {
                "grace_hash_join_initial_buckets": 8,
                "join_algorithm": "grace_hash",
                "query_plan_optimize_join_order_limit": 0,
            },
            "21": {"grace_hash_join_initial_buckets": 8, "join_algorithm": "grace_hash"},
        },
        "tpch": {"21": {"join_algorithm": "hash"}},
        "tpchavoc": {"5_v8": {"grace_hash_join_initial_buckets": 8, "join_algorithm": "grace_hash"}},
    }
    server = _adapter("server", config)
    local = _adapter("local", config)

    datavault_q5 = _run_query(server, "datavault", "5")
    assert "join_algorithm = 'grace_hash'" in datavault_q5
    assert "grace_hash_join_initial_buckets = 8" in datavault_q5
    assert "query_plan_optimize_join_order_limit = 0" in datavault_q5
    assert "join_algorithm = 'grace_hash'" in _run_query(server, "datavault", "21")
    assert "join_algorithm = 'hash'" in _run_query(server, "tpch", "21")
    tpchavoc = _run_query(local, "tpchavoc", "5_v8")
    assert "join_algorithm = 'grace_hash'" in tpchavoc
    assert "grace_hash_join_initial_buckets = 8" in tpchavoc
