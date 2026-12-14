from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from benchbox.cli.config import ConfigManager
from benchbox.core.exceptions import ConfigurationError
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
        entry
        for entry in adapter._applied_tuning_ledger.statements
        if not entry.statement.startswith("query compatibility")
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
    assert "SET join_default_strictness = 'ALL'" in statements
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
    assert adapter._applied_tuning_ledger.applied_ledger_hash() is None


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


def _run_result(adapter: ClickHouseAdapter, connection: Mock, sql: str, query_id: str = "7") -> dict:
    return adapter.execute_query(connection, sql, query_id, benchmark_type="datavault", validate_row_count=False)


_Q7_SETTINGS = {"datavault": {"7": {"query_plan_optimize_join_order_limit": 0}}}


def test_rejected_user_session_setting_fails_configuration():
    adapter = _adapter("server", _config(clickhouse_settings={"max_threads": 2, "join_algorithm": "secret-value"}))
    raw = Mock()

    def execute(statement, *args, **kwargs):
        if statement.startswith("SET join_algorithm"):
            raise RuntimeError("unknown value secret-value")
        return []

    raw.execute.side_effect = execute

    with pytest.raises(ConfigurationError) as caught:
        adapter.configure_for_benchmark(adapter._session_recording_connection(raw), "tpch")

    assert "join_algorithm" in str(caught.value)
    assert "secret-value" not in str(caught.value)
    assert "SET join_algorithm = 'secret-value'" not in _executed_tuning(adapter)
    failed = [entry for entry in adapter._applied_tuning_ledger.statements if entry.status == "failed"]
    assert len(failed) == 1
    assert "secret-value" not in str(failed[0].to_dict())


def test_rejected_harness_default_tuning_setting_stays_a_warning(caplog):
    adapter = _adapter("server", _config())
    raw = Mock()

    def execute(statement, *args, **kwargs):
        if statement.startswith("SET optimize_aggregation_in_order"):
            raise RuntimeError("unknown setting")
        return []

    raw.execute.side_effect = execute

    adapter.configure_for_benchmark(adapter._session_recording_connection(raw), "tpch")
    assert "Failed to set optimize_aggregation_in_order" in caplog.text


@pytest.mark.parametrize("mode", ["server", "local"])
def test_predicate_expression_setting_is_not_forced_but_can_be_tuned(mode):
    baseline = _adapter(mode, _config(), tuning_enabled=False)
    assert not any("enable_optimize_predicate_expression" in s for s in _configure(baseline))

    tuned = _adapter(mode, _config(clickhouse_settings={"enable_optimize_predicate_expression": 0}))

    assert "SET enable_optimize_predicate_expression = 0" in _configure(tuned)


@pytest.mark.parametrize(
    "sql",
    [
        "(SELECT 1)",
        "SELECT 1; (SELECT 2)",
        "CREATE TABLE t (a Int8) ENGINE = Memory",
        "INSERT INTO t SELECT 1; SELECT count() FROM t",
    ],
)
def test_unattached_query_settings_fail_before_execution(sql):
    adapter = _adapter("server", _config(clickhouse_query_settings=_Q7_SETTINGS))
    connection = Mock()

    result = _run_result(adapter, connection, sql)

    assert result["status"] == "FAILED"
    assert "query_plan_optimize_join_order_limit" in result["error"]
    connection.execute.assert_not_called()
    assert [entry.status for entry in _query_entries(adapter)] == ["failed"]
    assert adapter._applied_tuning_ledger.applied_ledger_hash() is None
    assert adapter._applied_tuning_ledger.tuning_statements == []


def test_untargeted_unsupported_shape_still_runs():
    adapter = _adapter("server", _config(clickhouse_query_settings=_Q7_SETTINGS))
    connection = Mock()
    connection.execute.return_value = [(1,)]

    assert _run_result(adapter, connection, "(SELECT 1)", "8")["status"] == "SUCCESS"
    assert not adapter._applied_tuning_ledger.statements


@pytest.mark.parametrize("operation", ["UNION ALL", "INTERSECT DISTINCT", "EXCEPT DISTINCT"])
@pytest.mark.parametrize("tuned", [False, True])
def test_set_queries_merge_existing_settings_before_execution(operation, tuned):
    adapter = _adapter("server", _config(clickhouse_query_settings=_Q7_SETTINGS), tuning_enabled=tuned)
    raw = Mock()
    raw.execute.return_value = [(1,)]
    sql = f"SELECT 1 {operation} SELECT 2 SETTINGS max_threads = 4, query_plan_optimize_join_order_limit = 10"

    result = _run_result(adapter, raw, sql)

    assert result["status"] == "SUCCESS"
    executed = raw.execute.call_args_list[0].args[0]
    assert executed.count("SETTINGS") == 1
    assert "max_threads = 4" in executed and "joined_subquery_requires_alias = 0" in executed
    assert executed.count("query_plan_optimize_join_order_limit") == 1
    assert f"query_plan_optimize_join_order_limit = {0 if tuned else 10}" in executed


