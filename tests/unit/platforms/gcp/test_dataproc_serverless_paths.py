# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from benchbox.core.exceptions import ConfigurationError
from tests.utilities.spark_row_counts import answer_row_counts

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


@pytest.fixture
def adapter():
    with (
        patch("benchbox.platforms.gcp.dataproc_serverless_adapter.GOOGLE_CLOUD_AVAILABLE", True),
        patch("benchbox.platforms.gcp.dataproc_serverless_adapter.dataproc_v1", MagicMock()),
        patch("benchbox.platforms.gcp.dataproc_serverless_adapter.storage", MagicMock()),
        patch("benchbox.platforms.gcp.dataproc_serverless_adapter.CloudSparkStaging") as mock_staging,
    ):
        mock_staging.from_uri.return_value = MagicMock()
        from benchbox.platforms.gcp import DataprocServerlessAdapter

        yield DataprocServerlessAdapter(
            project_id="proj-1",
            gcs_staging_dir="gs://bucket/prefix",
        )


def _benchmark():
    return SimpleNamespace(tables=["lineitem", "orders"])


class TestClientsAndConnection:
    def test_create_connection_lists_batches(self, adapter):
        client = MagicMock()
        adapter._batch_client = client
        result = adapter.create_connection()
        assert result["status"] == "connected"
        assert result["project_id"] == "proj-1"
        client.list_batches.assert_called_once()

    def test_google_missing_guard(self, monkeypatch):
        monkeypatch.setattr(
            "benchbox.platforms.gcp.dataproc_serverless_adapter.GOOGLE_CLOUD_AVAILABLE",
            False,
        )
        monkeypatch.setattr(
            "benchbox.platforms.gcp.dataproc_serverless_adapter.check_platform_dependencies",
            lambda *a, **k: (False, ["google-cloud-dataproc"]),
        )
        from benchbox.platforms.gcp import DataprocServerlessAdapter

        with pytest.raises(ConfigurationError):
            DataprocServerlessAdapter(project_id="p", gcs_staging_dir="gs://b/x")

    def test_staging_init_failure_warns(self, adapter, caplog):
        assert adapter._staging is not None
        with (
            patch("benchbox.platforms.gcp.dataproc_serverless_adapter.CloudSparkStaging") as mock_staging,
        ):
            mock_staging.from_uri.side_effect = RuntimeError("bad uri")
            from benchbox.platforms.gcp import DataprocServerlessAdapter

            with caplog.at_level("WARNING", logger="benchbox.platforms.gcp.dataproc_serverless_adapter"):
                fresh = DataprocServerlessAdapter(project_id="p", gcs_staging_dir="gs://b/x")
        assert fresh._staging is None
        assert any("Failed to initialize GCS staging" in r.getMessage() for r in caplog.records)


class TestBatchSubmission:
    def _client(self, adapter):
        client = MagicMock()
        operation = MagicMock()
        operation.result.return_value = SimpleNamespace(state=SimpleNamespace(name="SUCCEEDED"))
        client.create_batch.return_value = operation
        adapter._batch_client = client
        return client

    def test_submit_builds_service_account_and_network(self, adapter):
        adapter.service_account = "sa@proj.iam.gserviceaccount.com"
        adapter.network_uri = "net"
        adapter.subnetwork_uri = "subnet"
        adapter._spark_config = {"spark.sql.shuffle.partitions": "42"}
        client = self._client(adapter)
        with patch.object(adapter, "_upload_to_gcs"):
            batch_id, state = adapter._submit_spark_sql_batch("SELECT 1")
        _, kwargs = client.create_batch.call_args
        batch = kwargs["request"]["batch"]
        assert batch["environment_config"]["execution_config"]["service_account"].startswith("sa@")
        assert batch["environment_config"]["execution_config"]["network_uri"] == "net"
        assert batch["environment_config"]["execution_config"]["subnetwork_uri"] == "subnet"
        assert batch["runtime_config"]["properties"] == {"spark.sql.shuffle.partitions": "42"}
        assert batch_id.startswith("benchbox-")
        assert state == "SUCCEEDED"

    def test_submit_no_wait_returns_pending(self, adapter):
        from benchbox.platforms.gcp.dataproc_serverless_adapter import DataprocBatchState

        client = MagicMock()
        client.create_batch.return_value = MagicMock()
        adapter._batch_client = client
        with patch.object(adapter, "_upload_to_gcs"):
            batch_id, state = adapter._submit_spark_sql_batch("SELECT 1", wait_for_completion=False)
        assert state == DataprocBatchState.PENDING
        assert batch_id.startswith("benchbox-")


class TestGcsIO:
    def test_upload_strips_gs_scheme(self, adapter):
        bucket, blob = MagicMock(), MagicMock()
        storage = MagicMock()
        storage.bucket.return_value = bucket
        bucket.blob.return_value = blob
        adapter._storage_client = storage
        adapter._upload_to_gcs("gs://bucket/dir/file.py", "print(1)")
        storage.bucket.assert_called_once_with("bucket")
        bucket.blob.assert_called_once_with("dir/file.py")
        blob.upload_from_string.assert_called_once_with("print(1)")


