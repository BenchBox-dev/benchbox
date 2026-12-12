import logging
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from benchbox.platforms.clickhouse import ClickHouseAdapter

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


@pytest.fixture(autouse=True)
def clickhouse_dependencies():

    with patch("benchbox.platforms.clickhouse.adapter.check_platform_dependencies", return_value=(True, [])):
        yield


class TestClickHouseAdapter:
    @patch("benchbox.platforms.clickhouse.setup.ClickHouseClient")
    def test_execute_query_success(self, mock_client_class):
        mock_client = Mock()
        mock_client_class.return_value = mock_client
        mock_client.execute.return_value = [[1, "test"], [2, "test2"]]

        adapter = ClickHouseAdapter(_deployment_selector="server")
        connection = adapter.create_connection()

        result = adapter.execute_query(connection, "SELECT * FROM test", "q1")

        assert result["query_id"] == "q1"
        assert result["status"] == "SUCCESS"
        assert result["rows_returned"] == 2
        assert result["first_row"] == [1, "test"]
        assert isinstance(result["execution_time_seconds"], float)


class TestClickHouseWorkloadCoverage:
    @staticmethod
    def _adapter(deployment_mode: str = "server") -> ClickHouseAdapter:
        adapter = ClickHouseAdapter.__new__(ClickHouseAdapter)
        adapter.deployment_mode = deployment_mode
        adapter.fetch_mode = "rows"
        logger = logging.getLogger(f"benchbox.tests.clickhouse.{deployment_mode}")
        logger.debug = Mock()
        adapter.logger = logger
        adapter.verbose_enabled = False
        adapter.very_verbose = False
        adapter.log_verbose = Mock()
        adapter.log_very_verbose = Mock()
        return adapter

    @pytest.mark.parametrize(
        ("deployment_mode", "benchmark_type", "query_id"),
        [
            ("server", "datavault", "5"),
            ("server", "datavault", "21"),
            ("server", "tpch", "21"),
            ("server", "tpch", "Q21"),
            ("server", "tpchavoc", "5_v7"),
            ("local", "tpchavoc", "5_v8"),
        ],
    )
    @pytest.mark.parametrize("tuning_enabled", [True, False])
    def test_formerly_pinned_queries_run_at_vendor_defaults_and_record_no_harness_settings(
        self, deployment_mode, benchmark_type, query_id, tuning_enabled
    ):
        from benchbox.core.tuning.applied_ledger import AppliedTuningLedger

        adapter = self._adapter(deployment_mode=deployment_mode)
        adapter.tuning_enabled = tuning_enabled
        adapter._applied_tuning_ledger = AppliedTuningLedger()
        connection = Mock()
        connection.execute.return_value = [(1,)]

        adapter.execute_query(connection, "SELECT 1", query_id, benchmark_type=benchmark_type, validate_row_count=False)

        statement = connection.execute.call_args_list[0].args[0]
        assert "join_algorithm" not in statement
        assert "query_plan_optimize_join_order_limit" not in statement
        assert not any(
            "join_algorithm" in entry.statement or "join_order" in entry.statement
            for entry in adapter._applied_tuning_ledger.statements
        )

    @pytest.mark.parametrize("deployment_mode", ["server", "local"])
    def test_joined_subquery_alias_setting_is_a_recorded_harness_entry(self, deployment_mode):
        from benchbox.core.tuning.applied_ledger import HARNESS_DEFAULT, AppliedTuningLedger

        adapter = self._adapter(deployment_mode=deployment_mode)
        adapter._applied_tuning_ledger = AppliedTuningLedger()
        connection = Mock()
        connection.execute.return_value = [(1,)]

        for query_id in ("1", "2"):
            adapter.execute_query(connection, "SELECT 1", query_id, benchmark_type="tpch", validate_row_count=False)

        recorded = [
            entry
            for entry in adapter._applied_tuning_ledger.statements
            if "joined_subquery_requires_alias = 0" in entry.statement
        ]
        assert len(recorded) == 1
        assert recorded[0].status == HARNESS_DEFAULT
        assert recorded[0].mechanism == "harness_required"

    @pytest.mark.parametrize(
        ("mode", "unvalidated", "expected_status"),
        [("exact", False, "PASSED"), ("skip", False, "SKIPPED"), ("skip", True, "UNVALIDATED")],
    )
    def test_execute_query_adds_row_count_validation_metadata(self, mode, unvalidated, expected_status):
        adapter = self._adapter()
        adapter.verbose_enabled = True
        adapter.very_verbose = True
        connection = Mock()
        connection.execute.return_value = [(1,)]

        validation_result = SimpleNamespace(
            is_valid=True,
            warning_message="expected row count unavailable",
            error_message=None,
            expected_row_count=None,
            unvalidated=unvalidated,
            validation_mode=mode,
        )

        with patch("benchbox.core.validation.query_validation.QueryValidator") as validator_cls:
            validator_cls.return_value.validate_query_result.return_value = validation_result
            result = adapter.execute_query(
                connection,
                "SELECT * FROM orders",
                "Q1",
                benchmark_type="tpch",
                scale_factor=1.0,
            )

        assert result["status"] == "SUCCESS"
        assert result["row_count_validation"]["status"] == expected_status
        assert result["row_count_validation"].get("warning") == (
            None if expected_status == "PASSED" else "expected row count unavailable"
        )
        first_call = connection.execute.call_args_list[0]
        assert first_call.args == ("SELECT * FROM orders SETTINGS joined_subquery_requires_alias = 0",)
        assert first_call.kwargs["query_id"]

    def test_execute_query_error_capture_falls_back_when_str_is_empty(self):
        adapter = self._adapter()
        connection = Mock()
        connection.execute.side_effect = RuntimeError()

        result = adapter.execute_query(connection, "SELECT 1", "Q_empty")

        assert result["status"] == "FAILED"
        assert result["error"]
        assert result["error_type"] == "RuntimeError"

    def test_execute_query_records_a_within_tolerance_count_as_skipped_so_the_bundle_exports(self):
        from benchbox.core.expected_results.models import ValidationMode
        from benchbox.core.results.query_execution import normalize_row_count_validation

        adapter = self._adapter()
        connection = Mock()
        connection.execute.return_value = [(1,)] * 18233
        validation_result = SimpleNamespace(
            is_valid=True,
            warning_message=None,
            error_message=None,
            expected_row_count=18314,
            unvalidated=False,
            validation_mode=ValidationMode.LOOSE,
        )

        with patch("benchbox.core.validation.query_validation.QueryValidator") as validator_cls:
            validator_cls.return_value.validate_query_result.return_value = validation_result
            result = adapter.execute_query(connection, "SELECT 1", "Q13", benchmark_type="tpch", scale_factor=1.0)

        record = result["row_count_validation"]
        assert record["status"] == "SKIPPED"
        assert "18314" in record["warning"].replace(",", "")
        assert normalize_row_count_validation(record, rows_returned=18233)["status"] == "SKIPPED"

    def test_execute_query_error_message_capture_preserves_exception_text(self):
        adapter = self._adapter()
        connection = Mock()
        driver_error = (
            "ClickHouse local query failed: Code: 47. DB::Exception: "
            "Unknown expression identifier `foo_invalid`. (UNKNOWN_IDENTIFIER)"
        )
        connection.execute.side_effect = RuntimeError(driver_error)

        result = adapter.execute_query(connection, "SELECT foo_invalid", "Q_err")

        assert result["status"] == "FAILED"
        assert result["error"] == driver_error
        assert "UNKNOWN_IDENTIFIER" in result["error"]
        assert result["error_type"] == "RuntimeError"