@pytest.mark.parametrize("mode", ["server", "local"])
@pytest.mark.parametrize("setting", ["join_use_nulls", "join_default_strictness"])
def test_required_join_setting_rejection_stops_setup(mode, setting):
    adapter = _adapter(mode, None)
    raw = Mock()

    def execute(sql):
        if sql.startswith(f"SET {setting}"):
            raise RuntimeError("readonly")
        return []

    raw.execute.side_effect = execute
    with pytest.raises(ConfigurationError, match=setting):
        adapter.configure_for_benchmark(adapter._session_recording_connection(raw), "tpch")
    ledger = adapter._applied_tuning_ledger
    assert [(s.statement, s.status) for s in ledger.statements if s.error] == [(f"SET {setting}", "failed")]
    assert ledger.snapshot() == (0, 1, 0)
    assert ledger.overall_status(tuning_enabled=True, has_config=True) == "failed"


def test_optional_setup_failure_does_not_fail_tuning():
    adapter = _adapter("server", None, tuning_enabled=False)
    raw = Mock()

    def execute(sql):
        if sql.startswith("SET allow_experimental_correlated_subqueries"):
            raise RuntimeError("unsupported")
        return []

    raw.execute.side_effect = execute
    adapter.configure_for_benchmark(adapter._session_recording_connection(raw), "tpch")
    ledger = adapter._applied_tuning_ledger
    assert ledger.snapshot() == (0, 1, 0)
    assert ledger.overall_status(tuning_enabled=True, has_config=True) == "noop"


@pytest.mark.parametrize(
    "sql", ["SET join_default_strictness = 'ANY'; SELECT 1", "SELECT 1 SETTINGS join_default_strictness = 'ANY'"]
)
def test_workload_cannot_change_default_join_cardinality(sql):
    adapter = _adapter("server", None, tuning_enabled=False)
    raw = Mock()
    result = _run_result(adapter, raw, sql)
    assert result["status"] == "FAILED" and "join_default_strictness" in result["error"]
    raw.execute.assert_not_called()


def test_multipart_settings_inherit_base_and_prefer_specific_values():
    settings = {"39": {"max_threads": 2, "join_algorithm": "hash"}, "39b": {"max_threads": 3}}
    adapter = _adapter("server", _config(clickhouse_query_settings={"tpcds": settings}))
    first = _run_query(adapter, "tpcds", "39a")
    second = _run_query(adapter, "tpcds", "39b")
    assert "max_threads = 2" in first and "max_threads = 3" in second
    assert all("join_algorithm = 'hash'" in query for query in (first, second))


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1 SETTINGS join_use_nulls = 0",
        "SELECT 1 SETTINGS join_use_nulls = FALSE",
        "SELECT 1 SETTINGS join_use_nulls = +0",
        "SELECT 1 SETTINGS profile = 'default'",
        "SET profile = 'default'; SELECT 1",
        r"SELECT 1 SETTINGS `join\x5fuse_nulls` = 0",
        r"SET `join_use\x5fnulls` = 0; SELECT 1",
        "SET max_threads = 2, join_use_nulls = 0; SELECT 1",
        "SELECT 1; SET join_use_nulls = '0'",
        "SELECT * FROM (SELECT 1 SETTINGS join_use_nulls = 0)",
    ],
)
def test_conflicting_join_semantics_rejected_before_execution(sql):
    adapter = _adapter("server", None, tuning_enabled=False)
    adapter._applied_tuning_ledger = None
    raw = Mock()
    result = _run_result(adapter, raw, sql)
    assert result["status"] == "FAILED"
    assert "join_use_nulls" in result["error"]
    assert result["execution_time_seconds"] == 0
    raw.execute.assert_not_called()


@pytest.mark.parametrize("enabled", ["1", "01", "TRUE", "+1"])
def test_explicit_null_joins_and_signed_ratio_reach_execution(enabled):
    ratio = "max_bytes_ratio_before_external_group_by"
    adapter = _adapter("server", _config(clickhouse_query_settings={"datavault": {"7": {ratio: -0.0}}}))
    raw = Mock()
    raw.execute.return_value = [(1,)]
    result = _run_result(adapter, raw, f"SELECT 1 SETTINGS join_use_nulls = {enabled}")
    assert result["status"] == "SUCCESS"
    assert f"{ratio} = -0.0" in raw.execute.call_args_list[0].args[0]
    assert adapter._applied_tuning_ledger.applied_ledger_hash()


