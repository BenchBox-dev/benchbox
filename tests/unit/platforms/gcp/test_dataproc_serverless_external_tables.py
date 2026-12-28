# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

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

        return DataprocServerlessAdapter(
            project_id="test-project",
            gcs_staging_dir="gs://test-bucket/benchbox-data",
        )


def _benchmark(*tables: str) -> SimpleNamespace:
    return SimpleNamespace(tables=list(tables))


class TestCapability:
    def test_supports_external_tables(self, adapter):
        assert adapter.supports_external_tables is True

    def test_requires_gcs_staging_dir(self, adapter):
        adapter.gcs_staging_dir = None
        with pytest.raises(ValueError, match="staging location"):
            adapter.validate_external_table_requirements()


class TestRunSparkDdl:
    def test_failed_batch_raises(self, adapter):
        with patch.object(adapter, "_submit_spark_sql_batch", return_value=("b-9", "FAILED")):
            with pytest.raises(RuntimeError, match="b-9"):
                adapter._run_spark_ddl("DROP TABLE benchbox.lineitem")


class TestCreateExternalTables:
    def test_end_to_end_with_counts(self, adapter, tmp_path):
        staging = MagicMock()
        staging.stage_dataset.side_effect = lambda tables, *args, **kwargs: {
            table: f"gs://test-bucket/benchbox-data/fp/{table}/" for table in tables
        }
        adapter._staging = staging
        counts = {"lineitem": 6000, "orders": 1500}

        def _execute(connection, query, query_id, **kwargs):
            if query_id == "spark-table-lookup":
                return {"status": "SUCCESS", "results": []}
            table = query_id.replace("external-count-", "")
            return {"status": "SUCCESS", "results": [{"row_count": counts[table]}]}

        with (
            patch.object(adapter, "_submit_spark_sql_batch", return_value=("b-1", "SUCCEEDED")) as submit,
            patch.object(adapter, "create_schema", return_value=0.0) as schema,
            patch.object(adapter, "execute_query", side_effect=_execute),
        ):
            stats, elapsed, meta = adapter.create_external_tables(_benchmark("lineitem", "orders"), None, tmp_path)

        assert stats == counts
        assert elapsed >= 0.0
        schema.assert_called_once()
        assert submit.call_count == 2
        assert meta == {
            "table_uris": {
                "lineitem": "gs://test-bucket/benchbox-data/fp/lineitem/",
                "orders": "gs://test-bucket/benchbox-data/fp/orders/",
            }
        }
