from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from benchbox.core.exceptions import ConfigurationError
from benchbox.platforms.base.cloud_spark.external_tables import SparkExternalTableMixin
from benchbox.platforms.base.cloud_spark.staging import CloudSparkStaging
from benchbox.platforms.base.dataset_upload import MARKER_FILENAME
from tests.unit.platforms._object_store import ObjectStore

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REFUSED = (RuntimeError, ValueError, ConfigurationError)
FOREIGN = "finance/orders"
TABLES = ("lineitem", "orders")


@pytest.fixture(autouse=True)
def _drivers(monkeypatch):
    for driver in (
        "athena.athena_connect",
        "athena.boto3",
        "azure_synapse.pyodbc",
        "bigquery.bigquery",
        "bigquery.storage",
        "aws.glue_adapter.boto3",
    ):
        monkeypatch.setattr(f"benchbox.platforms.{driver}", MagicMock(), raising=False)
    for module in ("athena", "azure_synapse", "bigquery", "snowflake"):
        monkeypatch.setattr(
            f"benchbox.platforms.{module}.check_platform_dependencies", lambda *_, **__: (True, []), raising=False
        )
    monkeypatch.setattr("benchbox.platforms.aws.glue_adapter.BOTO3_AVAILABLE", True)
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "GCS_HMAC_ACCESS_KEY", "GCS_HMAC_SECRET"):
        monkeypatch.delenv(name, raising=False)


def _benchmark(paths: dict[str, list[Path]], scale: float, name: str = "tpch") -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        scale_factor=scale,
        tables={table: [str(path) for path in files] for table, files in paths.items()},
        get_schema=lambda: {table: {"columns": [{"name": "id", "type": "BIGINT"}]} for table in paths},
    )


class Platform:
    def __init__(self, store: ObjectStore, tmp_path: Path) -> None:
        self.store = store
        self.tmp_path = tmp_path
        self.tables: dict[str, str] = {}
        self.writes: list[str] = []

    def files(self, version: str, tables: tuple[str, ...] = ("orders",)) -> dict[str, list[Path]]:
        folder = self.tmp_path / version
        folder.mkdir(exist_ok=True)
        paths = {}
        for table in tables:
            path = folder / f"{table}.parquet"
            path.write_text(f"{version} {table}", encoding="utf-8")
            paths[table] = [path]
        return paths

    def load(self, version: str, scale: float = 1.0, tables: tuple[str, ...] = ("orders",)) -> list[str]:
        self.writes = []
        self.run(_benchmark(self.files(version, tables), scale))
        return self.writes

    def run(self, benchmark: SimpleNamespace) -> None:
        raise NotImplementedError

    def move(self, table: str, location: str) -> None:
        raise NotImplementedError


class Athena(Platform):
    def __init__(self, store, tmp_path):
        from benchbox.platforms.athena import AthenaAdapter

        super().__init__(store, tmp_path)
        self.adapter = AthenaAdapter(
            s3_bucket="stage",
            s3_prefix="bench",
            database="db",
            table_mode="external",
            aws_access_key_id="key",
            aws_secret_access_key="secret",
        )
        self.rows: list[tuple] = []

    def execute(self, sql):
        self.rows = [(1,)]
        if "information_schema.tables" in sql:
            self.rows = [(name, "BASE TABLE") for name in self.tables]
        elif sql.startswith("SHOW CREATE TABLE"):
            self.rows = [(line,) for line in self.tables[sql.split()[-1]].splitlines()]
        elif sql.startswith("DROP TABLE"):
            self.writes.append(sql)
            del self.tables[sql.split()[-1]]
        elif sql.startswith("CREATE"):
            self.writes.append(sql)
            name = re.search(r"TABLE (?:IF NOT EXISTS )?(?:\w+\.)?`?(\w+)", sql)[1]
            assert name not in self.tables
            self.tables[name] = sql

    def run(self, benchmark):
        cursor = SimpleNamespace(
            execute=self.execute, fetchall=lambda: self.rows, fetchone=lambda: self.rows[0], close=lambda: None
        )
        schema = "".join(f"CREATE TABLE {table} (id BIGINT);" for table in benchmark.tables)
        with (
            patch.object(self.adapter, "_get_s3_client", return_value=self.store),
            patch.object(self.adapter, "_create_schema_with_tuning", return_value=schema),
        ):
            self.adapter.create_external_tables(benchmark, SimpleNamespace(cursor=lambda: cursor), self.tmp_path)

    def move(self, table, location):
        self.tables[table] = re.sub(r"LOCATION\s+'[^']*'", f"LOCATION '{location}'", self.tables[table])


