# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import codecs
import logging
import time
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from benchbox.core.results.platform_timing import is_throughput_stream_active
from benchbox.core.results.timer_scope import (
    REQUEST_KIND_QUERY,
    TIMING_METHOD_QUERY_ONLY,
    RequestLedger,
    outside_query_timer,
)
from benchbox.utils.clock import elapsed_seconds, mono_time

if TYPE_CHECKING:
    from benchbox.core.tuning.interface import (
        UnifiedTuningConfiguration,
    )

from benchbox.core.dataframe.schema_utils import get_benchmark_schema_columns
from benchbox.core.exceptions import ConfigurationError
from benchbox.platforms.aws._spark_results import read_spark_results
from benchbox.platforms.base import DriverIsolationCapability, PlatformAdapter
from benchbox.platforms.base.cloud_spark import (
    CloudSparkStaging,
    SparkConfigOptimizer,
    SparkExternalTableMixin,
    SparkTuningMixin,
)
from benchbox.platforms.base.cloud_spark.config import CloudPlatform
from benchbox.platforms.base.cloud_spark.result_writer import result_writer_source
from benchbox.platforms.base.cloud_spark.staging import resolve_table_source_files
from benchbox.platforms.base.external_objects import KEEP, REPLACE, ExternalDefinition
from benchbox.platforms.base.external_table_mixin import external_columns
from benchbox.platforms.base.remote_work import StartedRemoteWork
from benchbox.utils.dependencies import (
    check_platform_dependencies,
    get_dependency_error_message,
)
from benchbox.utils.iceberg_layout import is_iceberg_directory

try:
    import boto3
    from botocore.exceptions import ClientError

    BOTO3_AVAILABLE = True
except ImportError:
    boto3 = None
    ClientError = Exception
    BOTO3_AVAILABLE = False

logger = logging.getLogger(__name__)


_HIVE_TYPES = {
    "int8": "tinyint",
    "int16": "smallint",
    "int32": "int",
    "int64": "bigint",
    "float": "float",
    "double": "double",
    "bool": "boolean",
    "date32[day]": "date",
    "string": "string",
    "large_string": "string",
    "binary": "binary",
}


def _refuse_missing_columns(benchmark: Any, table: str, files: list[Path]) -> None:
    import pyarrow.parquet as pq

    declared = get_benchmark_schema_columns(benchmark).get(table.lower(), [])
    for path in files:
        stored = {name.lower() for name in pq.read_schema(path).names}
        missing = [column["name"] for column in declared if column["name"].lower() not in stored]
        if missing:
            raise ConfigurationError(
                f"Table {table}: Parquet file {path.name} lacks benchmark column(s) {', '.join(missing)}, "
                "so queries on them would fail."
            )


def _parquet_catalog_columns(path: Path) -> list[dict[str, str]]:
    import pyarrow as pa
    import pyarrow.parquet as pq

    columns = []
    for field in pq.read_schema(path):
        if pa.types.is_decimal(field.type):
            hive_type = f"decimal({field.type.precision},{field.type.scale})"
        elif pa.types.is_timestamp(field.type):
            hive_type = "timestamp"
        else:
            hive_type = _HIVE_TYPES.get(str(field.type))
        if hive_type is None:
            raise ConfigurationError(
                f"Column {field.name} in {path.name} has type {field.type}, which Glue cannot hold"
            )
        columns.append({"Name": field.name.lower(), "Type": hive_type})
    return columns


class GlueJobStatus:
    STARTING = "STARTING"
    RUNNING = "RUNNING"
    STOPPING = "STOPPING"
    STOPPED = "STOPPED"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    TIMEOUT = "TIMEOUT"
    ERROR = "ERROR"
    WAITING = "WAITING"


