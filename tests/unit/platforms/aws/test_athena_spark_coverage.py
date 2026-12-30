from __future__ import annotations

import json
import runpy
import sys
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from benchbox.platforms.aws import AthenaSparkAdapter
from tests.utilities.spark_row_counts import answer_row_counts

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


def _adapter() -> AthenaSparkAdapter:
    with (
        patch("benchbox.platforms.aws.athena_spark_adapter.BOTO3_AVAILABLE", True),
        patch("benchbox.platforms.aws.athena_spark_adapter.boto3", MagicMock()),
        patch("benchbox.platforms.aws.athena_spark_adapter.CloudSparkStaging") as mock_staging,
    ):
        mock_staging.from_uri.return_value = MagicMock()
        return AthenaSparkAdapter(compute_resource="wg", s3_staging_dir="s3://bucket/path")


def _benchmark(*tables: str) -> SimpleNamespace:
    return SimpleNamespace(get_table_names=lambda: list(tables))


def test_client_helpers_cache_clients() -> None:
    adapter = _adapter()

    athena_client = MagicMock()
    glue_client = MagicMock()
    s3_client = MagicMock()

    with patch("benchbox.platforms.aws.athena_spark_adapter.boto3") as mock_boto:
        mock_boto.client.side_effect = [athena_client, glue_client, s3_client]
        assert adapter._get_athena_client() is adapter._get_athena_client()
        assert adapter._get_glue_client() is adapter._get_glue_client()
        assert adapter._get_s3_client() is adapter._get_s3_client()


def test_close_clears_session_when_terminate_fails() -> None:
    adapter = _adapter()
    adapter._session_id = "session-1"
    client = MagicMock()
    client.terminate_session.side_effect = RuntimeError("terminate failed")

    with patch.object(adapter, "_get_athena_client", return_value=client):
        adapter.close()

    assert adapter._session_id is None


def test_apply_tuning_configuration_collects_results() -> None:
    adapter = _adapter()
    adapter.apply_primary_keys = MagicMock(return_value={"pk": 1})
    adapter.apply_foreign_keys = MagicMock(return_value={"fk": 1})
    adapter.apply_platform_optimizations = MagicMock(return_value={"opt": 1})

    config = SimpleNamespace(
        scale_factor=10.0,
        primary_keys=["a"],
        foreign_keys=["b"],
        platform_optimizations={"x": 1},
    )
    result = adapter.apply_tuning_configuration(config)

    assert adapter._scale_factor == 10.0
    assert result["primary_keys"] == {"pk": 1}
    assert result["foreign_keys"] == {"fk": 1}
    assert result["platform_optimizations"] == {"opt": 1}


def test_athena_spark_session_states_defined() -> None:
    from benchbox.platforms.aws.athena_spark_adapter import AthenaSparkSessionState

    assert AthenaSparkSessionState.CREATING == "CREATING"
    assert AthenaSparkSessionState.IDLE == "IDLE"
    assert AthenaSparkSessionState.FAILED == "FAILED"
    assert "IDLE" in AthenaSparkSessionState.READY_STATES
    assert "FAILED" in AthenaSparkSessionState.TERMINAL_STATES


def test_athena_spark_calculation_states_defined() -> None:
    from benchbox.platforms.aws.athena_spark_adapter import AthenaSparkCalculationState

    assert AthenaSparkCalculationState.QUEUED == "QUEUED"
    assert AthenaSparkCalculationState.RUNNING == "RUNNING"
    assert AthenaSparkCalculationState.COMPLETED == "COMPLETED"
    assert AthenaSparkCalculationState.FAILED == "FAILED"
    assert AthenaSparkCalculationState.CANCELED == "CANCELED"
    assert "COMPLETED" in AthenaSparkCalculationState.TERMINAL_STATES
    assert "COMPLETED" in AthenaSparkCalculationState.SUCCESS_STATES