class Synapse(Platform):
    def __init__(self, store, tmp_path):
        from benchbox.platforms.azure_synapse import AzureSynapseAdapter

        super().__init__(store, tmp_path)
        self.adapter = AzureSynapseAdapter(
            server="s.sql.azuresynapse.net",
            username="u",
            password="p",
            storage_account="account",
            container="box",
            storage_path="bench",
            table_mode="external",
        )
        self.rows: list[tuple] = []

    def execute(self, sql, *_params):
        text = " ".join(sql.split())
        self.rows = [(1,)]
        if text.startswith("SELECT t.name, s.location"):
            source = self.adapter._external_source_location()
            data_source = self.adapter._external_data_source_name()
            self.rows = [(name, source, path, "PARQUET", data_source) for name, path in self.tables.items()]
        elif text.startswith("SELECT t.name, c.name"):
            self.rows = [(name, "id", "bigint", 8, 19, 0) for name in self.tables]
        elif text.startswith("DROP EXTERNAL TABLE"):
            self.writes.append(text)
            del self.tables[re.search(r"\.\[(\w+)\]", text)[1]]
        elif created := re.search(r"CREATE EXTERNAL TABLE \[dbo\]\.\[(\w+)\].*LOCATION = '([^']+)'", text):
            self.writes.append(text)
            assert created[1] not in self.tables
            self.tables[created[1]] = created[2]
        elif "fn_my_permissions" in text or "sys.external_data_sources s LEFT" in text:
            self.rows = []

    def run(self, benchmark):
        cursor = SimpleNamespace(
            execute=self.execute, fetchall=lambda: self.rows, fetchone=lambda: self.rows[0], close=lambda: None
        )
        with (
            patch.object(self.adapter, "_blob_container_client", return_value=self.store),
            patch.object(self.adapter, "refuse_to_replace_real_tables"),
            patch.object(self.adapter, "_remove_unused_external_objects"),
        ):
            self.adapter.create_external_tables(benchmark, SimpleNamespace(cursor=lambda: cursor), self.tmp_path)

    def move(self, table, location):
        self.tables[table] = f"/{location.split('://', 1)[1]}"


class BigQuery(Platform):
    def __init__(self, store, tmp_path):
        from benchbox.platforms.bigquery import BigQueryAdapter

        super().__init__(store, tmp_path)
        self.adapter = BigQueryAdapter(project_id="p", dataset_id="d", storage_bucket="stage", storage_prefix="bench")

    def run(self, benchmark):
        def query(sql):
            self.writes.append(sql)
            name = re.search(r"EXTERNAL TABLE `p\.d\.(\w+)`", sql)[1]
            self.tables[name] = re.search(r"uris = \['([^']+)'\]", sql)[1]
            return MagicMock()

        connection = MagicMock()
        connection.query.side_effect = query
        connection.list_tables.return_value = [
            SimpleNamespace(table_id=name, table_type="EXTERNAL", reference=name) for name in self.tables
        ]
        connection.get_table.side_effect = lambda name: SimpleNamespace(
            external_data_configuration=SimpleNamespace(source_uris=[self.tables[name]], source_format="PARQUET")
        )
        with (
            patch.object(self.adapter, "_create_storage_bucket", return_value=self.store.bucket("stage")),
            patch.object(self.adapter, "refuse_to_replace_real_tables"),
            patch.object(self.adapter, "_get_table_row_count", return_value=1),
        ):
            self.adapter.create_external_tables(benchmark, connection, self.tmp_path)

    def move(self, table, location):
        self.tables[table.upper()] = f"gs://{location.split('://', 1)[1]}{table}.parquet"


