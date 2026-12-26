from __future__ import annotations

import importlib
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from benchbox.platforms.base.cloud_spark.staging import CloudProvider, LocalStaging, StagingConfig
from tests.utilities.spark_row_counts import livy_sql_output

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]

TABLES = {"lineitem": 7, "orders": 3}

AZURE_FLAGS = ("AZURE_IDENTITY_AVAILABLE", "REQUESTS_AVAILABLE")
AZURE_CLIENTS = ("DefaultAzureCredential",)
ADAPTERS = {
    "athena-spark": (
        "aws.athena_spark_adapter",
        "AthenaSparkAdapter",
        ("BOTO3_AVAILABLE",),
        ("boto3",),
        {"compute_resource": "wg", "s3_staging_dir": "s3://bucket/path"},
    ),
    "emr-serverless": (
        "aws.emr_serverless_adapter",
        "EMRServerlessAdapter",
        ("BOTO3_AVAILABLE",),
        ("boto3",),
        {"compute_resource": "app", "s3_staging_dir": "s3://bucket/path", "execution_role_arn": "arn:role"},
    ),
    "glue": (
        "aws.glue_adapter",
        "AWSGlueAdapter",
        ("BOTO3_AVAILABLE",),
        ("boto3",),
        {"s3_staging_dir": "s3://bucket/path", "job_role": "arn:aws:iam::1:role/Glue"},
    ),
    "fabric-spark": (
        "azure.fabric_spark_adapter",
        "FabricSparkAdapter",
        AZURE_FLAGS,
        AZURE_CLIENTS,
        {"workspace_id": "ws", "lakehouse_id": "lh"},
    ),
    "synapse-spark": (
        "azure.synapse_spark_adapter",
        "SynapseSparkAdapter",
        AZURE_FLAGS,
        AZURE_CLIENTS,
        {"workspace_name": "ws", "compute_resource": "pool", "storage_account": "a", "storage_container": "c"},
    ),
    "dataproc": (
        "gcp.dataproc_adapter",
        "DataprocAdapter",
        ("GOOGLE_CLOUD_AVAILABLE",),
        ("dataproc_v1", "storage"),
        {"project_id": "proj", "gcs_staging_dir": "gs://bucket/path"},
    ),
    "dataproc-serverless": (
        "gcp.dataproc_serverless_adapter",
        "DataprocServerlessAdapter",
        ("GOOGLE_CLOUD_AVAILABLE",),
        ("dataproc_v1", "storage"),
        {"project_id": "proj", "gcs_staging_dir": "gs://bucket/path"},
    ),
    "quanton": (
        "onehouse.quanton_adapter",
        "QuantonAdapter",
        (),
        ("OnehouseClient",),
        {"api_key": "key", "s3_staging_dir": "s3://bucket/path"},
    ),
}
EXTERNAL = ("athena-spark", "emr-serverless", "glue", "dataproc-serverless")


