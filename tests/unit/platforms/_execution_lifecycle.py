from __future__ import annotations

import errno
import importlib
import importlib.util
import io
import json
import logging
import os
import re
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from benchbox.core.platform_manifest import PLATFORM_MANIFEST
from benchbox.core.platform_registry import PlatformRegistry
from benchbox.core.results.fetch_mode import FETCH_MODE_ENV
from benchbox.platforms.base.cloud_spark.result_writer import RESULT_RECEIPT

QUERY = "SELECT id, name FROM conformance_probe"
COLUMNS = ("id", "name")
ROWS = ((1, "alpha"), (2, "beta"))
INTEGER_BYTES = 8
ARROW_OFFSET_BYTES = 4
ROW_BYTES = sum(INTEGER_BYTES + len(name) for _, name in ROWS)
NAMED_ROW_BYTES = ROW_BYTES + len(ROWS) * len("".join(COLUMNS))
ARROW_BYTES = ROW_BYTES + len(ROWS) * ARROW_OFFSET_BYTES
STATEMENT_ID = "20270101_000000_00001_probe"

FIND_SPEC = importlib.util.find_spec

CONNECT_SECONDS = 7.0
SUBMIT_SECONDS = 2.0
FETCH_SECONDS = 3.0
MEASURED_SECONDS = SUBMIT_SECONDS + FETCH_SECONDS
VALIDATION_SECONDS = 50.0


class ManualClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@dataclass
class ScriptedService:
    clock: ManualClock
    failing_stage: str | None = None
    error: Exception = field(default_factory=lambda: RuntimeError("service refused"))
    submitted: int = 0
    fetched: int = 0
    cancelled: list[Any] = field(default_factory=list)

    def connect(self) -> None:
        self.clock.advance(CONNECT_SECONDS)

    def submit(self, statement: Any) -> bool:
        if "conformance_probe" not in str(statement).lower():
            return False
        self.submitted += 1
        self.clock.advance(SUBMIT_SECONDS)
        self._fail_at("submit")
        return True

    def fetch(self) -> list[tuple[Any, ...]]:
        self.fetched += 1
        self.clock.advance(FETCH_SECONDS)
        self._fail_at("fetch")
        return list(ROWS)

    def cancel(self, *_: Any, **request: Any) -> MagicMock:
        self.cancelled.append(request)
        return MagicMock(get=lambda _key, default=None: default)

    def state(self, succeeded: str, failed: str, running: str = "RUNNING") -> str:
        if self.failing_stage in {"poll", "failed_state"} or self.cancelled:
            return failed
        return running if self.failing_stage == "hang" else succeeded

    def _fail_at(self, stage: str) -> None:
        if self.failing_stage == stage:
            raise self.error


@dataclass
class Lane:
    adapter: Any
    connection: Any
    service: ScriptedService

    def execute(self, **options: Any) -> dict[str, Any]:
        return self.adapter.execute_query(self.connection, QUERY, "1", **options)


class ScriptedCursor:
    description = [(name, None, None, None, None, None, None) for name in COLUMNS]
    data_scanned_in_bytes = 0

    def __init__(self, service: ScriptedService) -> None:
        self._service = service
        self._probing = False
        self.query_id: str | None = None
        self.sfqid: str | None = None

    def execute(self, statement: str, params: Any = None) -> ScriptedCursor:
        self._probing = self._service.submit(statement)
        self.query_id = self.sfqid = STATEMENT_ID
        return self

    def fetchall(self) -> list[Any]:
        return self._service.fetch() if self._probing else []

    def fetchone(self) -> Any:
        return ("use_cached_result", "false")

    def fetch_arrow_table(self) -> Any:
        return arrow_table(self._service)

    def cancel(self) -> None:
        pass

    def close(self) -> None:
        pass


class ScriptedConnection:
    autocommit = True
    info = SimpleNamespace(transaction_status=0)

    def __init__(self, service: ScriptedService) -> None:
        self._service = service
        self.adbc_connection = MagicMock()

    def cursor(self) -> ScriptedCursor:
        self._service.connect()
        return ScriptedCursor(self._service)

    def commit(self) -> None:
        self._service.connect()

    rollback = commit

    def close(self) -> None:
        pass