class ClickHouse(Platform):
    def __init__(self, store, tmp_path):
        from benchbox.platforms.clickhouse_cloud import ClickHouseCloudAdapter

        super().__init__(store, tmp_path)
        self.adapter = ClickHouseCloudAdapter(host="h", password="p", s3_staging_url="s3://stage/bench/")

    def execute(self, sql):
        if "as_select" in sql:
            return list(self.tables.items())
        if "system.tables" in sql:
            return [(name, "View") for name in self.tables]
        if created := re.fullmatch(r"CREATE OR REPLACE VIEW (\w+) AS (.*)", sql):
            self.writes.append(sql)
            self.tables[created[1]] = created[2]
        return [(1,)]

    def run(self, benchmark):
        modules = {"boto3": SimpleNamespace(client=lambda *_, **__: self.store)}
        with patch.dict("sys.modules", modules):
            self.adapter._create_external_views(benchmark, SimpleNamespace(execute=self.execute), self.tmp_path)

    def move(self, table, location):
        self.tables[table] = f"SELECT * FROM s3('{location}*.parquet', '', '', 'Parquet')"


class _SparkAdapter(SparkExternalTableMixin):
    platform_name = "spark"
    database = "benchbox"
    s3_staging_dir = "s3://stage/bench"
    requested_table_format = None
    table_format = "parquet"
    force_upload = False
    external_format = None

    def __init__(self, platform):
        self.platform = platform
        self._staging = CloudSparkStaging.from_uri(self.s3_staging_dir)
        self._staging._client = platform.store

    def create_schema(self, benchmark, connection):
        return 0.0

    def execute_query(self, connection, query, query_id, **kwargs):
        if query_id != "spark-table-lookup":
            return {"status": "SUCCESS", "results": [{"row_count": 1}]}
        rows = [
            {
                "tableName": name,
                "information": f"Table: {name}\nType: EXTERNAL\nProvider: parquet\nLocation: {location}\n",
            }
            for name, location in self.platform.tables.items()
        ]
        return {"status": "SUCCESS", "results": rows}

    def _run_spark_ddl(self, statement):
        self.platform.writes.append(statement)
        if statement.startswith("DROP"):
            del self.platform.tables[statement.split(".")[-1]]
        else:
            name, location = re.search(r"benchbox\.(\w+) USING \w+ LOCATION '([^']+)'", statement).groups()
            assert name not in self.platform.tables
            self.platform.tables[name] = location


class Spark(Platform):
    def __init__(self, store, tmp_path):
        super().__init__(store, tmp_path)
        self.adapter = _SparkAdapter(self)

    def run(self, benchmark):
        source = Path(benchmark.tables["orders"][0]).parent
        self.adapter.stage_and_register_tables(
            benchmark, None, source, list(benchmark.tables), "parquet", "parquet", data_files=benchmark.tables
        )

    def move(self, table, location):
        self.tables[table] = location


class Glue(Platform):
    def __init__(self, store, tmp_path):
        from benchbox.platforms.aws import AWSGlueAdapter

        super().__init__(store, tmp_path)
        with patch("benchbox.platforms.aws.glue_adapter.CloudSparkStaging"):
            self.adapter = AWSGlueAdapter(
                s3_staging_dir="s3://stage/bench", job_role="arn:aws:iam::123456789012:role/GlueRole"
            )
        self.adapter._staging = CloudSparkStaging.from_uri("s3://stage/bench")
        self.adapter._staging._client = store
        self.definitions: dict[str, dict] = {}

    def get_table(self, DatabaseName, Name):
        from botocore.exceptions import ClientError

        if Name not in self.definitions:
            raise ClientError({"Error": {"Code": "EntityNotFoundException"}}, "GetTable")
        return {"Table": self.definitions[Name]}

    def write_table(self, DatabaseName, TableInput):
        self.writes.append(TableInput["Name"])
        self.definitions[TableInput["Name"]] = TableInput
        self.tables[TableInput["Name"]] = TableInput["StorageDescriptor"]["Location"]

    def run(self, benchmark):
        client = SimpleNamespace(get_table=self.get_table, create_table=self.write_table, update_table=self.write_table)
        source = Path(benchmark.tables["orders"][0]).parent
        columns = [{"Name": "id", "Type": "bigint"}]
        with (
            patch.object(self.adapter, "_get_glue_client", return_value=client),
            patch.object(self.adapter, "_source_columns", return_value=columns),
        ):
            self.adapter.stage_and_register_tables(
                benchmark, None, source, list(benchmark.tables), "parquet", "parquet", data_files=benchmark.tables
            )

    def move(self, table, location):
        self.definitions[table]["StorageDescriptor"]["Location"] = location
        self.definitions[table]["Parameters"].pop("benchbox_managed", None)
        self.tables[table] = location


