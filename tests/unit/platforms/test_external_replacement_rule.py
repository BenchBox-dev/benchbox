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
COLUMNS = [
    ("id", "BIGINT"),
    ("flag", "CHAR(1)"),
    ("name", "VARCHAR(25)"),
    ("price", "DECIMAL(15,2)"),
    ("ratio", "REAL"),
]
HIVE_TYPES = ["bigint", "string", "string", "decimal(15,2)", "float"]
ENGINE_TYPES = ["bigint", "char(1)", "varchar(25)", "decimal(15,2)", "real"]
SYNAPSE_TYPES = [
    ("bigint", 8, 19, 0),
    ("char", 1, 0, 0),
    ("varchar", 25, 0, 0),
    ("decimal", 9, 15, 2),
    ("real", 4, 24, 0),
]
SNOWFLAKE_TYPES = [
    ("NUMBER", None, 38, 0),
    ("TEXT", 1, None, None),
    ("TEXT", 25, None, None),
    ("NUMBER", None, 15, 2),
    ("FLOAT", None, None, None),
]


def _ddl(table: str) -> str:
    return f"CREATE TABLE {table} ({', '.join(f'{name} {kind}' for name, kind in COLUMNS)});"


def _schema(tables) -> dict:
    return {table: {"columns": [{"name": name, "type": kind} for name, kind in COLUMNS]} for table in tables}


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
        get_schema=lambda: _schema(paths),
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
            ddl = self.tables[sql.split()[-1]]
            for written, reported in (
                ("BIGINT", "bigint"),
                ("STRING", "string"),
                ("DECIMAL", "decimal"),
                ("FLOAT", "float"),
            ):
                ddl = ddl.replace(written, reported)
            self.rows = [(line,) for line in ddl.splitlines()]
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
        schema = "".join(_ddl(table) for table in benchmark.tables)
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
        self.views: set[str] = set()
        self.format_type: object = "PARQUET"
        self.data_sources: dict[str, str] = {}

    def execute(self, sql, *_params):
        text = " ".join(sql.split())
        self.rows = [(1,)]
        if "UNION ALL SELECT name, 1 FROM sys.views" in text:
            self.rows = [(name, 0) for name in self.tables] + [(name, 1) for name in self.views]
        elif text.startswith("SELECT t.name, s.location"):
            source = self.adapter._external_source_location()
            self.rows = [
                (name, source, path, self.format_type, self.data_sources[name]) for name, path in self.tables.items()
            ]
        elif text.startswith("SELECT t.name, c.name"):
            self.rows = [
                (name, column, *kind)
                for name in self.tables
                for (column, _), kind in zip(COLUMNS, SYNAPSE_TYPES, strict=True)
            ]
        elif text.startswith("DROP EXTERNAL TABLE"):
            self.writes.append(text)
            del self.tables[re.search(r"\.\[(\w+)\]", text)[1]]
        elif created := re.search(r"CREATE EXTERNAL TABLE \[dbo\]\.\[(\w+)\].*LOCATION = '([^']+)'", text):
            self.writes.append(text)
            assert created[1] not in self.tables
            self.tables[created[1]] = created[2]
            self.data_sources[created[1]] = re.search(r"DATA_SOURCE = \[(\w+)\]", text)[1]
        elif "fn_my_permissions" in text or "sys.external_data_sources s LEFT" in text:
            self.rows = []

    def run(self, benchmark):
        cursor = SimpleNamespace(
            execute=self.execute, fetchall=lambda: self.rows, fetchone=lambda: self.rows[0], close=lambda: None
        )
        with (
            patch.object(self.adapter, "_blob_container_client", return_value=self.store),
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
        self.views: set[str] = set()

    def run(self, benchmark):
        def query(sql):
            self.writes.append(sql)
            name = re.search(r"EXTERNAL TABLE `p\.d\.(\w+)`", sql)[1]
            assert ("OR REPLACE" in sql) == (name in self.tables)
            self.tables[name] = re.search(r"uris = \['([^']+)'\]", sql)[1]
            return MagicMock()

        connection = MagicMock()
        connection.query.side_effect = query
        connection.list_tables.return_value = [
            SimpleNamespace(table_id=name, table_type="EXTERNAL", reference=name) for name in self.tables
        ] + [SimpleNamespace(table_id=name, table_type="VIEW", reference=name) for name in self.views]
        connection.get_table.side_effect = lambda name: SimpleNamespace(
            external_data_configuration=SimpleNamespace(source_uris=[self.tables[name]], source_format="PARQUET"),
            schema=[SimpleNamespace(name=column) for column, _ in COLUMNS],
        )
        with (
            patch.object(self.adapter, "_create_storage_bucket", return_value=self.store.bucket("stage")),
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
        if created := re.fullmatch(r"CREATE (OR REPLACE )?VIEW (\w+) AS (.*)", sql):
            self.writes.append(sql)
            assert bool(created[1]) == (created[2] in self.tables)
            self.tables[created[2]] = created[3]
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
        columns = [{"Name": name, "Type": kind} for (name, _), kind in zip(COLUMNS, HIVE_TYPES, strict=True)]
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


def _state(platform: Platform) -> tuple:
    return (
        dict(platform.tables),
        dict(platform.store.objects),
        len(platform.store.uploads),
        dict(getattr(platform, "volume", {})),
        list(getattr(platform, "created_volumes", [])),
    )


def _assert_refused(platform: Platform, tables, match: str = "(?i)will not replace the .*orders") -> None:
    before = _state(platform)

    with pytest.raises(REFUSED, match=match):
        platform.load("second", 10.0, tables)

    assert platform.writes == []
    assert _state(platform) == before


def _unlist_table(platform: Platform) -> None:
    for key in _markers(platform.store):
        manifest = json.loads(platform.store.objects[key])
        platform.store.objects[key] = json.dumps(manifest | {"tables": {"elsewhere": {"files": {}}}}).encode()
    if isinstance(platform, Glue):
        for definition in platform.definitions.values():
            definition["Parameters"].pop("benchbox_managed", None)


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
    "spoil",
    [_delete_manifests, _other_benchmark, _foreign, _unlist_table],
    ids=["no manifest", "other benchmark", "foreign", "table not in the manifest"],
)
def test_a_table_benchbox_cannot_prove_it_made_is_refused_with_nothing_changed(platform, spoil) -> None:
    platform.load("first")
    spoil(platform)

    _assert_refused(platform, TABLES)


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
        self.column_types = list(ENGINE_TYPES)
        self.file_format = "PARQUET"
        self.views: set[str] = set()

    def execute(self, sql):
        text = " ".join(sql.split())
        self.rows = [(1,)]
        if "information_schema.tables" in text:
            self.rows = [(name, "BASE TABLE") for name in self.tables] + [(name, "VIEW") for name in self.views]
        elif "information_schema.columns" in text:
            self.rows = [
                (name, column, self.column_types[index])
                for name in self.tables
                for index, (column, _) in enumerate(COLUMNS)
            ]
        elif text.startswith("SHOW CREATE TABLE"):
            location = self.tables[text.split(".")[-1]]
            self.rows = [
                (f"CREATE TABLE t (id bigint) WITH (external_location = '{location}', format = '{self.file_format}')",)
            ]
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
            catalog="main",
            schema="bench",
            external_format=None,
            requested_table_format=None,
            logger=MagicMock(),
            server_hostname="h",
            access_token="t",
            force_upload=False,
        )
        self.rows: list[tuple] = []
        self.volume: dict[str, bytes] = {}
        self.created_volumes: list[str] = []
        self.views: set[str] = set()

    def execute(self, sql):
        self.rows = [(1,)]
        if "information_schema.tables" in sql:
            self.rows = [(name, "EXTERNAL") for name in self.tables] + [(name, "VIEW") for name in self.views]
        elif sql.startswith("DESCRIBE"):
            location = self.tables[sql.split(".")[-1].lower()]
            self.rows = [
                *zip([name for name, _ in COLUMNS], ENGINE_TYPES, strict=True),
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

    def files(self, version, tables=("orders",)):
        paths = {}
        for table in tables:
            path = self.tmp_path / "local" / table / f"{table}.parquet"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"{version} {table}", encoding="utf-8")
            paths[table] = [path]
        return paths

    def run(self, benchmark):
        cursor = SimpleNamespace(
            execute=self.execute, fetchall=lambda: self.rows, fetchone=lambda: self.rows[0], close=lambda: None
        )
        files = {table: str(paths[0]) for table, paths in benchmark.tables.items()}
        workspace = SimpleNamespace(
            files=SimpleNamespace(upload=lambda path, content, overwrite: self.volume.__setitem__(path, content.read()))
        )
        with (
            patch.dict("sys.modules", {"databricks.sdk": SimpleNamespace(WorkspaceClient=lambda **_: workspace)}),
            patch.object(self.adapter, "_resolve_databricks_data_files", return_value=files),
            patch.object(self.adapter, "_resolve_stage_root", return_value="dbfs:/Volumes/main/bench/data"),
            patch.object(self.adapter, "_try_reuse_uc_volume_data", return_value=None),
            patch.object(
                self.adapter, "_ensure_uc_volume_exists", side_effect=lambda *_: self.created_volumes.append("data")
            ),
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

    _assert_refused(platform, TABLES, "will not replace the external table.*orders")


@pytest.mark.parametrize(("change", "value"), [("column_types", "double"), ("file_format", "ORC")])
def test_trino_refuses_a_table_at_the_same_location_that_differs(tmp_path, change, value) -> None:
    platform = Hive(ObjectStore(), tmp_path)
    platform.load("first")
    setattr(platform, change, [*ENGINE_TYPES[:-1], value] if change == "column_types" else value)

    _assert_refused(platform, TABLES, "will not replace the external table.*orders")


@pytest.mark.parametrize(
    "make", [Hive, Databricks, Synapse, BigQuery], ids=["trino", "databricks", "synapse", "bigquery"]
)
def test_an_existing_view_is_refused_before_anything_is_created(make, tmp_path) -> None:
    platform = make(ObjectStore(), tmp_path)
    platform.views = {"orders"}

    _assert_refused(platform, TABLES, "existing view.*orders")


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
            iceberg_external_volume="VOL",
            iceberg_catalog="OBJECT_STORE",
            external_format=None,
            requested_table_format=None,
            logger=MagicMock(),
            log_operation_start=MagicMock(),
            log_operation_complete=MagicMock(),
        )
        self.comments: dict[str, str | None] = {}
        self.table_formats: dict[str, str] = {}
        self.iceberg: set[str] = set()
        self.statements: list[str] = []
        self.rows: list[tuple] = []
        self.description: list[tuple] = []
        self.stored: dict[str, str] = {}
        self.sources: dict[str, object] | None = None
        self.staged_names = [column for column, _ in COLUMNS]

    def execute(self, sql, *_args):
        text = " ".join(sql.split())
        self.statements.append(text)
        self.rows = [(1,)]
        external = [name for name in self.tables if name not in self.iceberg]
        if "information_schema.external_tables" in text:
            self.rows = [(name, self.tables[name], "PARQUET", self.comments[name]) for name in external]
        elif "information_schema.columns" in text:
            self.rows = [
                (name, column, *kind)
                for name in external
                for (column, _), kind in zip(
                    [("VALUE", ""), *COLUMNS], [("VARIANT", None, None, None), *SNOWFLAKE_TYPES], strict=True
                )
            ]
        elif text == "SHOW EXTERNAL TABLES":
            self.description = [("created_on",), ("name",), ("table_format",)]
            self.rows = [(None, name, self.table_formats.get(name, "UNSPECIFIED")) for name in external]
        elif "is_iceberg = 'YES'" in text:
            self.rows = [(name, self.comments[name]) for name in self.iceberg]
        elif "information_schema.tables" in text:
            self.rows = [
                (name, "BASE TABLE", "YES", self.comments[name])
                if name in self.iceberg
                else (name, "EXTERNAL TABLE", "NO", None)
                for name in self.tables
            ]
        elif "INFER_SCHEMA" in text:
            self.rows = [(column, "orders.parquet") for column in self.staged_names]
        elif created := re.search(
            r"^CREATE (OR REPLACE )?(EXTERNAL|ICEBERG) TABLE (\w+) .*?COMMENT ?= ?'([^']*)'", text
        ):
            replace, kind, name, comment = created.groups()
            assert bool(replace) == (name in self.tables)
            self.writes.append(text)
            location = re.search(r"LOCATION=(\S+)", text)
            self.tables[name] = location[1] if location else "iceberg"
            self.comments[name] = comment
            if kind == "ICEBERG":
                self.iceberg.add(name)
            if "TABLE_FORMAT=DELTA" in text:
                self.table_formats[name] = "DELTA"

    def run(self, benchmark):
        platform = self

        class Cursor:
            execute = platform.execute

            @property
            def description(self):
                return platform.description

            def fetchall(self):
                return platform.rows

            def fetchone(self):
                return platform.rows[0]

            def close(self):
                pass

        cursor = Cursor()
        tables = self.sources or benchmark.tables
        with patch.object(self.adapter, "_resolve_data_files", return_value=SimpleNamespace(tables=tables)):
            self.adapter.create_external_tables(benchmark, SimpleNamespace(cursor=lambda: cursor), self.tmp_path)

    def files(self, version, tables=("orders",)):
        return {table: [f"s3://cloud/{table}.parquet"] for table in tables}

    def unmark(self) -> None:
        self.comments = dict.fromkeys(self.comments)