def arrow_table(service: ScriptedService) -> Any:
    import pyarrow as pa

    return pa.Table.from_pylist([dict(zip(COLUMNS, row, strict=True)) for row in service.fetch()])


def _cursor_connection(service: ScriptedService) -> Any:
    return ScriptedConnection(service)


def _duckdb_connection(service: ScriptedService) -> Any:
    def execute(statement: str, *_: Any) -> Any:
        service.submit(statement)
        arrow = lambda *_: arrow_table(service)
        return SimpleNamespace(
            description=ScriptedCursor.description,
            fetchall=service.fetch,
            arrow=arrow,
            fetch_arrow_table=arrow,
            to_arrow_table=arrow,
        )

    return SimpleNamespace(execute=execute)


def _datafusion_connection(service: ScriptedService) -> Any:
    def sql(statement: str) -> Any:
        service.submit(statement)
        return SimpleNamespace(collect=lambda: arrow_table(service).to_batches())

    return SimpleNamespace(sql=sql)


def _clickhouse_connection(service: ScriptedService) -> Any:
    def execute(statement: str, **_: Any) -> Any:
        return service.fetch() if service.submit(statement) else []

    def execute_arrow(statement: str) -> Any:
        return arrow_table(service) if service.submit(statement) else None

    return SimpleNamespace(execute=execute, execute_arrow=execute_arrow)


def _spark_connection(service: ScriptedService) -> Any:
    def sql(statement: str) -> Any:
        service.submit(statement)
        return SimpleNamespace(
            collect=service.fetch,
            toArrow=lambda: arrow_table(service),
            schema=SimpleNamespace(fields=[]),
        )

    return SimpleNamespace(
        sql=sql,
        catalog=SimpleNamespace(clearCache=service.connect),
        conf=SimpleNamespace(get=lambda *_: "true", set=lambda *_: None),
        version="4.0.0",
    )


def _databend_connection(service: ScriptedService) -> Any:
    def query_iter(statement: str) -> Any:
        service.submit(statement)
        return iter(service.fetch())

    return SimpleNamespace(exec=lambda _: service.connect(), query_iter=query_iter)


class ScriptedBigQueryClient:
    def __init__(self, service: ScriptedService) -> None:
        self._service = service
        self._default_job_config = SimpleNamespace(dry_run=False)

    def query(self, statement: str, job_config: Any) -> Any:
        self._service.submit(statement)
        return SimpleNamespace(
            job_id=STATEMENT_ID,
            result=lambda: [] if job_config.dry_run else self._service.fetch(),
            total_bytes_processed=4096,
            total_bytes_billed=0 if job_config.dry_run else 8192,
            slot_millis=None,
            created=None,
            started=None,
            ended=None,
        )


def _result_objects(service: ScriptedService) -> dict[str, bytes]:
    lines = [json.dumps(dict(zip(COLUMNS, row, strict=True))).encode() for row in ROWS]
    receipt = json.dumps({"columns": list(COLUMNS), "parts": {"part-0.json": len(b"\n".join(lines))}}).encode()
    delivered = lines[:-1] if service.failing_stage == "truncate" else lines
    return {RESULT_RECEIPT: receipt, "part-0.json": b"\n".join(delivered)}


def _s3_client(service: ScriptedService) -> Any:
    objects = _result_objects(service)

    def get_object(Bucket: str, Key: str) -> dict[str, Any]:
        name = Key.rsplit("/", 1)[-1]
        if name == RESULT_RECEIPT:
            service.fetch()
        return {"Body": io.BytesIO(objects[name]), "ContentLength": len(objects[name])}

    def list_objects(Bucket: str, Prefix: str, **_: Any) -> dict[str, Any]:
        contents = [{"Key": f"{Prefix.rstrip('/')}/{name}", "Size": len(body)} for name, body in objects.items()]
        return {"Contents": contents, "IsTruncated": False, "KeyCount": len(contents)}

    client = MagicMock()
    client.get_object.side_effect = get_object
    client.list_objects_v2.side_effect = list_objects
    client.get_paginator.return_value.paginate.side_effect = lambda **options: [list_objects(**options)]
    return client