class TestLoadAndExecute:
    def test_create_schema_reports_failed_batch(self, adapter):
        with (
            patch.object(adapter, "_submit_spark_sql_batch", return_value=("batch-1", "FAILED")),
            pytest.raises(RuntimeError, match="database setup failed"),
        ):
            adapter.create_schema(_benchmark(), None)

    def test_load_data_registers_tables(self, adapter, tmp_path):
        source = tmp_path / "data"
        source.mkdir()
        adapter._staging = MagicMock()
        adapter._staging.stage_dataset.side_effect = lambda tables, *args, **kwargs: {
            table: f"gs://bucket/path/fp/{table}/" for table in tables
        }
        with (
            patch.object(adapter, "execute_query", side_effect=answer_row_counts({"lineitem": 60175, "orders": 15000})),
            patch.object(adapter, "_submit_spark_sql_batch", return_value=("b-1", "SUCCEEDED")) as submit,
        ):
            counts, _, meta = adapter.load_data(_benchmark(), None, source)
        assert counts == {"lineitem": 60175, "orders": 15000}
        assert submit.call_count == 2
        assert set(meta["table_uris"]) == {"lineitem", "orders"}

    def test_load_data_missing_dir_raises(self, adapter, tmp_path):
        with pytest.raises(ConfigurationError, match="Source directory not found"):
            adapter.load_data(_benchmark(), None, tmp_path / "nope")

    def test_execute_success_envelope(self, adapter):
        with (
            patch.object(adapter, "_submit_spark_sql_batch", return_value=("b-1", "SUCCEEDED")),
            patch.object(adapter, "_retrieve_results", return_value=[{"n": 1}]),
        ):
            result = adapter.execute_query(None, "SELECT 1", "q1")
        assert result["status"] == "SUCCESS"
        assert result["rows_returned"] == 1
        assert result["error"] is None
        assert adapter._query_count == 1

    def test_execute_bad_state_envelope(self, adapter):
        with patch.object(adapter, "_submit_spark_sql_batch", return_value=("b-1", "FAILED")):
            result = adapter.execute_query(None, "SELECT 1", "q1")
        assert result["status"] == "FAILED"
        assert result["error_type"] == "RuntimeError"

    def test_execute_exception_envelope(self, adapter):
        with patch.object(adapter, "_submit_spark_sql_batch", side_effect=RuntimeError("down")):
            result = adapter.execute_query(None, "SELECT 1", "q1")
        assert result["status"] == "FAILED"
        assert result["error"] == "down"


class TestNetworkOnlyEnvironment:
    def test_network_without_service_account_builds_env(self, adapter):
        adapter.network_uri = "net"
        adapter.service_account = None
        client = MagicMock()
        operation = MagicMock()
        operation.result.return_value = SimpleNamespace(state=SimpleNamespace(name="SUCCEEDED"))
        client.create_batch.return_value = operation
        adapter._batch_client = client
        with patch.object(adapter, "_upload_to_gcs"):
            adapter._submit_spark_sql_batch("SELECT 1")
        _, kwargs = client.create_batch.call_args
        env = kwargs["request"]["batch"]["environment_config"]["execution_config"]
        assert env == {"network_uri": "net"}


class TestStagingUploadPath:
    def test_load_uploads_when_tables_missing(self, adapter, tmp_path):
        source = tmp_path / "data"
        source.mkdir()
        staging = MagicMock()
        staging.stage_dataset.side_effect = lambda tables, *args, **kwargs: {
            table: f"gs://bucket/path/fp/{table}/" for table in tables
        }
        adapter._staging = staging
        with (
            patch.object(adapter, "execute_query", side_effect=answer_row_counts({"lineitem": 60175, "orders": 15000})),
            patch.object(adapter, "_submit_spark_sql_batch", return_value=("b-1", "SUCCEEDED")) as submit,
        ):
            counts, _, meta = adapter.load_data(_benchmark(), None, source)
        staging.stage_dataset.assert_called_once()
        assert submit.call_count == 2
        assert counts == {"lineitem": 60175, "orders": 15000}
        assert set(meta["table_uris"]) == {"lineitem", "orders"}


class TestFromConfigTuning:
    def test_tuning_keys_pass_through(self):
        from benchbox.platforms.gcp import DataprocServerlessAdapter

        with (
            patch("benchbox.platforms.gcp.dataproc_serverless_adapter.GOOGLE_CLOUD_AVAILABLE", True),
            patch("benchbox.platforms.gcp.dataproc_serverless_adapter.dataproc_v1", MagicMock()),
            patch("benchbox.platforms.gcp.dataproc_serverless_adapter.storage", MagicMock()),
            patch("benchbox.platforms.gcp.dataproc_serverless_adapter.CloudSparkStaging"),
        ):
            adapter = DataprocServerlessAdapter.from_config(
                {
                    "project_id": "p",
                    "gcs_staging_dir": "gs://b/x",
                    "tuning_enabled": False,
                    "tuning_source": "cli",
                }
            )
        assert adapter.tuning_enabled is False
        assert adapter.tuning_source == "cli"


class TestImportFallback:
    def test_reload_with_google_cloud_present(self):

        import importlib
        import sys
        import types

        import benchbox.platforms.gcp.dataproc_serverless_adapter as mod

        pkg = types.ModuleType("google.cloud")
        pkg.__path__ = []
        dataproc_v1 = types.ModuleType("google.cloud.dataproc_v1")
        dataproc_v1.BatchControllerClient = MagicMock(name="BatchControllerClient")
        storage = types.ModuleType("google.cloud.storage")
        storage.Client = MagicMock(name="Client")
        staged = {
            "google.cloud": pkg,
            "google.cloud.dataproc_v1": dataproc_v1,
            "google.cloud.storage": storage,
        }
        saved = {k: sys.modules[k] for k in staged if k in sys.modules}
        sys.modules.update(staged)
        try:
            importlib.reload(mod)
            assert mod.GOOGLE_CLOUD_AVAILABLE is True
        finally:
            for k in staged:
                sys.modules.pop(k, None)
            sys.modules.update(saved)
            importlib.reload(mod)