def _delta(folder: Path, columns) -> Path:
    import pyarrow as pa
    import pyarrow.parquet as pq

    (folder / "_delta_log").mkdir(parents=True, exist_ok=True)
    (folder / "_delta_log" / "00000000000000000000.json").write_text("{}", encoding="utf-8")
    pq.write_table(pa.table({name: ["x"] for name in columns}), folder / "part-0.parquet")
    return folder


def _iceberg(tmp_path: Path, source: str) -> Path:
    folder = tmp_path / "iceberg" / "orders"
    (folder / "metadata").mkdir(parents=True, exist_ok=True)
    (folder / "metadata" / "v1.metadata.json").write_text(json.dumps({"location": source}), encoding="utf-8")
    return folder


def test_snowflake_keeps_an_identical_unmarked_table_with_catalog_type_spellings(tmp_path) -> None:
    platform = Snowflake(ObjectStore(), tmp_path)
    platform.load("first")
    platform.unmark()

    assert platform.load("first") == []


def test_snowflake_marked_and_unmarked_tables_of_another_table_format(tmp_path) -> None:
    platform = Snowflake(ObjectStore(), tmp_path)
    platform.load("first")
    delta = _delta(tmp_path / "delta" / "orders", [column for column, _ in COLUMNS])
    platform.sources = {"orders": [delta]}

    platform.unmark()
    _assert_refused(platform, ("orders",), "(?i)orders")

    platform.comments["orders".upper()] = "BenchBox external table benchmark=tpch definition=0123456789abcdef"
    assert "CREATE OR REPLACE EXTERNAL TABLE ORDERS" in platform.load("first")[0]
    assert platform.table_formats == {"ORDERS": "DELTA"}
    assert platform.load("first") == []
    platform.unmark()
    assert platform.load("first") == []