def _storage_client(service: ScriptedService) -> Any:
    objects = _result_objects(service)

    def download(name: str) -> bytes:
        if name == RESULT_RECEIPT:
            service.fetch()
        return objects[name]

    bucket = SimpleNamespace(
        blob=lambda key: SimpleNamespace(
            download_as_string=lambda: download(key.rsplit("/", 1)[-1]), upload_from_string=lambda *_, **__: None
        ),
        list_blobs=lambda prefix: [
            SimpleNamespace(name=f"{prefix}{name}", size=len(body)) for name, body in objects.items()
        ],
    )
    return SimpleNamespace(bucket=lambda _: bucket)


def _script_glue(adapter: Any, service: ScriptedService, _stack: ExitStack) -> None:
    client = MagicMock()

    def start(JobName: str, Arguments: dict[str, str]) -> dict[str, str]:
        service.submit(Arguments["--query"])
        return {"JobRunId": STATEMENT_ID}

    client.start_job_run.side_effect = start
    client.batch_stop_job_run.side_effect = service.cancel
    client.get_job_run.side_effect = lambda **_: {
        "JobRun": {"JobRunState": service.state("SUCCEEDED", "FAILED"), "ExecutionTime": 1}
    }
    adapter._glue_client = client
    adapter._s3_client = _s3_client(service)


def _script_emr(adapter: Any, service: ScriptedService, _stack: ExitStack) -> None:
    client = MagicMock()

    def start(**_: Any) -> dict[str, str]:
        service.submit(adapter._s3_client.put_object.call_args.kwargs["Body"])
        return {"jobRunId": STATEMENT_ID}

    client.start_job_run.side_effect = start
    client.get_job_run.side_effect = lambda **_: {"jobRun": {"state": service.state("SUCCESS", "FAILED")}}
    client.cancel_job_run.side_effect = service.cancel
    client.get_application.return_value = {"application": {"state": "STARTED"}}
    adapter._emr_serverless_client = client
    adapter._s3_client = _s3_client(service)


def _script_athena_spark(adapter: Any, service: ScriptedService, _stack: ExitStack) -> None:
    def start(SessionId: str, CodeBlock: str) -> dict[str, str]:
        service.submit(CodeBlock)
        return {"CalculationExecutionId": STATEMENT_ID, "State": "CREATING"}

    def read(Bucket: str, Key: str) -> dict[str, Any]:
        rows = service.fetch()
        records = [f"BENCHBOX_SCHEMA {json.dumps(list(COLUMNS))}"]
        records += [f"BENCHBOX_ROW {json.dumps(dict(zip(COLUMNS, row, strict=True)))}" for row in rows]
        if service.failing_stage != "truncate":
            records.append(f"BENCHBOX_COMPLETE rows {len(rows)}")
        return {"Body": io.BytesIO("\n".join(records).encode())}

    client = MagicMock()
    client.start_calculation_execution.side_effect = start
    client.get_calculation_execution_status.side_effect = lambda **_: {
        "Status": {"State": service.state("COMPLETED", "FAILED")}
    }
    client.stop_calculation_execution.side_effect = service.cancel
    client.get_calculation_execution.return_value = {"Result": {"StdOutS3Uri": "s3://bucket/stdout"}}
    adapter._athena_client = client
    adapter._session_id = "session-1"
    adapter._s3_client = MagicMock()
    adapter._s3_client.get_object.side_effect = read


def _operation_result(service: ScriptedService, finished: Any, timeout: float) -> Any:
    if service.failing_stage == "hang":
        service.clock.advance(timeout)
        raise TimeoutError("Operation timed out")
    if service.failing_stage == "poll":
        raise RuntimeError("Operation FAILED")
    return finished