MANIFEST_PLATFORMS: dict[str, Callable[..., Platform]] = {
    "athena": Athena,
    "synapse": Synapse,
    "bigquery": BigQuery,
    "clickhouse": ClickHouse,
    "spark": Spark,
    "glue": Glue,
}


def _markers(store: ObjectStore) -> list[str]:
    return [key for key in store.objects if key.endswith(MARKER_FILENAME)]


def _delete_manifests(platform: Platform) -> None:
    for key in _markers(platform.store):
        del platform.store.objects[key]
    if isinstance(platform, Glue):
        for definition in platform.definitions.values():
            definition["Parameters"].pop("benchbox_managed", None)


def _other_benchmark(platform: Platform) -> None:
    for key in _markers(platform.store):
        manifest = json.loads(platform.store.objects[key])
        platform.store.objects[key] = json.dumps(manifest | {"benchmark": "ssb"}).encode()
    if isinstance(platform, Glue):
        for definition in platform.definitions.values():
            definition["Parameters"]["benchbox_benchmark"] = "ssb"


def _foreign(platform: Platform) -> None:
    scheme = "gs" if isinstance(platform, BigQuery) else "abfss" if isinstance(platform, Synapse) else "s3"
    platform.move("orders", f"{scheme}://{FOREIGN}/")


@pytest.fixture(params=MANIFEST_PLATFORMS)
def platform(request, tmp_path) -> Platform:
    return MANIFEST_PLATFORMS[request.param](ObjectStore(), tmp_path)


def test_a_missing_table_is_created_and_an_identical_rerun_changes_nothing(platform) -> None:
    created = platform.load("first")
    tables = dict(platform.tables)

    assert created
    assert not any("DROP" in write for write in created)
    assert platform.load("first") == []
    assert platform.tables == tables


def test_a_table_over_this_benchmarks_data_at_another_scale_is_replaced(platform) -> None:
    platform.load("first", 1.0)
    before = dict(platform.tables)

    assert platform.load("second", 10.0)
    assert platform.tables != before


@pytest.mark.parametrize(
    "spoil", [_delete_manifests, _other_benchmark, _foreign], ids=["no manifest", "other benchmark", "foreign"]
)
def test_a_table_benchbox_cannot_prove_it_made_is_refused_with_nothing_changed(platform, spoil) -> None:
    platform.load("first")
    spoil(platform)
    before = dict(platform.tables)

    with pytest.raises(REFUSED, match="(?i)will not replace the .*orders"):
        platform.load("second", 10.0, TABLES)

    assert platform.writes == []
    assert platform.tables == before