def test_snowflake_rebuilds_a_marked_table_when_a_column_expression_changes(tmp_path) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    platform = Snowflake(ObjectStore(), tmp_path)
    local = tmp_path / "orders.parquet"
    platform.sources = {"orders": [local]}
    pq.write_table(pa.table({name.upper(): ["x"] for name, _ in COLUMNS}), local)
    platform.staged_names = [column.upper() for column, _ in COLUMNS]
    platform.load("first")
    pq.write_table(pa.table({name: ["x"] for name, _ in COLUMNS}), local)
    platform.staged_names = [column for column, _ in COLUMNS]

    [write] = platform.load("first")

    assert 'VALUE:"id"' in write


@pytest.mark.parametrize(
    "change",
    [{"staging_root": "s3://other/sf1"}, {"iceberg_external_volume": "OTHER"}, {"iceberg_catalog": "OTHER"}],
    ids=["bucket", "volume", "catalog"],
)
def test_snowflake_iceberg_is_kept_without_a_refresh_and_replaced_when_its_source_moves(tmp_path, change) -> None:
    platform = Snowflake(ObjectStore(), tmp_path)
    platform.sources = {"orders": [_iceberg(tmp_path, "s3://bucket/sf1/bench/orders")]}
    platform.load("first")
    platform.statements.clear()

    assert platform.load("first") == []
    assert not any("REFRESH" in statement for statement in platform.statements)

    platform.adapter.__dict__.update(change)
    _iceberg(tmp_path, f"{platform.adapter.staging_root}/bench/orders")
    [write] = platform.load("first")

    assert write.startswith("CREATE OR REPLACE ICEBERG TABLE ORDERS")