def _script_dataproc(adapter: Any, service: ScriptedService, _stack: ExitStack) -> None:
    def submit(job: dict[str, Any], **_: Any) -> Any:
        service.submit(job["pyspark_job"]["args"])
        state = SimpleNamespace(name=service.state("DONE", "ERROR"))
        finished = SimpleNamespace(status=SimpleNamespace(state=state))
        return SimpleNamespace(result=lambda timeout: _operation_result(service, finished, timeout))

    adapter._job_client = SimpleNamespace(submit_job_as_operation=submit, cancel_job=service.cancel)
    adapter._cluster_client = MagicMock()
    adapter._storage_client = _storage_client(service)


def _script_dataproc_serverless(adapter: Any, service: ScriptedService, _stack: ExitStack) -> None:
    def create(request: dict[str, Any]) -> Any:
        service.submit(request["batch"]["pyspark_batch"]["args"])
        state = SimpleNamespace(name=service.state("SUCCEEDED", "FAILED"))
        finished = SimpleNamespace(state=state)
        return SimpleNamespace(
            result=lambda timeout: _operation_result(service, finished, timeout), cancel=service.cancel
        )

    adapter._batch_client = SimpleNamespace(create_batch=create)
    adapter._storage_client = _storage_client(service)


def _script_livy(adapter: Any, service: ScriptedService, stack: ExitStack) -> None:
    from benchbox.platforms.azure import spark_execution_utils

    def respond(payload: dict[str, Any]) -> Any:
        return SimpleNamespace(status_code=200, text="", json=lambda: payload, raise_for_status=lambda: None)

    def post(url: str, **options: Any) -> Any:
        if url.endswith("/cancel"):
            return service.cancel(url=url)
        service.submit(options["json"]["code"])
        return respond({"id": 1})

    def get(url: str, **_: Any) -> Any:
        state = service.state("available", "error", "running")
        if state != "available":
            return respond({"state": state})
        fields = [{"name": name} for name in COLUMNS]
        rows = [list(row) for row in service.fetch()]
        truncated = service.failing_stage == "truncate"
        data = {"application/json": {"schema": {"fields": fields}, "data": rows, "truncated": truncated}}
        return respond({"state": "available", "output": {"status": "ok", "data": data}})

    stack.enter_context(patch.object(spark_execution_utils, "livy_post", post))
    stack.enter_context(patch.object(spark_execution_utils, "livy_get", get))
    stack.enter_context(patch.object(spark_execution_utils, "livy_delete", lambda *_, **__: MagicMock()))
    adapter._ensure_session = lambda: 7
    adapter._probed_session_id = 7
    adapter._get_headers = dict


def _script_quanton(adapter: Any, service: ScriptedService, _stack: ExitStack) -> None:
    def request(method: str, path: str, data: dict[str, Any] | None = None, **_: Any) -> dict[str, Any]:
        if path.endswith("/cancel"):
            service.cancel(path=path)
            return {}
        if method == "POST":
            service.submit((data or {})["sql"])
            return {"job_id": STATEMENT_ID}
        if path.endswith("/results"):
            return {"rows": [dict(zip(COLUMNS, row, strict=True)) for row in service.fetch()]}
        return {"state": service.state("SUCCEEDED", "FAILED"), "duration_seconds": 1.0}

    adapter._client._request = request
    adapter._s3_client = _s3_client(service)


@dataclass(frozen=True)
class Recipe:
    connect: Callable[[ScriptedService], Any] = _cursor_connection
    config: dict[str, Any] = field(default_factory=dict)
    script: Callable[..., Any] | None = None
    flags: tuple[str, ...] = ()
    clients: tuple[str, ...] = ()


_AZURE = {"tenant_id": "tenant", "client_id": "client", "client_secret": "secret", "auth_method": "service_principal"}
_DATABRICKS = {
    "server_hostname": "test.cloud.databricks.com",
    "http_path": "/sql/1.0/warehouses/w",
    "access_token": "t",
}