def _storage_classes(file_format: str) -> tuple[str, str, str]:
    if file_format.lower() == "csv":
        return (
            "org.apache.hadoop.mapred.TextInputFormat",
            "org.apache.hadoop.hive.ql.io.HiveIgnoreKeyTextOutputFormat",
            "org.apache.hadoop.hive.serde2.OpenCSVSerde",
        )
    return (
        "org.apache.hadoop.hive.ql.io.parquet.MapredParquetInputFormat",
        "org.apache.hadoop.hive.ql.io.parquet.MapredParquetOutputFormat",
        "org.apache.hadoop.hive.ql.io.parquet.serde.ParquetHiveSerDe",
    )


def _catalog_definition(entry: Mapping[str, Any]) -> ExternalDefinition:
    storage = entry.get("StorageDescriptor", {})
    parameters = entry.get("Parameters", {})
    serde = storage.get("SerdeInfo", {})
    file_format = parameters.get("classification", "")
    input_format, _, library = _storage_classes(file_format)
    readable = storage.get("InputFormat") == input_format and serde.get("SerializationLibrary") == library
    by_position = {**parameters, **serde.get("Parameters", {})}.get("parquet.column.index.access", "")
    settings = ["column-index"] if by_position.lower() == "true" else []
    settings += [f"partition={column['Name']}" for column in entry.get("PartitionKeys", [])]
    return ExternalDefinition(
        storage.get("Location", ""),
        file_format if readable else "",
        tuple((column["Name"], column.get("Type", "")) for column in storage.get("Columns", [])),
        " ".join(settings),
    )