class Hive(Platform):
    def __init__(self, store, tmp_path):
        from benchbox.platforms.base.external_table_mixin import HiveExternalTableMixin

        super().__init__(store, tmp_path)

        class Adapter(HiveExternalTableMixin):
            catalog = "hive"
            schema = "bench"
            staging_root = "s3://stage/bench"
            external_format = None
            requested_table_format = None

            def _resolve_data_files(self, benchmark, data_dir):
                return benchmark.tables

        self.adapter = Adapter()
        self.rows: list[tuple] = []

    def execute(self, sql):
        text = " ".join(sql.split())
        self.rows = [(1,)]
        if "information_schema.tables" in text:
            self.rows = [(name, "BASE TABLE") for name in self.tables]
        elif "information_schema.columns" in text:
            self.rows = [(name, "id", "bigint") for name in self.tables]
        elif text.startswith("SHOW CREATE TABLE"):
            location = self.tables[text.split(".")[-1]]
            self.rows = [(f"CREATE TABLE t (id bigint) WITH (external_location = '{location}', format = 'PARQUET')",)]
        elif created := re.search(r"CREATE TABLE hive\.bench\.(\w+) .*external_location = '([^']+)'", text):
            self.writes.append(text)
            assert created[1] not in self.tables
            self.tables[created[1]] = created[2]
        elif text.startswith("DROP"):
            self.writes.append(text)
            del self.tables[text.split(".")[-1]]

    def run(self, benchmark):
        cursor = SimpleNamespace(
            execute=self.execute, fetchall=lambda: self.rows, fetchone=lambda: self.rows[0], close=lambda: None
        )
        self.adapter.create_external_tables(benchmark, SimpleNamespace(cursor=lambda: cursor), self.tmp_path)

    def move(self, table, location):
        self.tables[table] = location


class Databricks(Platform):
    def __init__(self, store, tmp_path):
        from benchbox.platforms.databricks.adapter import DatabricksAdapter

        super().__init__(store, tmp_path)
        self.adapter = object.__new__(DatabricksAdapter)
        self.adapter.__dict__.update(
            catalog="main", schema="bench", external_format=None, requested_table_format=None, logger=MagicMock()
        )
        self.rows: list[tuple] = []

    def execute(self, sql):
        self.rows = [(1,)]
        if "information_schema.tables" in sql:
            self.rows = [(name, "EXTERNAL") for name in self.tables]
        elif sql.startswith("DESCRIBE"):
            location = self.tables[sql.split()[-1].lower()]
            self.rows = [
                ("id", "bigint"),
                ("# Detailed Table Information", ""),
                ("Provider", "parquet"),
                ("Location", location),
            ]
        elif "_metadata.file_path" in sql:
            self.rows = []
        elif created := re.search(r"CREATE TABLE (\w+) USING PARQUET LOCATION '([^']+)'", sql):
            self.writes.append(sql)
            assert created[1].lower() not in self.tables
            self.tables[created[1].lower()] = created[2]
        elif sql.startswith("DROP"):
            self.writes.append(sql)
            del self.tables[sql.split()[-1].lower()]

    def run(self, benchmark):
        cursor = SimpleNamespace(
            execute=self.execute, fetchall=lambda: self.rows, fetchone=lambda: self.rows[0], close=lambda: None
        )
        files = {table: f"dbfs:/x/{table}/{table}.parquet" for table in benchmark.tables}
        with (
            patch.object(self.adapter, "_resolve_databricks_data_files", return_value=files),
            patch.object(self.adapter, "_resolve_stage_root", return_value="dbfs:/x"),
            patch.object(self.adapter, "_maybe_upload_to_uc_volume", side_effect=lambda tables, *_: tables),
            patch.object(self.adapter, "_resolve_file_uri_and_delimiter", side_effect=lambda path, _: (path, None)),
        ):
            self.adapter.create_external_tables(benchmark, SimpleNamespace(cursor=lambda: cursor), self.tmp_path)

    def move(self, table, location):
        self.tables[table] = location


@pytest.mark.parametrize("make", [Hive, Databricks], ids=["trino", "databricks"])
def test_without_a_manifest_only_missing_or_identical_tables_are_accepted(make, tmp_path) -> None:
    platform = make(ObjectStore(), tmp_path)
    assert platform.load("first")
    assert platform.load("second", 10.0) == []

    platform.move("orders", f"s3://{FOREIGN}/")
    with pytest.raises(REFUSED, match="will not replace the external table.*orders"):
        platform.load("second", 10.0, TABLES)

    assert platform.writes == []
    assert platform.tables == {"orders": f"s3://{FOREIGN}/"}