RECIPES: dict[str, Recipe] = {
    "duckdb": Recipe(_duckdb_connection),
    "ducklake": Recipe(_duckdb_connection),
    "motherduck": Recipe(_duckdb_connection, {"token": "t"}),
    "datafusion": Recipe(_datafusion_connection),
    "sqlite": Recipe(),
    "clickhouse": Recipe(_clickhouse_connection),
    "clickhouse-local": Recipe(_clickhouse_connection),
    "clickhouse-server": Recipe(_clickhouse_connection),
    "clickhouse-cloud": Recipe(_clickhouse_connection, {"host": "h.clickhouse.cloud", "password": "p"}),
    "bigquery": Recipe(
        ScriptedBigQueryClient,
        {"project_id": "proj", "dataset_id": "ds"},
        clients=("bigquery", "storage", "service_account", "google_auth"),
    ),
    "databricks": Recipe(config=_DATABRICKS),
    "databricks-df": Recipe(config={**_DATABRICKS, "execution_mode": "sql"}),
    "snowflake": Recipe(
        config={"account": "a", "username": "u", "password": "p", "compute_resource": "w", "database": "d"},
        clients=("snowflake",),
    ),
    "redshift": Recipe(config={"host": "h.redshift.amazonaws.com", "username": "u", "password": "p"}),
    "trino": Recipe(config={"host": "h"}),
    "presto": Recipe(config={"host": "h"}),
    "starburst": Recipe(config={"host": "h.galaxy.starburst.io", "username": "u@example.com/role", "password": "p"}),
    "postgresql": Recipe(),
    "timescaledb": Recipe(),
    "pg-mooncake": Recipe(),
    "pg-duckdb": Recipe(),
    "cedardb": Recipe(),
    "paradedb": Recipe(),
    "citus": Recipe(),
    "questdb": Recipe(),
    "gizmosql": Recipe(),
    "hardcharger": Recipe(),
    "influxdb": Recipe(),
    "firebolt": Recipe(),
    "starrocks": Recipe(),
    "doris": Recipe(),
    "singlestore": Recipe(clients=("_s2",)),
    "databend": Recipe(
        _databend_connection, {"host": "localhost", "ssl": False, "password": ""}, flags=("DATABEND_AVAILABLE",)
    ),
    "synapse": Recipe(
        config={"server": "ws.sql.azuresynapse.net", "username": "u", "password": "p"}, clients=("pyodbc",)
    ),
    "fabric_dw": Recipe(config={"workspace": "w", "database": "d", **_AZURE}, clients=("pyodbc",)),
    "fabric-lakehouse": Recipe(config={"workspace": "w", "lakehouse": "l", **_AZURE}, clients=("pyodbc",)),
    "athena": Recipe(
        config={"s3_staging_dir": "s3://bucket/path", "region": "us-east-1", "aws_profile": "conformance"},
        clients=("boto3", "athena_connect"),
    ),
    "spark": Recipe(_spark_connection),
    "pyspark": Recipe(_spark_connection),
    "velox": Recipe(_spark_connection),
    "lakesail": Recipe(_spark_connection),
    "snowpark-connect": Recipe(
        _spark_connection,
        {"account": "a", "user": "u", "password": "p"},
        flags=("SNOWPARK_AVAILABLE",),
        clients=("Session",),
    ),
    "glue": Recipe(
        config={"s3_staging_dir": "s3://bucket/data", "job_role": "arn:aws:iam::1:role/r"},
        script=_script_glue,
        flags=("BOTO3_AVAILABLE",),
        clients=("boto3", "CloudSparkStaging"),
    ),
    "emr-serverless": Recipe(
        config={"compute_resource": "app", "s3_staging_dir": "s3://bucket/data", "execution_role_arn": "arn:role"},
        script=_script_emr,
        flags=("BOTO3_AVAILABLE",),
        clients=("CloudSparkStaging",),
    ),
    "athena-spark": Recipe(
        config={"compute_resource": "spark", "s3_staging_dir": "s3://bucket/data"},
        script=_script_athena_spark,
        flags=("BOTO3_AVAILABLE",),
        clients=("boto3", "CloudSparkStaging"),
    ),
    "dataproc": Recipe(
        config={"project_id": "proj", "gcs_staging_dir": "gs://bucket/path"},
        script=_script_dataproc,
        flags=("GOOGLE_CLOUD_AVAILABLE",),
        clients=("dataproc_v1", "storage", "CloudSparkStaging"),
    ),
    "dataproc-serverless": Recipe(
        config={"project_id": "proj", "gcs_staging_dir": "gs://bucket/path"},
        script=_script_dataproc_serverless,
        flags=("GOOGLE_CLOUD_AVAILABLE",),
        clients=("dataproc_v1", "storage", "CloudSparkStaging"),
    ),
    "fabric-spark": Recipe(
        config={"workspace_id": "workspace", "lakehouse_id": "lakehouse"},
        script=_script_livy,
        flags=("AZURE_IDENTITY_AVAILABLE", "REQUESTS_AVAILABLE"),
        clients=("DefaultAzureCredential", "CloudSparkStaging"),
    ),
    "synapse-spark": Recipe(
        config={
            "workspace_name": "w",
            "compute_resource": "pool",
            "storage_account": "account",
            "storage_container": "data",
        },
        script=_script_livy,
        flags=("AZURE_IDENTITY_AVAILABLE", "REQUESTS_AVAILABLE"),
        clients=("DefaultAzureCredential", "CloudSparkStaging"),
    ),
    "quanton": Recipe(
        config={"api_key": "k", "s3_staging_dir": "s3://bucket/data"},
        script=_script_quanton,
        clients=("CloudSparkStaging",),
    ),
}