def test_wait_for_session_ready_succeeds_on_idle_state() -> None:
    adapter = _adapter()
    adapter._session_id = "sess-1"
    client = MagicMock()
    client.get_session_status.return_value = {"Status": {"State": "IDLE"}}

    with patch.object(adapter, "_get_athena_client", return_value=client):
        adapter._wait_for_session_ready(timeout_seconds=10)

    client.get_session_status.assert_called_once_with(SessionId="sess-1")


def test_wait_for_session_ready_raises_on_failed_state() -> None:
    from benchbox.core.exceptions import ConfigurationError

    adapter = _adapter()
    adapter._session_id = "sess-1"
    client = MagicMock()
    client.get_session_status.return_value = {"Status": {"State": "FAILED", "StateChangeReason": "Out of capacity"}}

    with patch.object(adapter, "_get_athena_client", return_value=client):
        with pytest.raises(ConfigurationError, match="Session failed"):
            adapter._wait_for_session_ready(timeout_seconds=10)


def test_wait_for_session_ready_raises_on_timeout() -> None:
    from benchbox.core.exceptions import ConfigurationError

    adapter = _adapter()
    adapter._session_id = "sess-1"
    client = MagicMock()
    client.get_session_status.return_value = {"Status": {"State": "CREATING"}}

    with (
        patch.object(adapter, "_get_athena_client", return_value=client),
        patch("benchbox.platforms.aws.athena_spark_adapter.elapsed_seconds", return_value=999),
    ):
        with pytest.raises(ConfigurationError, match="timed out"):
            adapter._wait_for_session_ready(timeout_seconds=1)


def test_wait_for_calculation_complete_returns_completed() -> None:
    adapter = _adapter()
    client = MagicMock()
    client.get_calculation_execution_status.return_value = {"Status": {"State": "COMPLETED"}}

    with patch.object(adapter, "_get_athena_client", return_value=client):
        state = adapter._wait_for_calculation_complete("calc-1", timeout_seconds=10)

    assert state == "COMPLETED"


def test_wait_for_calculation_complete_raises_on_timeout() -> None:
    adapter = _adapter()
    client = MagicMock()
    client.get_calculation_execution_status.return_value = {"Status": {"State": "RUNNING"}}

    with (
        patch.object(adapter, "_get_athena_client", return_value=client),
        patch("benchbox.platforms.aws.athena_spark_adapter.elapsed_seconds", return_value=9999),
    ):
        with pytest.raises(RuntimeError, match="timed out"):
            adapter._wait_for_calculation_complete("calc-1", timeout_seconds=1)


def test_get_platform_info_basic_fields() -> None:
    adapter = _adapter()
    info = adapter.get_platform_info()
    assert info["platform"] == "athena-spark"
    assert info["vendor"] == "AWS"
    assert "workgroup" in info


def test_create_connection_reuses_existing_session() -> None:
    adapter = _adapter()
    adapter._session_id = "existing-session"
    client = MagicMock()
    client.get_session_status.return_value = {"Status": {"State": "IDLE"}}

    with patch.object(adapter, "_get_athena_client", return_value=client):
        result = adapter.create_connection()

    assert result["session_id"] == "existing-session"
    assert result["status"] == "connected"


def test_create_connection_starts_new_session() -> None:
    adapter = _adapter()
    client = MagicMock()
    client.start_session.return_value = {"SessionId": "new-session", "State": "CREATING"}
    client.get_session_status.return_value = {"Status": {"State": "IDLE"}}

    with (
        patch.object(adapter, "_get_athena_client", return_value=client),
        patch.object(adapter, "_wait_for_session_ready"),
    ):
        result = adapter.create_connection()

    assert result["session_id"] == "new-session"


def test_create_connection_raises_on_client_error() -> None:
    from benchbox.core.exceptions import ConfigurationError

    adapter = _adapter()
    client = MagicMock()

    client.start_session.side_effect = type(
        "ClientError",
        (Exception,),
        {"response": {"Error": {"Code": "InvalidRequestException", "Message": "workgroup not spark-enabled"}}},
    )()

    with (
        patch.object(adapter, "_get_athena_client", return_value=client),
        pytest.raises(Exception),
    ):
        adapter.create_connection()