@pytest.mark.parametrize(
    ("parameters", "replaced"),
    [
        ({"benchbox_managed": "true"}, True),
        ({"benchbox_managed": "true", "benchbox_benchmark": "tpch"}, True),
        ({"benchbox_managed": "true", "benchbox_benchmark": "ssb"}, False),
        ({}, False),
    ],
    ids=["mark without a benchmark", "marked", "marked for another benchmark", "unmarked"],
)
def test_glue_mark_is_evidence_without_a_manifest(tmp_path, parameters, replaced) -> None:
    platform = Glue(ObjectStore(), tmp_path)
    platform.load("first")
    platform.move("orders", "s3://elsewhere/orders/")
    platform.definitions["orders"]["Parameters"] = {"classification": "parquet", **parameters}

    with contextlib.nullcontext() if replaced else pytest.raises(ConfigurationError, match="orders"):
        platform.load("first")

    assert bool(platform.writes) is replaced


class Snowflake(Platform):
    def __init__(self, store, tmp_path, stage_root="s3://bucket/sf1"):
        from benchbox.platforms.snowflake import SnowflakeAdapter

        super().__init__(store, tmp_path)
        self.adapter = object.__new__(SnowflakeAdapter)
        self.adapter.__dict__.update(
            database="BENCH",
            schema="PUBLIC",
            staging_root=stage_root,
            delta_table_format="DELTA",
            external_format=None,
            requested_table_format=None,
            logger=MagicMock(),
            log_operation_start=MagicMock(),
            log_operation_complete=MagicMock(),
        )
        self.comments: dict[str, str | None] = {}
        self.rows: list[tuple] = []

    def execute(self, sql, *_args):
        text = " ".join(sql.split())
        self.rows = [(1,)]
        if "information_schema.external_tables" in text:
            self.rows = [(name, location, "PARQUET", self.comments[name]) for name, location in self.tables.items()]
        elif "information_schema.columns" in text:
            self.rows = [
                (name, column, kind, None, precision, scale)
                for name in self.tables
                for column, kind, precision, scale in (("VALUE", "VARIANT", None, None), ("ID", "NUMBER", 38, 0))
            ]
        elif "information_schema.tables" in text:
            self.rows = [(name, "EXTERNAL TABLE", "NO", None) for name in self.tables]
        elif "INFER_SCHEMA" in text:
            self.rows = [("id", "orders.parquet")]
        elif created := re.search(r"EXTERNAL TABLE (\w+) .* LOCATION=(\S+) .*?(?:COMMENT='([^']*)')?$", text):
            self.writes.append(text)
            self.tables[created[1]] = created[2]
            self.comments[created[1]] = created[3]

    def run(self, benchmark):
        cursor = SimpleNamespace(
            execute=self.execute, fetchall=lambda: self.rows, fetchone=lambda: self.rows[0], close=lambda: None
        )
        with patch.object(self.adapter, "_resolve_data_files", return_value=SimpleNamespace(tables=benchmark.tables)):
            self.adapter.create_external_tables(benchmark, SimpleNamespace(cursor=lambda: cursor), self.tmp_path)

    def files(self, version, tables=("orders",)):
        return {table: [f"s3://cloud/{table}.parquet"] for table in tables}


@pytest.mark.parametrize(
    ("comment", "replaced"),
    [
        ("BenchBox external table benchmark=tpch", True),
        ("BenchBox external table benchmark=ssb", False),
        (None, False),
    ],
    ids=["marked", "marked for another benchmark", "unmarked"],
)
def test_snowflake_replaces_only_marked_tables_when_the_staging_root_changes(tmp_path, comment, replaced) -> None:
    platform = Snowflake(ObjectStore(), tmp_path)
    assert platform.load("first")
    assert platform.comments["ORDERS"] == "BenchBox external table benchmark=tpch"
    assert platform.load("first") == []

    platform.comments["ORDERS"] = comment
    assert platform.load("first") == []

    platform.adapter.staging_root = "s3://bucket/sf10"
    before = dict(platform.tables)
    with contextlib.nullcontext() if replaced else pytest.raises(RuntimeError, match="(?i)orders.*Drop them once"):
        platform.load("first", 10.0, TABLES)

    assert bool(platform.writes) is replaced
    assert (platform.tables != before) is replaced