def sql_adapter_keys() -> list[str]:
    return sorted(entry.key for entry in PLATFORM_MANIFEST if entry.adapter and entry.capabilities.get("supports_sql"))


def managed_job_keys() -> list[str]:
    return sorted(key for key, recipe in RECIPES.items() if recipe.script is not None)


def _sdk_replacements(module: Any, recipe: Recipe) -> dict[str, Any]:
    replacements: dict[str, Any] = {
        **dict.fromkeys(recipe.flags, True),
        **{name: MagicMock(Error=RuntimeError) for name in recipe.clients},
        "check_platform_dependencies": lambda *_, **__: (True, []),
    }
    return {name: value for name, value in replacements.items() if hasattr(module, name)}


def _platform_modules(adapter_class: type) -> list[Any]:
    names = [owner.__module__ for owner in adapter_class.__mro__]
    return [
        importlib.import_module(name)
        for name in dict.fromkeys(names)
        if re.match(r"benchbox\.platforms\.(?!base\.)", name)
    ]


def _build_lane(key: str, service: ScriptedService, stack: ExitStack, config: dict[str, Any]) -> Lane:
    recipe = RECIPES[key]
    adapter_class = PlatformRegistry.get_adapter_class(key)
    for module in _platform_modules(adapter_class):
        for name, value in _sdk_replacements(module, recipe).items():
            stack.enter_context(patch.object(module, name, value))
    adapter = adapter_class(**{**recipe.config, **config})
    adapter.logger = logging.getLogger("benchbox.tests.execution_lifecycle")
    if recipe.script is None:
        return Lane(adapter, recipe.connect(service), service)
    recipe.script(adapter, service, stack)
    return Lane(adapter, MagicMock(), service)


def _find_engine(name: str, package: str | None = None) -> Any:
    return MagicMock() if name == "chdb" else FIND_SPEC(name, package)


@contextmanager
def scripted_lane(key: str, failing_stage: str | None = None, **config: Any) -> Iterator[Lane]:
    clock = ManualClock()
    with ExitStack() as stack:
        stack.enter_context(patch.dict("os.environ"))
        os.environ.pop(FETCH_MODE_ENV, None)
        stack.enter_context(patch("benchbox.utils.clock.perf_counter", clock))
        stack.enter_context(patch("time.sleep", clock.advance))
        stack.enter_context(patch("socket.socket.connect_ex", return_value=errno.ECONNREFUSED))
        stack.enter_context(patch("importlib.util.find_spec", _find_engine))
        yield _build_lane(key, ScriptedService(clock, failing_stage), stack, config)
