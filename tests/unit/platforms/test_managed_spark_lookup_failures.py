from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from benchbox.core.exceptions import ConfigurationError

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


def _load_with_a_failed_lookup(adapter, tmp_path) -> None:
    adapter._query_table_details = MagicMock(side_effect=RuntimeError("throttled"))
    adapter._execute_statement = MagicMock()

    with pytest.raises(ConfigurationError, match="orders, so no table was changed.*throttled"):
        adapter.load_data(MagicMock(tables={"orders": None}), None, tmp_path)

    assert not [call for call in adapter._execute_statement.call_args_list if "CREATE TABLE" in str(call)]


def _staging() -> MagicMock:
    staging = MagicMock()
    staging.stage_dataset.return_value = {"orders": "abfss://staging/fp/orders/"}
    return staging


def test_fabric_spark_stops_when_the_table_lookup_fails(tmp_path) -> None:
    with (
        patch("benchbox.platforms.azure.fabric_spark_adapter.AZURE_IDENTITY_AVAILABLE", True),
        patch("benchbox.platforms.azure.fabric_spark_adapter.DefaultAzureCredential", MagicMock()),
        patch("benchbox.platforms.azure.fabric_spark_adapter.REQUESTS_AVAILABLE", True),
        patch("benchbox.platforms.azure.fabric_spark_adapter.CloudSparkStaging") as mock_staging,
    ):
        mock_staging.from_uri.return_value = _staging()

        from benchbox.platforms.azure import FabricSparkAdapter

        _load_with_a_failed_lookup(FabricSparkAdapter(workspace_id="workspace", lakehouse_id="lakehouse"), tmp_path)


def test_synapse_spark_stops_when_the_table_lookup_fails(tmp_path) -> None:
    with (
        patch("benchbox.platforms.azure.synapse_spark_adapter.AZURE_IDENTITY_AVAILABLE", True),
        patch("benchbox.platforms.azure.synapse_spark_adapter.DefaultAzureCredential", MagicMock()),
        patch("benchbox.platforms.azure.synapse_spark_adapter.REQUESTS_AVAILABLE", True),
        patch("benchbox.platforms.azure.synapse_spark_adapter.CloudSparkStaging") as mock_staging,
    ):
        mock_staging.from_uri.return_value = _staging()

        from benchbox.platforms.azure import SynapseSparkAdapter

        adapter = SynapseSparkAdapter(
            workspace_name="workspace",
            compute_resource="pool",
            storage_account="account",
            storage_container="container",
        )
        _load_with_a_failed_lookup(adapter, tmp_path)


def test_quanton_query_fails_when_neither_the_api_nor_a_result_file_has_rows() -> None:
    with (
        patch("benchbox.platforms.onehouse.quanton_adapter.boto3") as mock_boto3,
        patch("benchbox.platforms.onehouse.quanton_adapter.CloudSparkStaging"),
        patch("benchbox.platforms.onehouse.quanton_adapter.OnehouseClient") as mock_client_class,
    ):
        client = mock_client_class.return_value
        client.submit_sql_job.return_value = "job-123"
        client.wait_for_job.return_value = MagicMock(duration_seconds=3.0)
        client.get_job_results.side_effect = Exception("API error")
        mock_boto3.Session.return_value.client.return_value.list_objects_v2.return_value = {"Contents": []}

        from benchbox.platforms.onehouse import QuantonAdapter

        adapter = QuantonAdapter(api_key="test-api-key", s3_staging_dir="s3://bucket/data")
        result = adapter.execute_query(None, "SELECT * FROM test", "q1")

    assert result["status"] == "FAILED"
    assert "no result file" in result["error"]
    assert result["rows_returned"] == 0