def test_create_schema_database_already_exists() -> None:
    adapter = _adapter()
    glue = MagicMock()
    glue.get_database.return_value = {"Database": {"Name": "benchbox"}}
    glue.exceptions.EntityNotFoundException = type("ENFE", (Exception,), {})

    with patch.object(adapter, "_get_glue_client", return_value=glue):
        adapter.create_schema(_benchmark(), None)

    glue.create_database.assert_not_called()


def test_create_schema_creates_database_when_missing() -> None:
    adapter = _adapter()
    glue = MagicMock()
    glue.exceptions.EntityNotFoundException = type("ENFE", (Exception,), {})
    glue.get_database.side_effect = glue.exceptions.EntityNotFoundException("not found")

    with patch.object(adapter, "_get_glue_client", return_value=glue):
        adapter.create_schema(_benchmark(), None)

    glue.create_database.assert_called_once()


def test_submit_calculation_raises_without_session() -> None:
    from benchbox.core.exceptions import ConfigurationError

    adapter = _adapter()
    with pytest.raises(ConfigurationError, match="No active session"):
        adapter._submit_calculation("SELECT 1")


def test_submit_calculation_with_wait() -> None:
    adapter = _adapter()
    adapter._session_id = "sess-1"
    client = MagicMock()
    client.start_calculation_execution.return_value = {
        "CalculationExecutionId": "calc-1",
        "State": "RUNNING",
    }

    with (
        patch.object(adapter, "_get_athena_client", return_value=client),
        patch.object(adapter, "_wait_for_calculation_complete", return_value="COMPLETED") as mock_wait,
    ):
        calc_id, state = adapter._submit_calculation("SELECT 1", wait_for_completion=True)

    assert calc_id == "calc-1"
    assert state == "COMPLETED"
    mock_wait.assert_called_once_with("calc-1")


def test_submit_calculation_rejects_database_variable_substitution() -> None:
    from benchbox.core.exceptions import ConfigurationError

    adapter = _adapter()
    adapter._session_id = "sess-1"
    adapter.database = "${spark:namespace}"
    client = MagicMock()

    with (
        patch.object(adapter, "_get_athena_client", return_value=client),
        pytest.raises(ConfigurationError, match="variable substitution"),
    ):
        adapter._submit_calculation("SELECT 1", wait_for_completion=False)

    client.start_calculation_execution.assert_not_called()


def test_submit_calculation_python_code_type() -> None:
    adapter = _adapter()
    adapter._session_id = "sess-1"
    client = MagicMock()
    client.start_calculation_execution.return_value = {
        "CalculationExecutionId": "calc-2",
        "State": "COMPLETED",
    }

    with patch.object(adapter, "_get_athena_client", return_value=client):
        calc_id, state = adapter._submit_calculation("print('hello')", code_type="PYTHON", wait_for_completion=False)

    assert calc_id == "calc-2"
    call_code = client.start_calculation_execution.call_args[1]["CodeBlock"]
    assert "print('hello')" in call_code
    assert "spark.sql" not in call_code


def test_get_calculation_result_rejects_summary_without_stdout() -> None:
    adapter = _adapter()
    client = MagicMock()
    client.get_calculation_execution.return_value = {"Result": {"ResultS3Uri": "s3://bucket/results/calc.json"}}

    with (
        patch.object(adapter, "_get_athena_client", return_value=client),
        pytest.raises(RuntimeError, match="Missing Athena Spark stdout"),
    ):
        adapter._get_calculation_result("calc-1")


def test_get_calculation_result_uses_stdout() -> None:
    adapter = _adapter()
    client = MagicMock()
    client.get_calculation_execution.return_value = {"Result": {"StdOutS3Uri": "s3://bucket/stdout/calc.txt"}}

    with (
        patch.object(adapter, "_get_athena_client", return_value=client),
        patch.object(adapter, "_fetch_results_from_s3", return_value=[{"output": "hello"}]) as mock_fetch,
    ):
        results = adapter._get_calculation_result("calc-1")

    assert len(results) == 1
    mock_fetch.assert_called_once_with("s3://bucket/stdout/calc.txt")


