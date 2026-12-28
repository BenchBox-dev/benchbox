from __future__ import annotations

import ast
import json
import runpy
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from benchbox.core.exceptions import ConfigurationError

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


@pytest.fixture
def adapter():
    with (
        patch("benchbox.platforms.aws.emr_serverless_adapter.BOTO3_AVAILABLE", True),
        patch("benchbox.platforms.aws.emr_serverless_adapter.boto3", MagicMock()),
        patch("benchbox.platforms.aws.emr_serverless_adapter.CloudSparkStaging") as mock_staging,
    ):
        mock_staging.from_uri.return_value = MagicMock()
        from benchbox.platforms.aws import EMRServerlessAdapter

        yield EMRServerlessAdapter(
            compute_resource="app-123",
            s3_staging_dir="s3://bucket/prefix/",
            execution_role_arn="arn:aws:iam::123:role/EMR",
        )


class TestEMRServerlessCoverage:
    def test_wait_for_application_state_paths(self, adapter):
        client = MagicMock()
        client.get_application.return_value = {"application": {"state": "CREATED"}}
        adapter._emr_serverless_client = client

        state = adapter._wait_for_application_state("app-123", ["CREATED"], timeout_seconds=1)
        assert state == "CREATED"

        client.get_application.return_value = {"application": {"state": "STOPPED"}}
        with pytest.raises(ConfigurationError, match="STOPPED"):
            adapter._wait_for_application_state("app-123", ["STARTED"], timeout_seconds=1)

    def test_ensure_application_started_branches(self, adapter):
        client = MagicMock()
        adapter._emr_serverless_client = client

        client.get_application.return_value = {"application": {"state": "CREATED"}}
        with patch.object(adapter, "_wait_for_application_state") as waiter:
            adapter._ensure_application_started()
            client.start_application.assert_called_once_with(applicationId="app-123")
            waiter.assert_called_once_with("app-123", ["STARTED"])

        client.get_application.return_value = {"application": {"state": "STARTED"}}
        adapter._ensure_application_started()

        client.get_application.return_value = {"application": {"state": "BROKEN"}}
        with pytest.raises(ConfigurationError, match="unexpected state"):
            adapter._ensure_application_started()

    def test_submit_job_run_builds_script_and_parameters(self, adapter):
        emr_client = MagicMock()
        emr_client.start_job_run.return_value = {"jobRunId": "job-1"}
        s3_client = MagicMock()
        adapter._emr_serverless_client = emr_client
        adapter._s3_client = s3_client
        adapter.spark_submit_parameters = "--conf a=b"
        adapter._spark_config = {"spark.sql.shuffle.partitions": "8"}

        job_id, _ = adapter._submit_job_run("SELECT 1")

        assert job_id == "job-1"
        assert s3_client.put_object.called
        payload = s3_client.put_object.call_args.kwargs["Body"].decode()
        assert 'spark.sql("USE `benchbox`")' in payload
        assert "SELECT 1" in payload

    def test_submit_job_run_escapes_quote_bearing_query(self, adapter):
        import json

        emr_client = MagicMock()
        emr_client.start_job_run.return_value = {"jobRunId": "job-1"}
        s3_client = MagicMock()
        adapter._emr_serverless_client = emr_client
        adapter._s3_client = s3_client

        query = "SELECT 'it''s' FROM t WHERE x = 'a\nb\\'"
        adapter._submit_job_run(query)

        payload = s3_client.put_object.call_args.kwargs["Body"].decode()
        ast.parse(payload)
        assert json.dumps(query) in payload

    def test_wait_for_job_run_and_retrieve_results(self, adapter):
        emr_client = MagicMock()
        emr_client.get_job_run.return_value = {
            "jobRun": {"state": "SUCCESS", "totalResourceUtilization": {"vCPUHour": 1.5, "memoryGBHour": 2.0}}
        }
        adapter._emr_serverless_client = emr_client

        state, usage = adapter._wait_for_job_run("job-1")
        assert state == "SUCCESS"
        assert usage["vCPUHour"] == 1.5

        s3_client = MagicMock()
        s3_client.list_objects_v2.side_effect = [
            {
                "Contents": [{"Key": "prefix/results/job-1/part-000.json", "Size": 8}],
                "IsTruncated": True,
                "NextContinuationToken": "second",
            },
            {
                "Contents": [
                    {"Key": "prefix/results/job-1/_BENCHBOX_COMPLETE"},
                    {"Key": "prefix/results/job-1/part-001.json", "Size": 8},
                ],
            },
        ]
        s3_client.get_object.side_effect = [
            {"Body": BytesIO(b'{"columns":["a"],"parts":{"part-000.json":8,"part-001.json":8}}')},
            {"Body": BytesIO(b'{"a":1}\n')},
            {"Body": BytesIO(b'{"a":2}\n')},
        ]
        adapter._s3_client = s3_client

        rows = adapter._retrieve_results("prefix/results/job-1/")
        assert rows == [{"a": 1}, {"a": 2}]
        assert s3_client.list_objects_v2.call_args.kwargs["ContinuationToken"] == "second"

    @pytest.mark.parametrize(
        "case", ["rows", "empty", "ddl", "write-denied", "read-denied", "missing-part", "missing-column"]
    )
    def test_execute_query_uses_submitted_script_results(self, adapter, case, tmp_path):
        s3 = MagicMock()
        emr = MagicMock()
        adapter._s3_client = s3
        adapter._emr_serverless_client = emr
        emr.start_job_run.return_value = {"jobRunId": "service-job-id"}
        spark = MagicMock()
        frame = spark.sql.return_value
        columns = ["leading", "value", "trailing"]
        frame.columns = [] if case == "ddl" else columns
        frame.write.mode.return_value = frame.write
        objects = {}
        fs = MagicMock()

        def path(uri, name=None):
            key = uri.removeprefix(f"s3://{adapter.s3_bucket}/") if name is None else uri.key + name
            return SimpleNamespace(
                key=key,
                getFileSystem=lambda _: fs,
                getName=lambda: key.rsplit("/", 1)[-1],
                suffix=lambda ending: path(uri.rstrip("/") + ending),
            )

        def list_status(directory):
            return [
                SimpleNamespace(
                    isFile=lambda: True, getPath=lambda key=key: path(key), getLen=lambda data=data: len(data)
                )
                for key, data in objects.items()
                if key.startswith(directory.key)
            ]

        def create(file, overwrite):
            return SimpleNamespace(write=lambda content: objects.update({file.key: content}), close=lambda: None)

        spark.sparkContext._jvm.org.apache.hadoop.fs.Path = path
        fs.listStatus.side_effect = list_status
        fs.create.side_effect = create

        def write_rows(uri, *, compression, ignoreNullFields):
            assert compression == "none"
            assert ignoreNullFields is False
            assert uri.startswith("s3://bucket/prefix/results/")
            if case == "write-denied":
                raise PermissionError("write denied")
            prefix = path(uri).key
            if case == "empty":
                objects[prefix + "part-0.json"] = b""
            else:
                objects[prefix + "part-1.json"] = b'{"trailing":null,"value":null,"leading":null}\n'
                objects[prefix + "part-0.json"] = (
                    b'{"value":9007199254740992.17,"trailing":null}'
                    if case == "missing-column"
                    else b'{"value":9007199254740992.17,"trailing":null,"leading":null}\n'
                )

        def complete_job(**kwargs):
            assert kwargs["jobRunId"] == "service-job-id"
            script = tmp_path / "driver.py"
            script.write_bytes(s3.put_object.call_args.kwargs["Body"])
            try:
                runpy.run_path(str(script))["main"](spark)
            except PermissionError as exc:
                return {"jobRun": {"state": "FAILED", "stateDetails": str(exc)}}
            if case == "missing-part":
                del objects[next(key for key in objects if key.endswith(".json"))]
            return {"jobRun": {"state": "SUCCESS"}}

        frame.write.json.side_effect = write_rows
        emr.get_job_run.side_effect = complete_job
        s3.list_objects_v2.side_effect = lambda **kw: {
            "Contents": [
                {"Key": key, "Size": len(data)} for key, data in objects.items() if key.startswith(kw["Prefix"])
            ]
        }

        def get_object(**kwargs):
            if case == "read-denied":
                raise PermissionError("read denied")
            return {"Body": MagicMock(read=lambda: objects[kwargs["Key"]])}

        s3.get_object.side_effect = get_object
        query = "CREATE TABLE t (value INT)" if case == "ddl" else "SELECT 7 AS value"
        with patch.object(adapter, "_ensure_application_started"):
            result = adapter.execute_query(None, query, "q1")

        assert spark.sql.call_args.args == (query,)
        if case.endswith("denied"):
            assert result["status"] == "FAILED"
            assert case.replace("-", " ") in result["error"]
        elif case == "missing-part":
            assert result["status"] == "FAILED"
            assert "Incomplete Spark result files" in result["error"]
        elif case == "missing-column":
            assert result["status"] == "FAILED"
            assert "does not match receipt schema" in result["error"]
        else:
            assert result["status"] == "SUCCESS"
            assert [list(row.items()) for row in result["results"]] == (
                [
                    [("leading", None), ("value", Decimal("9007199254740992.17")), ("trailing", None)],
                    [("leading", None), ("value", None), ("trailing", None)],
                ]
                if case == "rows"
                else []
            )
        if case == "ddl":
            frame.write.mode.assert_not_called()
        else:
            frame.write.json.assert_called_once()

    def test_execute_query_updates_metrics(self, adapter):
        with (
            patch.object(adapter, "_ensure_application_started"),
            patch.object(adapter, "_submit_job_run", return_value=("job-2", "results/run/")),
            patch.object(
                adapter, "_wait_for_job_run", return_value=("SUCCESS", {"vCPUHour": 0.5, "memoryGBHour": 0.25})
            ),
            patch.object(adapter, "_retrieve_results", return_value=[{"x": 1}]),
        ):
            result = adapter.execute_query(None, "SELECT 1", "q1")

        assert result["status"] == "SUCCESS"
        assert result["results"] == [{"x": 1}]
        assert adapter._query_count == 1
        assert adapter._total_vcpu_hours == 0.5
        assert adapter._total_memory_gb_hours == 0.25

    def test_close_stops_application_if_created_by_us(self, adapter):
        client = MagicMock()
        adapter._emr_serverless_client = client
        adapter._application_created_by_us = True

        adapter.close()
        client.stop_application.assert_called_once_with(applicationId="app-123")

    def test_create_schema_and_create_connection_branches(self, adapter):
        glue = MagicMock()
        adapter._glue_client = glue
        glue.get_database.side_effect = Exception("missing")
        with patch("benchbox.platforms.aws.emr_serverless_adapter.ClientError", Exception):
            pass

        glue = MagicMock()
        adapter._glue_client = glue
        glue.get_database.return_value = {"Database": {"Name": "benchbox"}}
        adapter.create_schema(None, None)

        emr = MagicMock()
        emr.get_application.return_value = {"application": {"state": "STARTED", "releaseLabel": "emr-7.0.0"}}
        adapter._emr_serverless_client = emr
        status = adapter.create_connection()
        assert status["status"] == "connected"