@pytest.mark.parametrize("row_count", [True, False])
def test_validation_failure_excludes_query_settings_from_hash(row_count):
    adapter = _adapter("server", _config(clickhouse_query_settings=_Q7_SETTINGS))
    raw = Mock()
    raw.execute.return_value = [(1,)]
    invalid = Mock(is_valid=False, expected_row_count=2, error_message="wrong count")

    def reject(result, query_id, rows):
        result.update(status="FAILED", error="wrong values")

    with (
        patch.object(adapter, "_validate_row_count_and_log", return_value=invalid),
        patch.object(adapter, "_apply_result_validation", side_effect=reject),
    ):
        result = adapter.execute_query(raw, "SELECT 1", "7", benchmark_type="datavault", validate_row_count=row_count)
    assert result["status"] == "FAILED"
    assert result["error"] == ("wrong count" if row_count else "wrong values")
    assert [entry.status for entry in _query_entries(adapter)] == ["failed"]
    assert adapter._applied_tuning_ledger.applied_ledger_hash() is None


def test_rewrite_failure_does_not_change_applied_hash():
    adapter = _adapter("server", _config(clickhouse_query_settings=_Q7_SETTINGS))
    with patch(
        "benchbox.platforms.clickhouse.workload.rewrite_query_for_clickhouse", side_effect=ValueError("private")
    ):
        result = _run_result(adapter, Mock(), "SELECT 1")
    assert result["status"] == "FAILED"
    assert "private" not in result["error"]
    assert adapter._applied_tuning_ledger.applied_ledger_hash() is None


def test_rejected_explicit_thread_limit_fails_configuration():
    adapter = _adapter("server", _config(), tuning_enabled=False)
    adapter.platform_config["max_threads"] = adapter.max_threads = 2
    raw = Mock()

    def execute(sql):
        if sql.startswith("SET max_threads"):
            raise RuntimeError("denied")
        return []

    raw.execute.side_effect = execute
    with pytest.raises(ConfigurationError, match="max_threads"):
        adapter.configure_for_benchmark(raw, "tpch")


def test_rejected_query_is_recorded_as_failed_not_applied():
    adapter = _adapter("server", _config(clickhouse_query_settings=_Q7_SETTINGS))
    connection = Mock()
    connection.execute.side_effect = RuntimeError("unknown setting")

    result = _run_result(adapter, connection, "SELECT 1")

    assert result["status"] == "FAILED"
    assert [entry.status for entry in _query_entries(adapter)] == ["failed"]
    assert adapter._applied_tuning_ledger.applied_ledger_hash() is None
    assert adapter._applied_tuning_ledger.tuning_statements == []


def test_multi_statement_records_settings_only_after_every_statement_succeeds():
    adapter = _adapter("server", _config(clickhouse_query_settings=_Q7_SETTINGS))
    failing = Mock()
    failing.execute.side_effect = [[(1,)], RuntimeError("boom")]

    assert _run_result(adapter, failing, "SELECT 1; SELECT 2")["status"] == "FAILED"
    assert [entry.status for entry in _query_entries(adapter)] == ["failed"]
    assert adapter._applied_tuning_ledger.applied_ledger_hash() is None

    passing = Mock()
    passing.execute.return_value = [(1,)]

    assert _run_result(adapter, passing, "SELECT 1; SELECT 2")["status"] == "SUCCESS"
    assert all("query_plan_optimize_join_order_limit = 0" in c.args[0] for c in passing.execute.call_args_list[:2])
    assert [entry.status for entry in _query_entries(adapter)] == ["failed", EXECUTED]


def test_arrow_execution_records_settings_only_after_success():
    import pyarrow as pa

    adapter = _adapter("local", _config(clickhouse_query_settings=_Q7_SETTINGS))
    adapter.fetch_mode = "arrow"
    failing = Mock()
    failing.execute_arrow.side_effect = RuntimeError("boom")

    assert _run_result(adapter, failing, "SELECT 1")["status"] == "FAILED"
    assert [entry.status for entry in _query_entries(adapter)] == ["failed"]
    assert adapter._applied_tuning_ledger.applied_ledger_hash() is None

    passing = Mock()
    passing.execute_arrow.return_value = pa.table({"a": [1]})

    assert _run_result(adapter, passing, "SELECT 1")["status"] == "SUCCESS"
    assert "query_plan_optimize_join_order_limit = 0" in passing.execute_arrow.call_args.args[0]
    assert [entry.status for entry in _query_entries(adapter)] == ["failed", EXECUTED]