def test_get_calculation_result_propagates_permission_error() -> None:
    adapter = _adapter()
    client = MagicMock()
    client.get_calculation_execution.side_effect = PermissionError("metadata denied")

    with (
        patch.object(adapter, "_get_athena_client", return_value=client),
        pytest.raises(PermissionError, match="metadata denied"),
    ):
        adapter._get_calculation_result("calc-1")


def test_fetch_results_from_s3_parses_json_lines() -> None:
    adapter = _adapter()
    s3 = MagicMock()
    content = (
        b'Athena log\nBENCHBOX_SCHEMA ["z","a"]\n'
        b'BENCHBOX_ROW {"a":1,"z":null}\nBENCHBOX_ROW {"z":2,"a":null}\nBENCHBOX_COMPLETE rows 2\n'
    )
    s3.get_object.return_value = {"Body": MagicMock(read=lambda: content)}

    with patch.object(adapter, "_get_s3_client", return_value=s3):
        results = adapter._fetch_results_from_s3("s3://bucket/key/data.json")

    assert [list(row.items()) for row in results] == [[("z", None), ("a", 1)], [("z", 2), ("a", None)]]


@pytest.mark.parametrize(
    "content",
    [
        b"logs only\n",
        b'BENCHBOX_ROW {"a":1}\n',
        b"BENCHBOX_COMPLETE rows 0\n",
        b'BENCHBOX_SCHEMA ["a"]\n',
        b'BENCHBOX_SCHEMA ["a"]\nBENCHBOX_COMPLETE rows 1\n',
        b'BENCHBOX_SCHEMA ["a"]\nBENCHBOX_COMPLETE command\n',
        b'BENCHBOX_SCHEMA ["a"]\nBENCHBOX_SCHEMA ["a"]\nBENCHBOX_COMPLETE rows 0\n',
        b'BENCHBOX_SCHEMA ["a"]\nBENCHBOX_COMPLETE rows 0\nBENCHBOX_ROW {"a":1}\n',
        b"BENCHBOX_COMPLETE command\nBENCHBOX_COMPLETE command\n",
        b'BENCHBOX_SCHEMA ["a","a"]\nBENCHBOX_COMPLETE rows 0\n',
        b'BENCHBOX_SCHEMA ["a",1]\nBENCHBOX_COMPLETE rows 0\n',
        b"BENCHBOX_SCHEMA {}\nBENCHBOX_COMPLETE rows 0\n",
        b"BENCHBOX_SCHEMA []\nBENCHBOX_COMPLETE rows 0\n",
        b'BENCHBOX_SCHEMA ["a"]\nBENCHBOX_ROW {}\nBENCHBOX_COMPLETE rows 1\n',
        b'BENCHBOX_SCHEMA ["a"]\nBENCHBOX_ROW [null]\nBENCHBOX_COMPLETE rows 1\n',
        b'BENCHBOX_SCHEMA ["a"]\nBENCHBOX_ROW {"a":1,"a":2}\nBENCHBOX_COMPLETE rows 1\n',
        b'BENCHBOX_SCHEMA ["a"]\nBENCHBOX_ROW {"a":NaN}\nBENCHBOX_COMPLETE rows 1\n',
        b'BENCHBOX_SCHEMA ["a"]\nBENCHBOX_ROW {"a":null,"b":2}\nBENCHBOX_COMPLETE rows 1\n',
        b'BENCHBOX_SCHEMA ["a"]\nBENCHBOX_ROW {\nBENCHBOX_COMPLETE rows 1\n',
        b'BENCHBOX_SCHEMA ["a"]\nBENCHBOX_ROW\nBENCHBOX_COMPLETE rows 0\n',
    ],
)
def test_fetch_results_from_s3_rejects_corrupt_output(content) -> None:
    adapter = _adapter()
    s3 = MagicMock()
    s3.get_object.return_value = {"Body": MagicMock(read=lambda: content)}

    with (
        patch.object(adapter, "_get_s3_client", return_value=s3),
        pytest.raises(RuntimeError, match="Athena Spark"),
    ):
        adapter._fetch_results_from_s3("s3://bucket/key/data.txt")