def _recording_adapter(platform: str, monkeypatch: pytest.MonkeyPatch):
    module_name, class_name, flags, clients, arguments = ADAPTERS[platform]
    module = importlib.import_module(f"benchbox.platforms.{module_name}")
    for flag in flags:
        monkeypatch.setattr(module, flag, True)
    for client in clients:
        monkeypatch.setattr(module, client, MagicMock())
    adapter = getattr(module, class_name)(**arguments)
    created: dict[str, str] = {}

    def record(statement: str, *args, **kwargs) -> None:
        match = re.search(r"CREATE TABLE (?:\w+\.)?(\w+)\s.*LOCATION '([^']+)'", statement, re.S)
        if match:
            assert "IF NOT EXISTS" not in statement
            created[match[1]] = match[2]

    def submit(result):
        def _submit(statement: str, *args, **kwargs):
            record(statement)
            return result

        return _submit

    def count(query: str) -> int:
        dataset = importlib.import_module("pyarrow.dataset")
        folder = created[query.rsplit(" ", 1)[-1].rsplit(".", 1)[-1]].removeprefix("file://")
        return dataset.dataset(folder, format="parquet").count_rows()

    def execute_query(connection, query, query_id, **kwargs):
        return {
            "status": "SUCCESS",
            "results": [] if query_id == "spark-table-lookup" else [{"row_count": count(query)}],
        }

    def execute_statement(statement: str, kind: str = "sql") -> dict[str, Any]:
        record(statement)
        if statement.startswith("SELECT COUNT(*)"):
            return livy_sql_output(["row_count"], [[count(statement)]])
        return livy_sql_output([], [])

    def fake(name: str, replacement) -> None:
        monkeypatch.setattr(adapter, name, replacement)

    fake("execute_query", execute_query)
    fake("create_schema", lambda *args: 0.0)
    if platform == "athena-spark":
        fake("_submit_calculation", submit(("calculation", "COMPLETED")))
    elif platform == "emr-serverless":
        fake("_ensure_application_started", lambda: None)
        fake("_submit_job_run", submit("job"))
        fake("_wait_for_job_run", lambda job_id: ("SUCCESS", {}))
    elif platform == "glue":
        client_error = importlib.import_module("botocore.exceptions").ClientError
        glue = MagicMock()
        glue.get_table.side_effect = client_error({"Error": {"Code": "EntityNotFoundException"}}, "GetTable")
        glue.create_table.side_effect = lambda DatabaseName, TableInput: created.update(
            {TableInput["Name"]: TableInput["StorageDescriptor"]["Location"]}
        )
        fake("_get_glue_client", lambda: glue)
    elif platform in ("fabric-spark", "synapse-spark"):
        fake("_execute_statement", execute_statement)
    elif platform == "dataproc":
        fake("_ensure_cluster_exists", lambda: None)
        fake("_submit_spark_sql_job", submit(("job", "DONE")))
    elif platform == "dataproc-serverless":
        fake("_submit_spark_sql_batch", submit(("batch", "SUCCEEDED")))
    else:
        adapter._client.submit_sql_job.side_effect = lambda sql, **kwargs: record(sql) or "job"
    return adapter, created


@pytest.mark.parametrize(
    ("platform", "mode"),
    [(platform, "native") for platform in ADAPTERS] + [(platform, "external") for platform in EXTERNAL],
)
def test_tables_are_created_where_the_data_was_uploaded(platform, mode, tmp_path, monkeypatch):
    pytest.importorskip("botocore")
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    adapter, created = _recording_adapter(platform, monkeypatch)
    root = tmp_path / "staging"
    staging = LocalStaging(
        StagingConfig(uri=f"file://{root}", provider=CloudProvider.LOCAL, bucket="", prefix=str(root))
    )
    upload = MagicMock(side_effect=staging.upload_file)
    monkeypatch.setattr(staging, "upload_file", upload)
    monkeypatch.setattr(adapter, "_staging", staging)
    source = tmp_path / "source"
    source.mkdir()
    for table, rows in TABLES.items():
        pq.write_table(pa.table({f"{table}_key": list(range(rows))}), source / f"{table}.parquet")
    benchmark = SimpleNamespace(
        name="tpch", scale_factor=1.0, tables={table: source / f"{table}.parquet" for table in TABLES}
    )
    load = adapter.load_data if mode == "native" else adapter.create_external_tables

    for _ in range(2):
        created.clear()
        stats, _, metadata = load(benchmark, None, source)

        assert stats == TABLES
        assert set(created) == set(TABLES)
        for table, location in created.items():
            folder = Path(location.removeprefix("file://"))
            assert [path.name for path in folder.iterdir()] == [f"{table}.parquet"]
        if metadata and "table_uris" in metadata:
            assert metadata["table_uris"] == created

    assert upload.call_count == len(TABLES) + 1


def test_only_platforms_with_external_mode_claim_it(monkeypatch):
    claimed = {name for name in ADAPTERS if _recording_adapter(name, monkeypatch)[0].supports_external_tables}

    assert claimed == set(EXTERNAL)
