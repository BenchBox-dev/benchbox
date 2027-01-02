from __future__ import annotations

import importlib
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from benchbox.cli.app import cli
from benchbox.core.exceptions import ConfigurationError
from benchbox.platforms.base.cloud_spark.staging import CloudProvider, LocalStaging, StagingConfig
from benchbox.utils.runtime_env import DriverResolution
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
TPCH_ROWS = {
    "customer": 1500,
    "lineitem": 60175,
    "nation": 25,
    "orders": 15000,
    "part": 2000,
    "partsupp": 8000,
    "region": 5,
    "supplier": 100,
}


def _install_clients(platform: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    module_name, _, flags, clients, _ = ADAPTERS[platform]
    module = importlib.import_module(f"benchbox.platforms.{module_name}")
    for flag in flags:
        monkeypatch.setattr(module, flag, True)
    for client in clients:
        monkeypatch.setattr(module, client, MagicMock())
    return module


def _count_rows(table_format: str, folder: str) -> int:
    if table_format == "DELTA":
        return pytest.importorskip("deltalake").DeltaTable(folder).to_pyarrow_dataset().count_rows()
    if table_format == "PARQUET":
        return pytest.importorskip("pyarrow.dataset").dataset(folder, format="parquet").count_rows()
    return 0


def _fake_engine(platform: str, adapter: Any, monkeypatch: pytest.MonkeyPatch) -> dict[str, tuple[str, str]]:
    created: dict[str, tuple[str, str]] = {}

    def record(statement: str, *args, **kwargs) -> None:
        match = re.search(r"CREATE TABLE (?:\w+\.)?(\w+)\s+USING (\w+)\s.*LOCATION '([^']+)'", statement, re.S)
        if match:
            created[match[1]] = (match[2], match[3].removeprefix("file://"))

    def submit(result):
        def _submit(statement: str, *args, **kwargs):
            record(statement)
            return result

        return _submit

    def count(query: str) -> int:
        return _count_rows(*created[query.rsplit(" ", 1)[-1].rsplit(".", 1)[-1]])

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
        fake("_get_calculation_result", lambda *_args: [])
    elif platform == "emr-serverless":
        fake("_ensure_application_started", lambda: None)
        fake("_submit_job_run", submit(("job", "prefix")))
        fake("_wait_for_job_run", lambda job_id: ("SUCCESS", {}))
        fake("_retrieve_results", lambda *_args: [])
    elif platform == "glue":
        client_error = pytest.importorskip("botocore.exceptions").ClientError
        glue = MagicMock()
        glue.get_table.side_effect = client_error({"Error": {"Code": "EntityNotFoundException"}}, "GetTable")
        glue.create_table.side_effect = lambda DatabaseName, TableInput: created.update(
            {TableInput["Name"]: ("PARQUET", TableInput["StorageDescriptor"]["Location"].removeprefix("file://"))}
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
    return created


def _build(platform: str, monkeypatch: pytest.MonkeyPatch, **arguments: Any) -> Any:
    module = _install_clients(platform, monkeypatch)
    return getattr(module, ADAPTERS[platform][1])(**{**ADAPTERS[platform][4], **arguments})


def _local_staging(root: Path) -> LocalStaging:
    return LocalStaging(StagingConfig(uri=f"file://{root}", provider=CloudProvider.LOCAL, bucket="", prefix=str(root)))


def _write_source(source: Path, table: str, rows: int, file_format: str) -> Path:
    pa = pytest.importorskip("pyarrow")
    data = pa.table({f"{table}_key": list(range(rows))})
    path = source / (table if file_format == "delta" else f"{table}.{file_format}")
    if file_format == "delta":
        pytest.importorskip("deltalake").write_deltalake(path, data)
    elif file_format == "parquet":
        pytest.importorskip("pyarrow.parquet").write_table(data, path)
    else:
        text = "".join(f"{key}|\n" for key in range(rows)).encode()
        path.write_bytes(pa.compress(text, codec="zstd", asbytes=True) if path.suffix == ".zst" else text)
    return path


def _source_benchmark(source: Path, file_format: str) -> SimpleNamespace:
    source.mkdir()
    tables = {table: _write_source(source, table, rows, file_format) for table, rows in TABLES.items()}
    return SimpleNamespace(name="tpch", scale_factor=1.0, tables=tables)


def _files(folder: Path) -> set[str]:
    return {path.relative_to(folder).as_posix() for path in folder.rglob("*") if path.is_file()}


@pytest.mark.parametrize(
    ("platform", "mode", "file_format"),
    [(platform, "native", "parquet") for platform in ADAPTERS if platform != "quanton"]
    + [("quanton", "native", "delta"), ("fabric-spark", "native", "delta")]
    + [(platform, "external", "parquet") for platform in EXTERNAL],
)
def test_tables_are_created_where_the_data_was_uploaded(platform, mode, file_format, tmp_path, monkeypatch):
    adapter = _build(platform, monkeypatch, **({"table_format": "delta"} if platform == "quanton" else {}))
    created = _fake_engine(platform, adapter, monkeypatch)
    staging = _local_staging(tmp_path / "staging")
    upload = MagicMock(side_effect=staging.upload_file)
    monkeypatch.setattr(staging, "upload_file", upload)
    monkeypatch.setattr(adapter, "_staging", staging)
    source = tmp_path / "source"
    benchmark = _source_benchmark(source, file_format)
    expected = {table: _files(path) if path.is_dir() else {path.name} for table, path in benchmark.tables.items()}
    load = adapter.load_data if mode == "native" else adapter.create_external_tables
    pq = pytest.importorskip("pyarrow.parquet")

    for _ in range(2):
        created.clear()
        stats, _, metadata = load(benchmark, None, source)

        assert stats == TABLES
        assert {table: table_format for table, (table_format, _) in created.items()} == dict.fromkeys(
            TABLES, file_format.upper()
        )
        assert {table: _files(Path(folder)) for table, (_, folder) in created.items()} == expected
        layout = adapter.collect_queried_file_layout()
        if file_format == "parquet":
            assert {table: (entry["format"], entry["writer"]) for table, entry in layout.items()} == {
                table: ("parquet", pq.read_metadata(path).created_by) for table, path in benchmark.tables.items()
            }
            assert {table: entry["row_group_size"] for table, entry in layout.items()} == TABLES
        else:
            assert layout == {}
        if metadata and "table_uris" in metadata:
            assert metadata["table_uris"] == {table: f"file://{folder}" for table, (_, folder) in created.items()}

    assert upload.call_count == sum(map(len, expected.values())) + 1


@pytest.mark.parametrize(
    ("platform", "requested", "file_format"),
    [
        ("fabric-spark", "delta", "tbl"),
        ("fabric-spark", "delta", "tbl.zst"),
        ("quanton", "iceberg", "tbl"),
        ("quanton", "iceberg", "parquet"),
        ("quanton", "iceberg", "delta"),
        ("quanton", "hudi", "parquet"),
        ("athena-spark", "parquet", "tbl.zst"),
        ("dataproc", "parquet", "delta"),
        ("synapse-spark", "parquet", "delta"),
        ("emr-serverless", "parquet", "tbl"),
        ("dataproc-serverless", "parquet", "tbl"),
    ],
)
def test_unreadable_source_stops_before_upload(platform, requested, file_format, tmp_path, monkeypatch):
    adapter = _build(platform, monkeypatch, table_format=requested)
    created = _fake_engine(platform, adapter, monkeypatch)
    adapter._staging = _local_staging(tmp_path / "staging")
    source = tmp_path / "source"
    benchmark = _source_benchmark(source, file_format)
    found = file_format.removesuffix(".zst")

    with pytest.raises(ConfigurationError) as refused:
        adapter.load_data(benchmark, None, source)

    message = str(refused.value)
    assert f"table 'lineitem' on {adapter.platform_name}: its data is in {found} format" in message
    assert f"created as {requested}" in message
    assert "--table-format " in message
    assert not (tmp_path / "staging").exists()
    assert created == {}


def _run_cli(platform: str, options: list[str], work: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, dict, dict]:
    created: dict[str, tuple[str, str]] = {}
    loaded: dict[str, int] = {}
    build = importlib.import_module("benchbox.platforms").get_platform_adapter
    _install_clients(platform, monkeypatch)

    def build_with_fakes(name: str, **config: Any) -> Any:
        adapter = build(name, **{**config, **ADAPTERS[platform][4]})
        engine = _fake_engine(platform, adapter, monkeypatch)
        load = adapter.load_data

        def load_data(*args: Any) -> Any:
            try:
                result = load(*args)
                loaded.update(result[0])
                return result
            finally:
                created.update(engine)

        monkeypatch.setattr(adapter, "load_data", load_data)
        monkeypatch.setattr(adapter, "create_connection", lambda **kwargs: {"status": "connected"})
        adapter._staging = _local_staging(work / "staging")
        return adapter

    for module in ("benchbox.core.runner.runner", "benchbox.cli.orchestrator"):
        monkeypatch.setattr(f"{module}.get_platform_adapter", build_with_fakes)
    for module in ("benchbox.platforms", "benchbox.cli.database"):
        monkeypatch.setattr(
            f"{module}.ensure_driver_version",
            lambda package_name, **kwargs: DriverResolution(package_name, None, None, False),
        )
    monkeypatch.setattr("benchbox.cli.platform.PlatformManager.is_platform_available", lambda self, name: True)
    monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", str(work / "out"))
    monkeypatch.setenv("COLUMNS", "1000")
    arguments = ["run", "--platform", platform, "--benchmark", "tpch", "--scale", "0.01", "--phases", "generate,load"]
    arguments += ["--non-interactive", "--acknowledge-billable-platform", *options]
    return CliRunner().invoke(cli, arguments), created, loaded


@pytest.mark.parametrize(
    ("platform", "options"),
    [
        ("emr-serverless", ""),
        ("glue", ""),
        ("fabric-spark", ""),
        ("synapse-spark", ""),
        ("quanton", ""),
        ("quanton", "--table-format iceberg"),
        ("athena-spark", "--table-format delta"),
        ("dataproc-serverless", "--table-format iceberg"),
    ],
)
def test_the_command_in_the_error_loads_every_row(platform, options, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    stopped, created, loaded = _run_cli(platform, options.split(), tmp_path, monkeypatch)
    text = re.sub(r"\s+", " ", stopped.output)
    advice = re.search(r"--table-format \w+(?: --platform-option \w+=\w+)?", text)

    assert stopped.exit_code != 0, text
    assert advice, text
    assert (created, loaded) == ({}, {})
    assert not (tmp_path / "staging").exists()

    rerun, created, loaded = _run_cli(platform, advice[0].split(), tmp_path, monkeypatch)

    assert loaded == TPCH_ROWS, rerun.output
    assert rerun.exit_code == 0, rerun.output


def test_only_platforms_with_external_mode_claim_it(monkeypatch):
    claimed = {name for name in ADAPTERS if _build(name, monkeypatch).supports_external_tables}

    assert claimed == set(EXTERNAL)