def test_snowflake_iceberg_is_replaced_when_its_metadata_file_changes(tmp_path) -> None:
    platform = Snowflake(ObjectStore(), tmp_path)
    source = "s3://bucket/sf1/bench/orders"
    platform.sources = {"orders": [_iceberg(tmp_path, source)]}
    platform.load("first")
    (platform.sources["orders"][0] / "metadata" / "v2.metadata.json").write_text(
        json.dumps({"location": source}), encoding="utf-8"
    )

    [write] = platform.load("first")

    assert "v2.metadata.json" in write


def test_bigquery_does_not_replace_a_table_that_differs_only_in_case(tmp_path) -> None:
    platform = BigQuery(ObjectStore(), tmp_path)
    platform.tables["orders"] = "gs://finance/orders.parquet"

    _assert_refused(platform, ("orders",))


def test_bigquery_checks_every_format_before_uploading_any(tmp_path) -> None:
    platform = BigQuery(ObjectStore(), tmp_path)
    platform.adapter.biglake_connection = "p.us.c"
    platform.tables["ORDERS"] = "gs://finance/orders.parquet"
    delta = _delta(tmp_path / "delta" / "lineitem", [column for column, _ in COLUMNS])
    files = platform.files("first", ("orders",)) | {"lineitem": [delta]}
    before = _state(platform)

    with pytest.raises(RuntimeError, match="will not replace the external table.*ORDERS"):
        platform.run(_benchmark(files, 1.0))

    assert platform.writes == []
    assert _state(platform) == before