def test_fetch_results_from_s3_propagates_permission_error() -> None:
    adapter = _adapter()
    s3 = MagicMock()
    s3.get_object.side_effect = PermissionError("stdout denied")

    with (
        patch.object(adapter, "_get_s3_client", return_value=s3),
        pytest.raises(PermissionError, match="stdout denied"),
    ):
        adapter._fetch_results_from_s3("s3://bucket/key/stdout")


@pytest.mark.parametrize("case", ["rows", "empty", "ddl", "missing-stdout", "read-denied"])
def test_execute_query_decodes_uploaded_calculation_stdout(case, capsys, tmp_path) -> None:
    adapter = _adapter()
    adapter._session_id = "sess-1"
    adapter.database = "name'\"`\\💡"
    athena = MagicMock()
    s3 = MagicMock()
    spark = MagicMock()
    frame = spark.sql.return_value
    frame.columns = [] if case == "ddl" else ["z", "value", "text", "a"]
    functions = MagicMock()
    functions.struct.side_effect = lambda field: field
    functions.to_json.side_effect = lambda fields, options: (fields, options)
    value = Decimal("9007199254740992.17")
    text = "text'\"\\\u2028"
    times = [datetime(2026, 1, 1, microsecond=us) for us in (123001, 123999)]
    rows = [] if case == "empty" else [(None, value, text, None)] * 100 + [(t, None, None, t) for t in times]

    def select(projection):
        fields, options = projection
        assert fields == "*"

        def encode(name, cell):
            if isinstance(cell, datetime):
                key = "timestampFormat" if name == "z" else "timestampNTZFormat"
                precision = "microseconds" if "SSSSSS" in options.get(key, "") else "milliseconds"
                return json.dumps(cell.isoformat(timespec=precision))
            return str(cell) if isinstance(cell, Decimal) else json.dumps(cell, ensure_ascii=False)

        def generate_json():
            for row in rows:
                fields = (
                    json.dumps(name) + ":" + encode(name, cell)
                    for name, cell in zip(frame.columns, row, strict=True)
                    if cell is not None or options.get("ignoreNullFields") == "false"
                )
                yield ("{" + ",".join(fields) + "}",)

        return SimpleNamespace(toLocalIterator=generate_json)

    frame.select.side_effect = select
    athena.get_calculation_execution_status.return_value = {"Status": {"State": "COMPLETED"}}
    athena.get_calculation_execution.return_value = {
        "Result": {"StdOutS3Uri": "s3://bucket/stdout", "ResultS3Uri": "s3://bucket/summary"}
    }

    if case == "missing-stdout":
        del athena.get_calculation_execution.return_value["Result"]["StdOutS3Uri"]

    def start_calculation(**kwargs):
        script = tmp_path / "calculation.py"
        script.write_text(kwargs["CodeBlock"], encoding="utf-8")
        with patch.dict(sys.modules, {"pyspark.sql": SimpleNamespace(functions=functions)}):
            runpy.run_path(str(script), init_globals={"spark": spark})
        return {"CalculationExecutionId": "calc-1", "State": "COMPLETED"}

    def get_object(**kwargs):
        assert kwargs["Key"] == "stdout"
        if case == "read-denied":
            raise PermissionError("stdout denied")
        return {"Body": MagicMock(read=lambda: capsys.readouterr().out.encode())}

    athena.start_calculation_execution.side_effect = start_calculation
    s3.get_object.side_effect = get_object
    query = "CREATE TABLE t (value DECIMAL(20,2))" if case == "ddl" else "SELECT 'it''s 💡\n\\', value FROM t"
    with (
        patch.object(adapter, "_get_athena_client", return_value=athena),
        patch.object(adapter, "_get_s3_client", return_value=s3),
    ):
        result = adapter.execute_query(None, query, "q1")

    assert [call.args for call in spark.sql.call_args_list] == [("USE `name'\"``\\💡`",), (query,)]
    if case == "read-denied":
        assert result["status"] == "FAILED"
        assert "stdout denied" in result["error"]
    elif case == "missing-stdout":
        assert result["status"] == "FAILED"
        assert "Missing Athena Spark stdout" in result["error"]
    else:
        assert result["status"] == "SUCCESS"
        expected = (
            [
                [
                    (name, cell.isoformat() if isinstance(cell, datetime) else cell)
                    for name, cell in zip(frame.columns, row, strict=True)
                ]
                for row in rows
            ]
            if case == "rows"
            else []
        )
        assert [list(row.items()) for row in result["results"]] == expected
    if case == "ddl":
        frame.select.assert_not_called()