class AWSGlueAdapter(SparkTuningMixin, SparkExternalTableMixin, PlatformAdapter):
    plan_capture_phase_eligible = True
    timing_method = TIMING_METHOD_QUERY_ONLY
    external_staging_instruction = "Pass --output s3://bucket/path."
    _external_benchmark = ""

    driver_isolation_capability = DriverIsolationCapability.NOT_FEASIBLE

    def __init__(self, **config: Any) -> None:
        super().__init__(**config)

        if not BOTO3_AVAILABLE:
            available, missing = check_platform_dependencies("glue")
            if not available:
                error_msg = get_dependency_error_message("glue", missing)
                raise ImportError(error_msg)

        self._dialect = "spark"

        self.region = config.get("region") or config.get("aws_region") or "us-east-1"
        self.aws_access_key_id = config.get("aws_access_key_id")
        self.aws_secret_access_key = config.get("aws_secret_access_key")
        self.aws_profile = config.get("aws_profile")

        self.s3_staging_dir = config.get("s3_staging_dir") or config.get("staging_root")
        if not self.s3_staging_dir:
            raise ConfigurationError(
                "AWS Glue requires an S3 staging location for data and results.\n"
                "Example: s3://my-bucket/benchbox-data\n\n"
                "Provide it with:\n"
                "  --output s3://my-bucket/benchbox-data"
            )

        if self.s3_staging_dir.startswith("s3://"):
            self.s3_bucket, _, prefix = self.s3_staging_dir[5:].partition("/")
            self.s3_prefix = prefix.strip("/") or "benchbox-data"
        else:
            raise ConfigurationError(
                f"Invalid S3 staging path: {self.s3_staging_dir}\nMust start with s3:// (e.g., s3://my-bucket/path)"
            )

        self.job_role = config.get("job_role") or config.get("iam_role")
        if not self.job_role:
            raise ConfigurationError(
                "AWS Glue requires job_role (IAM role ARN) for job execution.\n"
                "Example: arn:aws:iam::123456789012:role/GlueServiceRole\n\n"
                "The role needs:\n"
                "  - AWSGlueServiceRole policy\n"
                "  - S3 read/write access to staging bucket\n"
                "  - Glue Data Catalog access"
            )

        self.database = config.get("database") or "benchbox"
        self.catalog_id = config.get("catalog_id")

        self.worker_type = config.get("worker_type") or "G.1X"
        self.number_of_workers = config.get("number_of_workers") or 2
        self.glue_version = config.get("glue_version") or "4.0"
        self.job_timeout = config.get("job_timeout") or 60
        self.max_concurrent_runs = config.get("max_concurrent_runs") or 1

        self.extra_py_files = config.get("extra_py_files") or []
        self.extra_jars = config.get("extra_jars") or []

        self.spark_conf = config.get("spark_conf") or {}

        self.execution_mode = config.get("execution_mode") or "sql"

        self._job_name: str | None = None
        self._job_runs: list[str] = []
        self._started_work = StartedRemoteWork()

        self._total_dpu_hours = 0.0
        self._query_count = 0

        self._glue_client = None
        self._s3_client = None
        self._staging: CloudSparkStaging | None = None

        self._init_staging()

    def _init_staging(self) -> None:
        self._staging = CloudSparkStaging.from_uri(self.s3_staging_dir)

    def _get_glue_client(self) -> Any:
        if self._glue_client is None:
            session = self._get_boto_session()
            self._glue_client = session.client("glue")
        return self._glue_client

    def _get_s3_client(self) -> Any:
        if self._s3_client is None:
            session = self._get_boto_session()
            self._s3_client = session.client("s3")
        return self._s3_client

    def _get_boto_session(self) -> Any:
        if self.aws_profile:
            return boto3.Session(profile_name=self.aws_profile, region_name=self.region)
        elif self.aws_access_key_id and self.aws_secret_access_key:
            return boto3.Session(
                aws_access_key_id=self.aws_access_key_id,
                aws_secret_access_key=self.aws_secret_access_key,
                region_name=self.region,
            )
        else:
            return boto3.Session(region_name=self.region)

    def create_connection(self) -> Any:
        self.fail_closed_on_force_recreate(
            platform_label="AWS Glue",
            database=self.database,
            manual_hint="Remove the benchmark's tables yourself.",
        )
        try:
            client = self._get_glue_client()
            client.get_databases(MaxResults=1)
            logger.info(f"Connected to AWS Glue in {self.region}")
            return client
        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code", "Unknown")
            if error_code == "AccessDeniedException":
                raise ConfigurationError(
                    f"Access denied to AWS Glue in {self.region}.\nCheck IAM permissions for Glue service access."
                ) from e
            raise ConfigurationError(f"Failed to connect to AWS Glue: {e}") from e

    def create_schema(self, benchmark, connection: Any) -> float:
        start_time = mono_time()
        database = self.database
        client = self._get_glue_client()

        try:
            client.get_database(Name=database)
            logger.info(f"Database '{database}' already exists")
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "EntityNotFoundException":
                logger.info(f"Creating database '{database}'")
                client.create_database(
                    DatabaseInput={
                        "Name": database,
                        "Description": "BenchBox benchmark database",
                    }
                )
            else:
                raise
        return elapsed_seconds(start_time)

    def load_data(
        self,
        benchmark,
        connection: Any,
        data_dir: Path,
    ) -> tuple[dict[str, int], float, dict[str, Any] | None]:
        file_format = self.requested_table_format or "parquet"
        return self._load_staged_tables(benchmark, connection, data_dir, file_format, file_format)

    def stage_and_register_tables(
        self,
        benchmark: Any,
        connection: Any,
        source_dir: Path,
        tables: list[str],
        file_format: str,
        table_format: str,
        data_files: Mapping[str, str | Path | Sequence[str | Path]] | None = None,
    ) -> tuple[dict[str, str], dict[str, Any]]:
        if table_format.lower() in ("delta", "iceberg"):
            raise ConfigurationError(
                f"AWS Glue cannot register {table_format.lower()} tables; BenchBox would register them as plain "
                "Parquet and queries could return duplicate or missing rows. Use Parquet data."
            )
        files = {table: self._source_data_files(source_dir, table, file_format, data_files) for table in tables}
        columns = (
            {table: self._source_columns(benchmark, table, file_format, paths) for table, paths in files.items()}
            if all(files.values())
            else {}
        )
        self._catalog_columns = columns.__getitem__
        return super().stage_and_register_tables(
            benchmark, connection, source_dir, tables, file_format, table_format, data_files
        )

    @staticmethod
    def _source_data_files(
        source_dir: Path,
        table: str,
        file_format: str,
        data_files: Mapping[str, str | Path | Sequence[str | Path]] | None,
    ) -> list[Path]:
        if data_files is None:
            sources = resolve_table_source_files(source_dir, table, file_format)
        else:
            entry = data_files.get(table, [])
            sources = [Path(path) for path in ([entry] if isinstance(entry, (str, Path)) else entry)]
        files: list[Path] = []
        for source in sources:
            if source.is_dir():
                if (source / "_delta_log").is_dir() or is_iceberg_directory(source):
                    raise ConfigurationError(
                        f"Table {table} is a Delta or Iceberg folder, which AWS Glue would read as plain Parquet "
                        "and could return duplicate or missing rows. Use Parquet data."
                    )
                nested = sorted(path for path in source.rglob("*") if path.is_file())
                partitioned = any("=" in part for path in nested for part in path.relative_to(source).parts[:-1])
            else:
                nested = [source] if source.is_file() else []
                partitioned = source.parent != source_dir and "=" in source.parent.name
            if partitioned:
                raise ConfigurationError(
                    f"Table {table} is Hive-partitioned, and AWS Glue registration would lose the partition "
                    "columns. Use unpartitioned Parquet data."
                )
            files.extend(nested)
        return files

    def _prepare_csv_tables(
        self,
        benchmark: Any,
        source_dir: Path,
        tables: list[str],
        data_files: Mapping[str, str | Path | Sequence[str | Path]] | None,
    ) -> dict[str, tuple[list[tuple[str, str]], str]]:
        for table, files, dialect in self._known_csv_dialects(benchmark, source_dir, tables, data_files):
            if (
                dialect.delimiter != ","
                or dialect.has_header
                or dialect.null_marker is not None
                or dialect.quote not in (None, '"')
                or codecs.lookup(dialect.encoding).name != "utf-8"
            ):
                raise self._csv_refusal(
                    table, "the Glue catalog entry BenchBox writes reads only comma-delimited UTF-8 without a header"
                )
            names = [name for name, _ in external_columns(benchmark, table, "AWS Glue")]
            self._refuse_extra_fields(table, files, dialect, names)
        return {}

    @staticmethod
    def _source_columns(benchmark: Any, table: str, file_format: str, files: list[Path]) -> list[dict[str, str]]:
        parquet_files = [path for path in files if path.suffix == ".parquet"]
        if parquet_files:
            _refuse_missing_columns(benchmark, table, parquet_files)
            return _parquet_catalog_columns(parquet_files[0])
        if file_format.lower() != "csv":
            raise ConfigurationError(
                f"No Parquet file for table {table} (found {files[0].name}), so AWS Glue could not query it. "
                "Pass --table-format parquet to convert the data."
            )
        return [{"Name": name, "Type": "string"} for name, _ in external_columns(benchmark, table, "AWS Glue")]

    def _write_catalog_table(
        self,
        table_name: str,
        file_format: str,
        s3_location: str,
        columns: list[dict[str, str]],
        *,
        exists: bool,
    ) -> None:
        client = self._get_glue_client()

        input_format, output_format, serde = _storage_classes(file_format)

        table_input = {
            "Name": table_name,
            "Description": f"BenchBox {table_name} table",
            "TableType": "EXTERNAL_TABLE",
            "StorageDescriptor": {
                "Columns": columns,
                "Location": s3_location,
                "InputFormat": input_format,
                "OutputFormat": output_format,
                "SerdeInfo": {"SerializationLibrary": serde},
                "Compressed": True,
            },
            "Parameters": {
                "classification": file_format.lower(),
                "benchbox_managed": "true",
                **({"benchbox_benchmark": self._external_benchmark} if self._external_benchmark else {}),
            },
        }

        write = client.update_table if exists else client.create_table
        write(DatabaseName=self.database, TableInput=table_input)
        logger.info(f"Registered table '{self.database}.{table_name}'")

    def register_spark_tables(self, connection: Any, table_uris: dict[str, str], file_format: str) -> dict[str, Any]:
        actions = self._planned_actions(connection, table_uris, file_format)
        for table, uri in table_uris.items():
            if actions[table] != KEEP:
                columns = self._catalog_columns(table)
                self._write_catalog_table(table, file_format, uri, columns, exists=actions[table] == REPLACE)
        return {}

    def _plan_spark_tables(
        self, connection: Any, table_uris: dict[str, str], file_format: str, benchmark: str | None = None
    ) -> dict[str, str]:
        client = self._get_glue_client()
        self._validate_external_identifier(self.database, "database name")
        existing: dict[str, dict[str, Any]] = {}
        for table in table_uris:
            self._validate_external_identifier(table, "table name")
        with self.catalog_lookup(table_uris):
            for table in table_uris:
                try:
                    existing[table] = client.get_table(DatabaseName=self.database, Name=table)["Table"]
                except ClientError as e:
                    if e.response.get("Error", {}).get("Code") != "EntityNotFoundException":
                        raise

        self.refuse_replacing(
            (table for table, found in existing.items() if found.get("TableType") != "EXTERNAL_TABLE"), "table"
        )
        requested = {
            table: ExternalDefinition(
                uri,
                file_format,
                tuple((column["Name"], column["Type"]) for column in self._catalog_columns(table)),
                comparable=file_format.lower() != "csv",
            )
            for table, uri in table_uris.items()
        }
        current = {table: _catalog_definition(found) for table, found in existing.items()}
        manifests = self._upload_manifests()
        if any(not self.definition_matches(current[table], requested[table]) for table in current):
            benchmark = benchmark or self._requested_benchmark(manifests, table_uris)
        self._external_benchmark = benchmark or ""
        marks = {
            table: found["Parameters"]["benchbox_benchmark"]
            for table, found in existing.items()
            if found.get("Parameters", {}).get("benchbox_managed") == "true"
            and "benchbox_benchmark" in found["Parameters"]
        }
        return self.plan_external_tables(
            requested, current, benchmark=self._external_benchmark, manifests=manifests, marks=marks
        )

    def execute_query(
        self,
        connection: Any,
        query: str,
        query_id: str,
        benchmark_type: str | None = None,
        scale_factor: float | None = None,
        validate_row_count: bool = True,
        stream_id: int | None = None,
    ) -> dict[str, Any]:
        ledger = RequestLedger()
        start_time = mono_time()
        try:
            with outside_query_timer():
                self._ensure_job_exists()
            start_time = mono_time()
            run_id = self._submit_job_run(query)
            ledger.add_request(REQUEST_KIND_QUERY, run_id)
            status = self._wait_for_job(run_id)
            if status != GlueJobStatus.SUCCEEDED:
                raise RuntimeError(f"Glue job failed with status: {status}")
            results = self._retrieve_results(run_id)
            elapsed = elapsed_seconds(start_time)
            with outside_query_timer():
                self._query_count += 1
                timing_fields = self.timing_fields_for(
                    connection,
                    ledger,
                    rows=results,
                    elapsed_seconds=elapsed,
                    is_throughput=is_throughput_stream_active(),
                )
            return {
                "query_id": query_id,
                "stream_id": stream_id,
                "status": "SUCCESS",
                "execution_time_seconds": elapsed,
                "rows_returned": len(results),
                "results": results,
                "error": None,
                **timing_fields,
            }
        except Exception as e:
            return {
                "query_id": query_id,
                "stream_id": stream_id,
                "status": "FAILED",
                "execution_time_seconds": elapsed_seconds(start_time),
                "rows_returned": 0,
                "error": str(e),
                "error_type": type(e).__name__,
            }

    def _ensure_job_exists(self) -> str:
        if self._job_name:
            return self._job_name

        job_name = f"benchbox-{self.database}-{uuid.uuid4().hex[:8]}"
        client = self._get_glue_client()

        spark_config = SparkConfigOptimizer.for_tpch(
            scale_factor=1.0,
            platform=CloudPlatform.GLUE,
        )

        merged_config = {**spark_config.to_dict(), **self.spark_conf}

        script_location = self._upload_job_script()

        default_arguments = {
            "--enable-metrics": "true",
            "--enable-spark-ui": "true",
            "--enable-continuous-cloudwatch-log": "true",
            "--enable-glue-datacatalog": "true",
            "--job-bookmark-option": "job-bookmark-disable",
            "--TempDir": f"s3://{self.s3_bucket}/{self.s3_prefix}/temp/",
            "--database": self.database,
            "--output_path": f"s3://{self.s3_bucket}/{self.s3_prefix}/results/",
        }

        for key, value in merged_config.items():
            default_arguments["--conf"] = f"{key}={value}"

        try:
            client.create_job(
                Name=job_name,
                Role=self.job_role,
                Command={
                    "Name": "glueetl",
                    "ScriptLocation": script_location,
                    "PythonVersion": "3",
                },
                DefaultArguments=default_arguments,
                GlueVersion=self.glue_version,
                WorkerType=self.worker_type,
                NumberOfWorkers=self.number_of_workers,
                Timeout=self.job_timeout,
                ExecutionProperty={"MaxConcurrentRuns": self.max_concurrent_runs},
            )
            logger.info(f"Created Glue job: {job_name}")
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "AlreadyExistsException":
                logger.debug(f"Job '{job_name}' already exists")
            else:
                raise

        self._job_name = job_name
        return job_name

    def _upload_job_script(self) -> str:
        script_content = (
            result_writer_source()
            + """

def main(spark, job, args, files_factory=HadoopResultFiles):
    job.init(args["JOB_NAME"], args)
    spark.sql(spark_use_database(args["database"]))
    result = spark.sql(args["query"])
    write_spark_results(spark, result, args["output_path"] + args["JOB_RUN_ID"] + "/", files_factory)
    job.commit()


def bootstrap(argv, resolve_options, spark_context, glue_context, job, files_factory=HadoopResultFiles):
    args = resolve_options(argv, ["JOB_NAME", "database", "output_path", "query"])
    context = glue_context(spark_context())
    main(context.spark_session, job(context), args, files_factory)


if __name__ == "__main__":
    import sys

    from awsglue.context import GlueContext
    from awsglue.job import Job
    from awsglue.utils import getResolvedOptions
    from pyspark.context import SparkContext

    bootstrap(sys.argv, getResolvedOptions, SparkContext, GlueContext, Job)
"""
        )

        script_key = f"{self.s3_prefix}/scripts/benchbox_query_runner.py"
        s3_client = self._get_s3_client()

        s3_client.put_object(
            Bucket=self.s3_bucket,
            Key=script_key,
            Body=script_content.encode("utf-8"),
            ContentType="text/x-python",
        )

        return f"s3://{self.s3_bucket}/{script_key}"

    def _submit_job_run(self, query: str) -> str:
        client = self._get_glue_client()

        response = client.start_job_run(
            JobName=self._job_name,
            Arguments={
                "--query": query,
            },
        )

        run_id = response["JobRunId"]
        self._job_runs.append(run_id)
        self._started_work.add(run_id)
        logger.info(f"Started job run: {run_id}")

        return run_id

    def _wait_for_job(self, run_id: str, poll_interval: int = 10) -> str:
        client = self._get_glue_client()
        terminal_states = {
            GlueJobStatus.SUCCEEDED,
            GlueJobStatus.FAILED,
            GlueJobStatus.STOPPED,
            GlueJobStatus.TIMEOUT,
            GlueJobStatus.ERROR,
        }

        while True:
            response = client.get_job_run(JobName=self._job_name, RunId=run_id)
            status = response["JobRun"]["JobRunState"]

            if status in terminal_states:
                self._started_work.discard(run_id)
                execution_time = response["JobRun"].get("ExecutionTime", 0)
                dpu_hours = (execution_time / 3600) * self.number_of_workers
                self._total_dpu_hours += dpu_hours

                return status

            logger.debug(f"Job {run_id} status: {status}")
            time.sleep(poll_interval)

    def _retrieve_results(self, run_id: str) -> list[dict[str, Any]]:
        result_prefix = f"{self.s3_prefix}/results/{run_id}/"
        return read_spark_results(self._get_s3_client(), self.s3_bucket, result_prefix)

    def _stop_job_run(self, client: Any, run_id: str) -> None:
        response = client.batch_stop_job_run(JobName=self._job_name, JobRunIds=[run_id])
        errors = [error for error in response.get("Errors") or [] if error.get("JobRunId") in (None, run_id)]
        if errors:
            raise RuntimeError(f"BatchStopJobRun refused to stop {run_id}: {errors}")

    def cancel_remote_work(self) -> None:
        client = self._get_glue_client()
        self._started_work.cancel_all("AWS Glue", lambda run_id, _: self._stop_job_run(client, run_id))

    def close(self) -> None:
        logger.info(f"AWS Glue adapter closed. Total DPU-hours: {self._total_dpu_hours:.2f}")

    @staticmethod
    def add_cli_arguments(parser) -> None:
        glue_group = parser.add_argument_group("AWS Glue Arguments")
        glue_group.add_argument("--region", type=str, default="us-east-1", help="AWS region for Glue")
        glue_group.add_argument(
            "--s3-staging-dir",
            type=str,
            help="S3 location for data staging (e.g., s3://bucket/path)",
        )
        glue_group.add_argument(
            "--job-role",
            type=str,
            help="IAM role ARN for Glue job execution",
        )
        glue_group.add_argument("--database", type=str, default="benchbox", help="Glue Data Catalog database")
        glue_group.add_argument(
            "--worker-type",
            type=str,
            default="G.1X",
            choices=["G.025X", "G.1X", "G.2X", "G.4X", "G.8X", "Z.2X"],
            help="Glue worker type",
        )
        glue_group.add_argument(
            "--number-of-workers",
            type=int,
            default=2,
            help="Number of Glue workers",
        )
        glue_group.add_argument(
            "--glue-version",
            type=str,
            default="4.0",
            choices=["3.0", "4.0"],
            help="Glue version",
        )
        glue_group.add_argument("--aws-profile", type=str, help="AWS profile name for credentials")

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> AWSGlueAdapter:
        from benchbox.platforms.base.config_utils import build_adapter_config

        return cls(
            **build_adapter_config(
                config,
                platform="glue",
                fields=[
                    "region",
                    "aws_region",
                    "aws_access_key_id",
                    "aws_secret_access_key",
                    "aws_profile",
                    "s3_staging_dir",
                    "staging_root",
                    "job_role",
                    "iam_role",
                    "worker_type",
                    "number_of_workers",
                    "glue_version",
                    "job_timeout",
                    "execution_mode",
                    "spark_conf",
                ],
            )
        )

    def configure_for_benchmark(self, connection: Any, benchmark_type: str) -> None:
        logger.debug(f"Configuring Glue for {benchmark_type} benchmark")

    def get_platform_info(self, connection: Any = None) -> dict[str, Any]:
        return {
            "platform": "aws_glue",
            "display_name": "AWS Glue",
            "dialect": self._dialect,
            "region": self.region,
            "worker_type": self.worker_type,
            "number_of_workers": self.number_of_workers,
            "glue_version": self.glue_version,
            "database": self.database,
            "s3_staging": self.s3_staging_dir,
            "execution_mode": self.execution_mode,
            "supports_sql": True,
            "supports_dataframe": True,
        }

    def get_dialect(self) -> str:
        return self._dialect

    def apply_tuning(self, config: UnifiedTuningConfiguration) -> dict[str, Any]:
        results: dict[str, Any] = {
            "platform_optimizations": [],
            "primary_keys": [],
            "foreign_keys": [],
        }

        if config.platform:
            results["platform_optimizations"] = self.apply_platform_optimizations(config.platform)

        return results

    def get_target_dialect(self) -> str:
        return "spark"