def test_spark_stops_when_it_cannot_list_the_existing_tables(tmp_path) -> None:
    platform = Spark(ObjectStore(), tmp_path)
    platform.adapter.execute_query = lambda *_, **__: {"status": "FAILED", "error": "throttled"}

    with pytest.raises(ConfigurationError, match="no table was changed.*throttled"):
        platform.load("first")

    assert platform.writes == []
    assert platform.store.uploads == []


def test_synapse_format_code_is_accepted_and_a_rotated_key_replaces_the_table(tmp_path) -> None:
    platform = Synapse(ObjectStore(), tmp_path)
    platform.load("first")
    platform.format_type = 3
    assert any("DROP EXTERNAL TABLE" in write for write in platform.load("first"))

    platform.format_type = "PARQUET"
    platform.load("first")
    platform.adapter.storage_sas_token = "sv=rotated"

    assert any("DROP EXTERNAL TABLE" in write for write in platform.load("first"))


def _supplied_file(uri: str = "s3://data/orders.parquet") -> SimpleNamespace:
    return SimpleNamespace(
        name="tpch", scale_factor=1.0, tables={"orders": [uri]}, get_schema=lambda: _schema(["orders"])
    )


def test_clickhouse_reissues_an_identical_view_with_new_credentials_without_logging_them(
    tmp_path, monkeypatch, caplog
) -> None:
    platform = ClickHouse(ObjectStore(), tmp_path)
    platform.tables["orders"] = "SELECT * FROM s3('s3://data/orders.parquet', 'OLD', '[HIDDEN]', 'Parquet')"
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "NEWKEY")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "NEWSECRET")

    platform.run(_supplied_file())

    assert "'NEWKEY', 'NEWSECRET'" in platform.writes[0]
    assert "NEWSECRET" not in caplog.text


def test_clickhouse_does_not_reissue_a_view_with_other_settings(tmp_path, monkeypatch) -> None:
    platform = ClickHouse(ObjectStore(), tmp_path)
    platform.tables["orders"] = "SELECT * FROM s3('s3://data/orders.parquet', 'OLD', 'x', 'Parquet', 'id Int64')"
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "NEWKEY")
    before = _state(platform)

    with pytest.raises(RuntimeError, match="orders"):
        platform.run(_supplied_file())

    assert platform.writes == []
    assert _state(platform) == before


@pytest.mark.parametrize(
    ("comment", "replaced"),
    [
        ("BenchBox external table benchmark=tpch definition=0123456789abcdef", True),
        ("BenchBox external table benchmark=ssb definition=0123456789abcdef", False),
        (None, False),
    ],
    ids=["marked", "marked for another benchmark", "unmarked"],
)
def test_snowflake_replaces_only_marked_tables_when_the_staging_root_changes(tmp_path, comment, replaced) -> None:
    platform = Snowflake(ObjectStore(), tmp_path)
    assert platform.load("first")
    assert re.fullmatch(r"BenchBox external table benchmark=tpch definition=[0-9a-f]{16}", platform.comments["ORDERS"])
    assert platform.load("first") == []

    platform.comments["ORDERS"] = comment
    platform.adapter.staging_root = "s3://bucket/sf10"
    before = dict(platform.tables)
    with contextlib.nullcontext() if replaced else pytest.raises(RuntimeError, match="(?i)orders.*Drop them once"):
        platform.load("first", 10.0, TABLES)

    assert bool(platform.writes) is replaced
    assert (platform.tables != before) is replaced