def test_load_data_returns_counted_rows_and_uploaded_uris(tmp_path) -> None:
    adapter = _adapter()
    adapter._session_id = "sess-1"
    adapter._staging = MagicMock()
    adapter._staging.stage_dataset.return_value = {"lineitem": "s3://bucket/path/fp/lineitem/"}

    with (
        patch.object(adapter, "execute_query", side_effect=answer_row_counts({"lineitem": 60175})),
        patch.object(adapter, "_run_spark_ddl"),
    ):
        stats, _, metadata = adapter.load_data(_benchmark("lineitem"), None, tmp_path)

    assert stats == {"lineitem": 60175}
    assert metadata == {"table_uris": {"lineitem": "s3://bucket/path/fp/lineitem/"}}


def test_load_data_raises_on_missing_dir() -> None:
    from benchbox.core.exceptions import ConfigurationError

    adapter = _adapter()
    with pytest.raises(ConfigurationError, match="Source directory not found"):
        adapter.load_data(_benchmark("lineitem"), None, "/nonexistent/path")


def test_execute_query_returns_results() -> None:
    adapter = _adapter()
    adapter._session_id = "sess-1"

    with (
        patch.object(adapter, "_submit_calculation", return_value=("calc-1", "COMPLETED")),
        patch.object(adapter, "_get_calculation_result", return_value=[{"x": 42}]),
    ):
        result = adapter.execute_query(None, "SELECT 42 as x", "q1")

    assert result["status"] == "SUCCESS"
    assert result["results"] == [{"x": 42}]
    assert adapter._query_count == 1


def test_execute_query_raises_on_failed_state() -> None:
    adapter = _adapter()
    adapter._session_id = "sess-1"

    with patch.object(adapter, "_submit_calculation", return_value=("calc-1", "FAILED")):
        result = adapter.execute_query(None, "SELECT 1", "q1")

    assert result["status"] == "FAILED"
    assert "calculation failed" in result["error"]


def test_close_logs_execution_time() -> None:
    adapter = _adapter()
    adapter._total_execution_time_seconds = 15.0
    adapter.close()


def test_add_cli_arguments_registers_options() -> None:
    from benchbox.platforms.aws import AthenaSparkAdapter

    parser = MagicMock()
    group = MagicMock()
    parser.add_argument_group.return_value = group
    AthenaSparkAdapter.add_cli_arguments(parser)
    assert group.add_argument.call_count >= 5


def test_from_config_creates_adapter() -> None:
    from benchbox.platforms.aws import AthenaSparkAdapter

    config = {"compute_resource": "my-wg", "s3_staging_dir": "s3://bucket/path", "region": "us-west-2"}
    adapter = AthenaSparkAdapter.from_config(config)
    assert adapter.workgroup == "my-wg"
    assert adapter.region == "us-west-2"


def test_apply_tuning_configuration_sets_scale_factor() -> None:
    adapter = _adapter()
    config = SimpleNamespace(
        scale_factor=2.5,
        primary_keys=None,
        foreign_keys=None,
        platform_optimizations=None,
    )
    result = adapter.apply_tuning_configuration(config)
    assert adapter._scale_factor == 2.5
    assert result == {}


def test_get_target_dialect_returns_spark() -> None:
    adapter = _adapter()
    assert adapter.get_target_dialect() == "spark"
