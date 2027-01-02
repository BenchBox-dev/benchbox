from __future__ import annotations

import contextlib
import json
import re
import sys
import traceback
from collections.abc import Callable
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.core.exceptions import ConfigurationError
from benchbox.platforms.base.cloud_spark.external_tables import SparkExternalTableMixin
from benchbox.platforms.base.cloud_spark.staging import CloudSparkStaging
from benchbox.platforms.base.connection_lifecycle import DATABASE_MARKER
from benchbox.platforms.base.dataset_upload import MARKER_FILENAME
from benchbox.platforms.base.external_objects import ExternalDefinition
from benchbox.utils.format_converters.base import ArrowTypeMapper
from tests.unit.platforms._object_store import ObjectStore
from tests.unit.platforms.test_redshift_adapter import _make_real_iceberg_table

pytestmark = [pytest.mark.unit, pytest.mark.medium]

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
DESCRIBED_TYPES = ["bigint", "string", "string", "decimal(15,2)", "float"]
ENGINE_TYPES = ["bigint", "char(1)", "varchar(25)", "decimal(15,2)", "real"]
SYNAPSE_TYPES = [
    ("bigint", 8, 19, 0),
    ("char", 1, 0, 0),
    ("varchar", 25, 0, 0),
    ("decimal", 9, 15, 2),
    ("real", 4, 24, 0),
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

    def create(self, benchmark: SimpleNamespace, connection: object) -> None:
        self.adapter.create_external_tables(benchmark, connection, self.tmp_path)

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
            self.create(benchmark, SimpleNamespace(cursor=lambda: cursor))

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
        self.reject_value = 0.0
        self.collation = "SQL_Latin1_General_CP1_CI_AS"
        self.database_collation = "SQL_Latin1_General_CP1_CI_AS"

    def execute(self, sql, *_params):
        text = " ".join(sql.split())
        self.rows = [(1,)]
        if "UNION ALL SELECT name, 1 FROM sys.views" in text:
            self.rows = [(name, 0) for name in self.tables] + [(name, 1) for name in self.views]
        elif text.startswith("SELECT t.name, s.location"):
            source = self.adapter._external_source_location()
            self.rows = [
                (name, source, path, self.format_type, self.data_sources[name], self.reject_value)
                for name, path in self.tables.items()
            ]
        elif text.startswith("SELECT t.name, c.name"):
            self.rows = [
                (name, column, *kind, self.collation if "char" in kind[0] else None)
                for name in self.tables
                for (column, _), kind in zip(COLUMNS, SYNAPSE_TYPES, strict=True)
            ]
        elif "DATABASEPROPERTYEX" in text:
            self.rows = [(self.database_collation,)]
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
            self.create(benchmark, SimpleNamespace(cursor=lambda: cursor))

    def move(self, table, location):
        self.tables[table] = f"/{location.split('://', 1)[1]}"


class BigQuery(Platform):
    def __init__(self, store, tmp_path):
        from benchbox.platforms.bigquery import BigQueryAdapter

        super().__init__(store, tmp_path)
        self.adapter = BigQueryAdapter(project_id="p", dataset_id="d", storage_bucket="stage", storage_prefix="bench")
        self.views: set[str] = set()
        self.configuration: dict[str, object] = {
            "source_format": "PARQUET",
            "connection_id": None,
            "decimal_target_types": None,
        }

    def run(self, benchmark):
        def query(sql):
            self.writes.append(sql)
            name = re.search(r"EXTERNAL TABLE `p\.d\.(\w+)`", sql)[1]
            assert ("OR REPLACE" in sql) == (name in self.tables)
            uris = re.search(r"uris = \[(.*?)\]", sql, re.DOTALL)[1]
            self.tables[name] = "\n".join(sorted(re.findall(r"'([^']+)'", uris)))
            return MagicMock()

        connection = MagicMock()
        connection.query.side_effect = query
        connection.list_tables.return_value = [
            SimpleNamespace(table_id=name, table_type="EXTERNAL", reference=name) for name in self.tables
        ] + [SimpleNamespace(table_id=name, table_type="VIEW", reference=name) for name in self.views]
        connection.get_table.side_effect = lambda name: SimpleNamespace(
            external_data_configuration=SimpleNamespace(
                source_uris=self.tables[name].split("\n"), **self.configuration
            ),
            schema=[SimpleNamespace(name=column) for column, _ in COLUMNS],
        )
        with (
            patch.object(self.adapter, "_create_storage_bucket", return_value=self.store.bucket("stage")),
            patch.object(self.adapter, "_get_table_row_count", return_value=1),
        ):
            self.create(benchmark, connection)

    def move(self, table, location):
        self.tables[table.upper()] = f"gs://{location.split('://', 1)[1]}{table}.parquet"


class ClickHouse(Platform):
    def __init__(self, store, tmp_path):
        from benchbox.platforms.clickhouse_cloud import ClickHouseCloudAdapter

        super().__init__(store, tmp_path)
        self.adapter = ClickHouseCloudAdapter(host="h", password="p", s3_staging_url="s3://stage/bench/")
        self.adapter.table_mode = "external"
        self.count_error: Exception | None = None
        self.real_tables: set[str] = set()
        self.columns: dict[str, list[str]] = {}

    def execute(self, sql):
        if "system.columns" in sql:
            return [(table, name) for table in self.tables for name in self.columns.get(table, dict(COLUMNS))]
        if "as_select" in sql:
            return list(self.tables.items())
        if "system.tables" in sql:
            return [(name, "View") for name in self.tables] + [(name, "MergeTree") for name in self.real_tables]
        if "COUNT(*)" in sql and self.count_error:
            raise self.count_error
        if created := re.fullmatch(r"CREATE (OR REPLACE )?VIEW (\w+) AS (.*)", sql):
            self.writes.append(sql)
            assert bool(created[1]) == (created[2] in self.tables)
            self.tables[created[2]] = created[3]
        return [(1,)]

    def run(self, benchmark):
        modules = {"boto3": SimpleNamespace(client=lambda *_, **__: self.store)}
        with patch.dict("sys.modules", modules):
            self.create(benchmark, SimpleNamespace(execute=self.execute))

    def move(self, table, location):
        self.tables[table] = f"SELECT * FROM s3('{location}*.parquet', '', '', 'Parquet')"


SPARK_SCHEMA = "Schema: root\n" + "".join(
    f" |-- {name}: {kind} (nullable = true)\n"
    for name, kind in [
        ("id", "long"),
        ("flag", "string"),
        ("name", "string"),
        ("price", "decimal(15,2)"),
        ("ratio", "float"),
    ]
)


def _write_parquet(path: Path, label: str) -> None:
    import decimal

    import pyarrow as pa
    import pyarrow.parquet as pq

    table = pa.table(
        {
            "id": pa.array([1], pa.int64()),
            "flag": ["x"],
            "name": [label],
            "price": pa.array([decimal.Decimal("1.50")], pa.decimal128(15, 2)),
            "ratio": pa.array([1.0], pa.float32()),
        }
    )
    pq.write_table(table, path)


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
                "information": f"Table: {name}\nType: EXTERNAL\nProvider: {self.platform.provider}\nLocation: {location}\n{self.platform.extra.get(name, '')}{SPARK_SCHEMA}",
            }
            for name, location in self.platform.tables.items()
        ]
        return {"status": "SUCCESS", "results": rows}

    def _run_spark_ddl(self, statement):
        self.platform.writes.append(statement)
        if statement.startswith("DROP"):
            del self.platform.tables[statement.split(".")[-1]]
        else:
            name, location = re.search(r"benchbox\.(\w+) .*?USING \w+ .*?LOCATION '([^']+)'", statement).groups()
            assert name not in self.platform.tables
            self.platform.tables[name] = location
            self.platform.extra.pop(name, None)


class Spark(Platform):
    provider = "parquet"

    def __init__(self, store, tmp_path):
        super().__init__(store, tmp_path)
        self.extra: dict[str, str] = {}
        self.adapter = _SparkAdapter(self)

    def files(self, version, tables=("orders",)):
        paths = super().files(version, tables)
        for table, [path] in paths.items():
            _write_parquet(path, f"{version} {table}")
        return paths

    def run(self, benchmark):
        source = Path(benchmark.tables["orders"][0]).parent
        self.adapter.stage_and_register_tables(
            benchmark, None, source, list(benchmark.tables), "parquet", "parquet", data_files=benchmark.tables
        )

    def move(self, table, location):
        self.tables[table] = location


class CsvSpark(Spark):
    provider = "csv"

    def files(self, version, tables=("orders",)):
        paths = {table: [self.tmp_path / version / f"{table}.csv"] for table in tables}
        for table, [path] in paths.items():
            path.parent.mkdir(exist_ok=True)
            path.write_text(f"1,x,{table},1.50,1.0\n", encoding="utf-8")
        return paths

    def run(self, benchmark):
        benchmark.csv_delimiter, benchmark.csv_has_header = ",", False
        source = Path(benchmark.tables["orders"][0]).parent
        self.adapter.stage_and_register_tables(
            benchmark, None, source, list(benchmark.tables), "csv", "csv", data_files=benchmark.tables
        )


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
        source = Path(next(iter(benchmark.tables.values()))[0]).parent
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


class CsvGlue(Glue):
    files = CsvSpark.files

    def run(self, benchmark):
        benchmark.csv_delimiter, benchmark.csv_has_header = ",", False
        client = SimpleNamespace(get_table=self.get_table, create_table=self.write_table, update_table=self.write_table)
        source = Path(benchmark.tables["orders"][0]).parent
        with patch.object(self.adapter, "_get_glue_client", return_value=client):
            self.adapter.stage_and_register_tables(
                benchmark, None, source, list(benchmark.tables), "csv", "csv", data_files=benchmark.tables
            )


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
    _unlist_table_marks(platform)


def _unlist_table_marks(platform: Platform) -> None:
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


def _corrupt_manifests(platform: Platform) -> None:
    _unlist_table_marks(platform)
    for key in _markers(platform.store):
        platform.store.objects[key] = b"{not json"


@pytest.mark.parametrize(
    "spoil",
    [_delete_manifests, _corrupt_manifests, _other_benchmark, _foreign, _unlist_table],
    ids=["no manifest", "unreadable manifest", "other benchmark", "foreign", "table not in the manifest"],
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
        self.table_options = ""
        self.column_order = list(range(len(COLUMNS)))
        self.views: set[str] = set()

    def execute(self, sql):
        text = " ".join(sql.split())
        self.rows = [(1,)]
        if "information_schema.tables" in text:
            self.rows = [(name, "BASE TABLE") for name in self.tables] + [(name, "VIEW") for name in self.views]
        elif "information_schema.columns" in text:
            self.rows = [
                (name, COLUMNS[index][0], self.column_types[index])
                for name in self.tables
                for index in self.column_order
            ]
        elif text.startswith("SHOW CREATE TABLE"):
            location = self.tables[text.split(".")[-1]]
            self.rows = [
                (
                    f"CREATE TABLE t (id bigint) WITH (external_location = '{location}', format = '{self.file_format}'{self.table_options})",
                )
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
        self.create(benchmark, SimpleNamespace(cursor=lambda: cursor))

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
            server_hostname="h",
            access_token="t",
            force_upload=False,
        )
        self.adapter._logger = MagicMock()
        self.rows: list[tuple] = []
        self.volume: dict[str, bytes] = {}
        self.created_volumes: list[str] = []
        self.views: set[str] = set()
        self.statements: list[str] = []
        self.described = list(zip([name for name, _ in COLUMNS], DESCRIBED_TYPES, strict=True))
        self.files_in_folder: list[tuple] = []
        self.detail_rows: list[tuple] = []

    def execute(self, sql):
        self.statements.append(sql)
        self.rows = [(1,)]
        if "information_schema.tables" in sql:
            self.rows = [(name, "EXTERNAL") for name in self.tables] + [(name, "VIEW") for name in self.views]
        elif sql.startswith("DESCRIBE"):
            location = self.tables[sql.split(".")[-1].lower()]
            self.rows = [
                *self.described,
                ("# Detailed Table Information", ""),
                ("Provider", "parquet"),
                ("Location", location),
                *self.detail_rows,
            ]
        elif "_metadata.file_path" in sql:
            self.rows = self.files_in_folder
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
            _write_parquet(path, f"{version} {table}")
            paths[table] = [path]
        return paths

    def run(self, benchmark):
        cursor = SimpleNamespace(
            execute=self.execute, fetchall=lambda: self.rows, fetchone=lambda: self.rows[0], close=lambda: None
        )
        files = {
            table: str(paths[0]) if len(paths) == 1 else [str(path) for path in paths]
            for table, paths in benchmark.tables.items()
        }
        workspace = SimpleNamespace(
            files=SimpleNamespace(upload=lambda path, content, overwrite: self.volume.__setitem__(path, content.read()))
        )
        with (
            patch.object(self.adapter, "_get_workspace_client", return_value=workspace),
            patch.object(self.adapter, "_delete_uc_manifest"),
            patch.object(self.adapter, "_resolve_databricks_data_files", return_value=files),
            patch.object(self.adapter, "_resolve_stage_root", return_value="dbfs:/Volumes/main/bench/data"),
            patch.object(self.adapter, "_try_reuse_uc_volume_data", return_value=None),
            patch.object(
                self.adapter, "_ensure_uc_volume_exists", side_effect=lambda *_: self.created_volumes.append("data")
            ),
        ):
            self.create(benchmark, SimpleNamespace(cursor=lambda: cursor))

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
    platform.views = {"ORDERS" if make is BigQuery else "orders"}

    _assert_refused(platform, TABLES, "existing view.*orders")


@pytest.mark.parametrize(
    ("parameters", "replaced"),
    [
        ({"benchbox_managed": "true"}, False),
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
        self.stored: dict[str, str] = {}
        self.sources: dict[str, object] | None = None
        self.views: set[str] = set()
        self.staged_names = [column for column, _ in COLUMNS]

    def execute(self, sql, *_args):
        text = " ".join(sql.split())
        self.statements.append(text)
        self.rows = [(1,)]
        external = [name for name in self.tables if name not in self.iceberg]
        if "benchbox_tuning_metadata" in text.lower():
            self.rows = []
        elif "information_schema.external_tables" in text:
            self.rows = [(name, self.comments[name]) for name in external]
        elif "is_iceberg = 'YES'" in text:
            self.rows = [(name, self.comments[name]) for name in self.iceberg]
        elif "information_schema.tables" in text:
            self.rows = [
                (name, "BASE TABLE", "YES", self.comments[name])
                if name in self.iceberg
                else (name, "EXTERNAL TABLE", "NO", None)
                for name in self.tables
            ] + [(name, "VIEW", "NO", None) for name in self.views]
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

            def fetchall(self):
                return platform.rows

            def fetchone(self):
                return platform.rows[0] if platform.rows else None

            def close(self):
                pass

        cursor = Cursor()
        tables = self.sources or benchmark.tables
        with patch.object(self.adapter, "_resolve_data_files", return_value=SimpleNamespace(tables=tables)):
            self.create(benchmark, SimpleNamespace(cursor=lambda: cursor))

    def files(self, version, tables=("orders",)):
        return {table: [f"s3://cloud/{table}.parquet"] for table in tables}

    def unmark(self) -> None:
        self.comments = dict.fromkeys(self.comments)


def _delta(folder: Path, columns) -> Path:
    import deltalake
    import pyarrow as pa

    deltalake.write_deltalake(str(folder), pa.table({name: ["x"] for name in columns}))
    return folder


def _iceberg(tmp_path: Path, source: str) -> Path:
    folder = tmp_path / "iceberg" / "orders"
    (folder / "metadata").mkdir(parents=True, exist_ok=True)
    (folder / "metadata" / "v1.metadata.json").write_text(json.dumps({"location": source}), encoding="utf-8")
    return folder


@pytest.mark.parametrize("stored", [str.lower, str.upper], ids=["identical", "reads another field"])
def test_snowflake_never_keeps_an_unmarked_table(tmp_path, stored) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    platform = Snowflake(ObjectStore(), tmp_path)
    local = tmp_path / "orders.parquet"
    platform.sources = {"orders": [local]}
    platform.staged_names = [stored(column) for column, _ in COLUMNS]
    pq.write_table(pa.table({name: ["x"] for name in platform.staged_names}), local)
    platform.load("first")
    platform.unmark()
    platform.staged_names = [column for column, _ in COLUMNS]
    pq.write_table(pa.table({name: ["x"] for name in platform.staged_names}), local)
    platform.statements.clear()

    with pytest.raises(RuntimeError, match="(?i)external table.*orders.*Drop them once"):
        platform.load("first")

    assert not [sql for sql in platform.statements if sql.split()[0] in ("CREATE", "DROP", "ALTER")]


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


@pytest.mark.parametrize("make", [Athena, Synapse], ids=["athena", "synapse"])
def test_a_run_without_its_source_files_asks_the_catalog_nothing(make, tmp_path) -> None:
    platform = make(ObjectStore(), tmp_path)
    queries: list[str] = []
    platform.execute = lambda sql, *_: queries.append(sql)
    paths = platform.files("first")
    paths["orders"][0].unlink()

    with pytest.raises(Exception, match="missing or empty"):
        platform.run(_benchmark(paths, 1.0))

    assert queries == []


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


@pytest.mark.parametrize(
    ("remark", "replaced"),
    [
        (lambda mark: mark, True),
        (lambda mark: mark.replace("benchmark=tpch", "benchmark=ssb"), False),
        (lambda mark: re.sub(r"definition=.*", "definition=v2:later-recipe", mark), True),
        (lambda mark: None, False),
    ],
    ids=["own mark", "marked for another benchmark", "later mark recipe", "unmarked"],
)
def test_snowflake_replaces_only_marked_tables_when_the_staging_root_changes(tmp_path, remark, replaced) -> None:
    platform = Snowflake(ObjectStore(), tmp_path)
    assert platform.load("first")
    assert re.fullmatch(
        r"BenchBox external table benchmark=tpch definition=[0-9a-f]{16}", str(platform.comments["ORDERS"])
    )
    platform.statements.clear()
    assert platform.load("first") == []
    assert "ALTER EXTERNAL TABLE ORDERS REFRESH" in platform.statements

    platform.comments["ORDERS"] = remark(platform.comments["ORDERS"])
    platform.adapter.staging_root = "s3://bucket/sf10"
    before = dict(platform.tables)
    with contextlib.nullcontext() if replaced else pytest.raises(RuntimeError, match="(?i)orders.*Drop them once"):
        platform.load("first", 10.0, TABLES)

    assert bool(platform.writes) is replaced
    assert (platform.tables != before) is replaced


def test_snowflake_refreshes_a_kept_delta_table(tmp_path) -> None:
    platform = Snowflake(ObjectStore(), tmp_path)
    platform.sources = {"orders": [_delta(tmp_path / "delta" / "orders", [column for column, _ in COLUMNS])]}
    platform.load("first")
    platform.statements.clear()

    assert platform.load("first") == []
    assert "ALTER EXTERNAL TABLE ORDERS REFRESH" in platform.statements


def test_snowflake_iceberg_is_replaced_when_the_same_metadata_file_is_rewritten(tmp_path) -> None:
    platform = Snowflake(ObjectStore(), tmp_path)
    source = "s3://bucket/sf1/bench/orders"
    platform.sources = {"orders": [_iceberg(tmp_path, source)]}
    platform.load("first")
    (platform.sources["orders"][0] / "metadata" / "v1.metadata.json").write_text(
        json.dumps({"location": source, "current-snapshot-id": 10}), encoding="utf-8"
    )

    [write] = platform.load("first")

    assert write.startswith("CREATE OR REPLACE ICEBERG TABLE ORDERS")


def test_snowflake_refuses_a_view_before_creating_anything(tmp_path) -> None:
    platform = Snowflake(ObjectStore(), tmp_path)
    platform.views = {"ORDERS"}

    _assert_refused(platform, TABLES, "existing view")


def test_databricks_refreshes_a_kept_table(tmp_path) -> None:
    platform = Databricks(ObjectStore(), tmp_path)
    platform.load("first")
    platform.statements.clear()

    assert platform.load("first") == []
    assert "REFRESH TABLE ORDERS" in platform.statements


CONSTRUCTOR_CONFIG = {
    "DatabricksAdapter": {
        "server_hostname": "h",
        "http_path": "/sql/1.0/warehouses/w",
        "access_token": "t",
        "staging_root": "dbfs:/Volumes/main/bench/data",
    },
    "SnowflakeAdapter": {"account": "a", "username": "u", "password": "p", "database": "BENCH"},
}


def _run_lifecycle(platform: Platform, marker: bool, benchmark: SimpleNamespace, connection: object) -> None:
    adapter = platform.adapter
    drop = MagicMock()
    if config := CONSTRUCTOR_CONFIG.get(type(adapter).__name__):
        for key, value in type(adapter)(**config).__dict__.items():
            adapter.__dict__.setdefault(key, value)
    adapter.__dict__.update(
        table_mode="external",
        dry_run=False,
        dry_run_mode=False,
        force_recreate=False,
        check_database_exists=lambda **_: True,
        check_server_database_exists=lambda **_: True,
        _create_direct_connection=lambda **_: connection,
        close_connection=lambda *_: None,
        _get_existing_tables=lambda *_: [
            *(name.lower() for name in platform.tables),
            *([DATABASE_MARKER] if marker else []),
        ],
        unlisted_objects_in_database=lambda *_: [],
        _validate_database_tunings=lambda **_: SimpleNamespace(is_valid=True, errors=[], warnings=[]),
        _check_pending_load=lambda: None,
        _guard_greybeam_database_write=lambda: None,
        drop_database=drop,
        reset_database_in_place=drop,
    )
    benchmark.output_dir = platform.tmp_path
    adapter.benchmark_instance = benchmark
    try:
        adapter.handle_existing_database()
        if adapter.database_was_reused:
            adapter._setup_reused_database_phases(benchmark, connection)
        else:
            adapter._setup_fresh_database_phases(benchmark, connection, None)
    finally:
        drop.assert_not_called()


LIFECYCLE_PLATFORMS: dict[str, Callable[..., Platform]] = {
    "athena": Athena,
    "synapse": Synapse,
    "bigquery": BigQuery,
    "clickhouse": ClickHouse,
    "databricks": Databricks,
    "snowflake": Snowflake,
}


@pytest.mark.parametrize("marker", [True, False], ids=["marked", "unmarked"])
@pytest.mark.parametrize("name", LIFECYCLE_PLATFORMS)
def test_an_external_run_keeps_matching_tables_and_refuses_a_foreign_one(name, marker, tmp_path) -> None:
    platform = LIFECYCLE_PLATFORMS[name](ObjectStore(), tmp_path)
    platform.create = partial(_run_lifecycle, platform, marker)
    assert platform.load("first", tables=TABLES)

    assert platform.load("first", tables=TABLES) == []

    if isinstance(platform, Snowflake):
        platform.unmark()
        platform.tables["ORDERS"] = f"@{FOREIGN}"
    else:
        _foreign(platform)
    before = _state(platform)

    with pytest.raises(REFUSED, match="(?i)orders"):
        platform.load("first", tables=TABLES)

    assert platform.writes == []
    assert _state(platform) == before


@pytest.mark.parametrize("name", LIFECYCLE_PLATFORMS)
def test_a_native_load_still_refuses_the_tables_an_external_run_left_unmarked(name, tmp_path) -> None:
    platform = LIFECYCLE_PLATFORMS[name](ObjectStore(), tmp_path)
    platform.create = partial(_run_lifecycle, platform, False)
    platform.load("first", tables=TABLES)
    platform.adapter.table_mode = "native"
    platform.create = lambda benchmark, connection: platform.adapter.load_data(benchmark, connection, tmp_path)
    before = _state(platform)

    with pytest.raises(REFUSED, match="(?i)no BenchBox marker"):
        platform.load("first", tables=TABLES)

    assert platform.writes == []
    assert _state(platform) == before


def test_bigquery_refuses_a_table_whose_second_source_is_not_a_benchbox_upload(tmp_path) -> None:
    platform = BigQuery(ObjectStore(), tmp_path)
    platform.load("first")
    platform.tables["ORDERS"] += "\ngs://zzz-finance/orders.parquet"

    _assert_refused(platform, ("orders",))


def test_spark_keeps_an_identical_table_reported_with_another_s3_scheme(tmp_path) -> None:
    platform = Spark(ObjectStore(), tmp_path)
    platform.load("first")
    platform.move("orders", platform.tables["orders"].replace("s3://", "s3a://"))

    assert platform.load("first") == []


def _athena_spark_lookup(tmp_path) -> None:
    from benchbox.platforms.aws.athena_spark_adapter import AthenaSparkAdapter

    adapter = object.__new__(AthenaSparkAdapter)
    client = MagicMock()
    client.get_calculation_execution.return_value = {"Result": {"StdOutS3Uri": "s3://results/out"}}
    s3 = MagicMock()
    s3.get_object.side_effect = RuntimeError("AccessDenied")
    with (
        patch.object(adapter, "_submit_calculation", return_value=("id", "COMPLETED"), create=True),
        patch.object(adapter, "_get_athena_client", return_value=client),
        patch.object(adapter, "_get_s3_client", return_value=s3),
    ):
        adapter._lookup_spark_tables(None, "benchbox", ["orders"])


def _quanton_lookup(tmp_path) -> None:
    from benchbox.platforms.onehouse.quanton_adapter import QuantonAdapter

    adapter = object.__new__(QuantonAdapter)
    client = MagicMock()
    client.get_job_results.side_effect = RuntimeError("results API unavailable")
    adapter.__dict__.update(
        _client=client,
        s3_staging_dir="s3://stage/bench",
        database="benchbox",
        _table_format_enum=None,
        _spark_config=None,
        timeout_minutes=1,
    )
    s3 = MagicMock()
    s3.list_objects_v2.return_value = {}
    with patch.object(adapter, "_get_s3_client", return_value=s3):
        adapter._lookup_spark_tables(None, "benchbox", ["orders"])


@pytest.mark.parametrize(
    ("lookup", "reason"),
    [(_athena_spark_lookup, "AccessDenied"), (_quanton_lookup, "no result file")],
    ids=["athena-spark", "quanton"],
)
def test_an_unreadable_lookup_result_stops_the_run(tmp_path, lookup, reason) -> None:
    with pytest.raises(ConfigurationError, match=f"no table was changed.*{reason}"):
        lookup(tmp_path)


USER_VIEWS = {
    "the user's own key": "SELECT * FROM s3('s3://data/orders.parquet', 'USERKEY', '[HIDDEN]', 'Parquet')",
    "a column list": "SELECT * FROM s3('s3://data/orders.parquet', 'Parquet', 'id Int64, name String')",
    "another format": "SELECT * FROM s3('s3://data/orders.parquet', 'USERKEY', '[HIDDEN]', 'CSV')",
    "NOSIGN": "SELECT * FROM s3('s3://data/orders.parquet', NOSIGN, 'Parquet')",
    "no credentials while the run has some": "SELECT * FROM s3('s3://data/orders.parquet', 'Parquet')",
}


@pytest.mark.parametrize("shape", USER_VIEWS)
def test_clickhouse_never_replaces_a_view_without_a_manifest(tmp_path, monkeypatch, shape) -> None:
    platform = ClickHouse(ObjectStore(), tmp_path)
    platform.tables["orders"] = USER_VIEWS[shape]
    if shape != "the user's own key":
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "NEWKEY")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "NEWSECRET")

    benchbox_shape = shape == "the user's own key"
    with contextlib.nullcontext() if benchbox_shape else pytest.raises(RuntimeError, match="will not replace.*orders"):
        platform.run(_supplied_file())

    assert platform.writes == []
    assert platform.tables == {"orders": USER_VIEWS[shape]}


def test_clickhouse_says_to_drop_a_kept_view_it_cannot_read_without_showing_keys(tmp_path, monkeypatch) -> None:
    platform = ClickHouse(ObjectStore(), tmp_path)
    platform.tables["orders"] = "SELECT * FROM s3('s3://data/orders.parquet', 'OLD', '[HIDDEN]', 'Parquet')"
    platform.count_error = RuntimeError("403 for NEWSECRET")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "NEWKEY")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "NEWSECRET")

    with pytest.raises(RuntimeError, match="out of date: drop the view") as refused:
        platform.run(_supplied_file())

    assert platform.writes == []
    assert "NEWSECRET" not in "".join(traceback.format_exception(refused.value))


def _clickhouse_loaded_with_old_keys(tmp_path, monkeypatch) -> ClickHouse:
    platform = ClickHouse(ObjectStore(), tmp_path)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "OLDKEY")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "OLDSECRET")
    platform.load("first")
    return platform


def test_clickhouse_reissues_its_own_view_when_credentials_change(tmp_path, monkeypatch) -> None:
    platform = _clickhouse_loaded_with_old_keys(tmp_path, monkeypatch)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "NEWKEY")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "NEWKEY")

    [write] = platform.load("first")

    assert write.startswith("CREATE OR REPLACE VIEW orders")
    assert "OLDKEY" not in platform.tables["orders"]


@pytest.mark.parametrize(
    "missing",
    [("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"), ("AWS_ACCESS_KEY_ID",), ("AWS_SECRET_ACCESS_KEY",)],
    ids=["neither", "no key", "no secret"],
)
def test_clickhouse_keeps_a_credentialed_view_without_a_full_credential_pair(tmp_path, monkeypatch, missing) -> None:
    platform = _clickhouse_loaded_with_old_keys(tmp_path, monkeypatch)
    view = platform.tables["orders"]
    for name in missing:
        monkeypatch.delenv(name)

    assert platform.load("first") == []
    assert platform.tables["orders"] == view


def test_clickhouse_refuses_a_real_table_with_a_requested_name(tmp_path) -> None:
    platform = ClickHouse(ObjectStore(), tmp_path)
    platform.real_tables.add("orders")

    with pytest.raises(RuntimeError, match="will not replace the existing table.*orders"):
        platform.run(_supplied_file())

    assert platform.writes == []


@pytest.mark.parametrize("make", [Synapse, BigQuery, Snowflake], ids=["synapse", "bigquery", "snowflake"])
@pytest.mark.parametrize("twin_first", [False, True], ids=["twin listed last", "twin listed first"])
def test_external_tables_whose_names_differ_only_by_case_are_refused(make, twin_first, tmp_path) -> None:
    platform = make(ObjectStore(), tmp_path)
    platform.load("first")
    name = next(name for name in platform.tables if name.lower() == "orders")
    twin = name.swapcase()
    ours, foreign = platform.tables[name], platform.tables[name].replace("datasets", "elsewhere")
    platform.tables.clear()
    platform.tables.update({twin: foreign, name: ours} if twin_first else {name: ours, twin: foreign})
    for extra in ("data_sources", "comments"):
        if name in (catalog := getattr(platform, extra, {})):
            catalog[twin] = catalog[name]
    before = dict(platform.tables)

    with pytest.raises(REFUSED) as refused:
        platform.load("second", 10.0)

    assert f"{name} (external table)" in str(refused.value)
    assert f"{twin} (external table)" in str(refused.value)
    assert platform.writes == []
    assert platform.tables == before


@pytest.mark.parametrize("make", [Synapse, BigQuery, Snowflake], ids=["synapse", "bigquery", "snowflake"])
@pytest.mark.parametrize("view_name", ["Orders", "oRDERS"])
def test_a_view_and_a_table_that_differ_only_by_case_both_count(make, view_name, tmp_path) -> None:
    platform = make(ObjectStore(), tmp_path)
    platform.load("first")
    platform.views.add(view_name)

    with pytest.raises(REFUSED, match=f"{view_name} \\(view\\)") as refused:
        platform.load("second", 10.0)

    assert "(external table)" in str(refused.value)
    assert platform.writes == []


@pytest.mark.parametrize("make", [Synapse, BigQuery, Snowflake], ids=["synapse", "bigquery", "snowflake"])
def test_a_case_only_pair_that_the_run_does_not_use_does_not_stop_it(make, tmp_path) -> None:
    platform = make(ObjectStore(), tmp_path)
    platform.load("first")
    platform.views.update({"Unrelated", "UNRELATED"})

    assert platform.load("first") is not None


def _native_clickhouse(catalog: list[tuple[str, str]], tuned: bool) -> tuple[object, MagicMock, list[str]]:
    from benchbox.platforms.clickhouse_cloud import ClickHouseCloudAdapter

    adapter = ClickHouseCloudAdapter(host="h", password="p")
    statements: list[str] = []
    rows = [(name, "View" if kind == "view" else "MergeTree") for name, kind in catalog]
    connection = SimpleNamespace(execute=lambda sql, *_: statements.append(sql) or rows)
    adapter.benchmark_instance = SimpleNamespace(
        name="tpch",
        scale_factor=1.0,
        get_schema=lambda: {table: {"columns": [{"name": "id", "type": "INTEGER"}]} for table in TABLES},
    )
    drop = MagicMock()
    adapter.__dict__.update(
        tuning_enabled=tuned,
        drop_database=drop,
        check_database_exists=lambda **_: True,
        check_server_database_exists=lambda **_: True,
        _create_direct_connection=lambda **_: connection,
        close_connection=lambda *_: None,
        _get_existing_tables=lambda *_: [DATABASE_MARKER, "orders"],
        unlisted_objects_in_database=lambda *_: [],
        _validate_database_tunings=lambda **_: SimpleNamespace(is_valid=True, errors=[], warnings=[]),
        _check_pending_load=lambda: None,
        _server_database_table_count=lambda *_, **__: 2,
        _finish_cloud_reset=lambda **_: None,
    )
    return adapter, drop, statements


@pytest.mark.parametrize("tuned", [True, False], ids=["tuned", "untuned"])
def test_a_native_clickhouse_run_refuses_a_view_whose_name_differs_by_case(tuned) -> None:
    adapter, drop, statements = _native_clickhouse([("Orders", "view")], tuned)

    with pytest.raises(RuntimeError, match=r"Not native tables: Orders \(view\)"):
        adapter.handle_existing_database()

    drop.assert_not_called()
    assert not [sql for sql in statements if "DROP" in sql.upper()]


def test_external_clickhouse_mode_ignores_a_real_table_whose_name_differs_by_case(tmp_path) -> None:
    platform = ClickHouse(ObjectStore(), tmp_path)
    platform.real_tables.add("Orders")
    connection = SimpleNamespace(execute=platform.execute)

    assert platform.adapter.relation_objects(connection, {"orders"}) == []
    platform.load("first")

    assert list(platform.tables) == ["orders"]


def _unreadable(*_args, **_kwargs):
    raise PermissionError("catalog access denied")


@pytest.mark.parametrize("platform", ["bigquery", "snowflake", "synapse", "clickhouse"])
def test_a_native_run_keeps_an_incomplete_database_whose_object_types_cannot_be_read(platform) -> None:
    if platform == "clickhouse":
        adapter, drop, statements = _native_clickhouse([], tuned=True)
        connection = SimpleNamespace(execute=_unreadable)
        adapter._create_direct_connection = lambda **_: connection
    else:
        adapter, drop, statements = _native_run(platform, [])
        connection = adapter._create_direct_connection()
        connection.list_tables.side_effect = _unreadable
        connection.cursor.return_value.execute.side_effect = _unreadable

    with pytest.raises(RuntimeError, match="catalog access denied.*will not drop a database it could not inspect"):
        adapter.handle_existing_database()

    drop.assert_not_called()
    assert not [sql for sql in statements if "DROP" in sql.upper()]


def _failing_query(platform: Platform, fragment: str, error: Exception) -> None:
    answer = platform.execute

    def execute(sql, *params):
        if fragment in " ".join(sql.split()):
            raise error
        return answer(sql, *params)

    platform.execute = partial(execute)


def _failing_glue_lookup(platform: Platform, error: Exception) -> None:
    platform.get_table = MagicMock(side_effect=error)


@pytest.mark.parametrize(
    ("make", "break_lookup"),
    [
        (Athena, lambda platform, error: _failing_query(platform, "information_schema.tables", error)),
        (Athena, lambda platform, error: _failing_query(platform, "SHOW CREATE TABLE", error)),
        (Synapse, lambda platform, error: _failing_query(platform, "FROM sys.views", error)),
        (Synapse, lambda platform, error: _failing_query(platform, "SELECT t.name, s.location", error)),
        (Glue, _failing_glue_lookup),
        (Hive, lambda platform, error: _failing_query(platform, "information_schema.tables", error)),
        (Hive, lambda platform, error: _failing_query(platform, "information_schema.columns", error)),
        (Databricks, lambda platform, error: _failing_query(platform, "DESCRIBE TABLE", error)),
        (ClickHouse, lambda platform, error: _failing_query(platform, "name, engine FROM system.tables", error)),
        (ClickHouse, lambda platform, error: _failing_query(platform, "as_select FROM system.tables", error)),
        (ClickHouse, lambda platform, error: _failing_query(platform, "system.columns", error)),
        (Snowflake, lambda platform, error: _failing_query(platform, "information_schema.tables", error)),
        (Snowflake, lambda platform, error: _failing_query(platform, "information_schema.external_tables", error)),
    ],
    ids=[
        "athena list",
        "athena definition",
        "synapse kinds",
        "synapse definitions",
        "glue",
        "trino list",
        "trino columns",
        "databricks definition",
        "clickhouse kinds",
        "clickhouse definitions",
        "clickhouse columns",
        "snowflake kinds",
        "snowflake definitions",
    ],
)
def test_a_failed_catalog_lookup_names_the_tables_and_changes_nothing(make, break_lookup, tmp_path) -> None:
    platform = make(ObjectStore(), tmp_path)
    platform.adapter.table_mode = "external"
    platform.load("first", tables=TABLES)
    if make is Snowflake:
        platform.unmark()
    error = RuntimeError("catalog unavailable")
    break_lookup(platform, error)
    platform.writes = []

    with pytest.raises(REFUSED, match="lineitem, orders.*no table was changed.*catalog unavailable") as refused:
        platform.load("second", 10.0, TABLES)

    assert refused.value.__cause__ is error
    assert platform.writes == []


@pytest.mark.parametrize("platform", ["athena", "synapse", "bigquery", "spark", "glue"], indirect=True)
def test_a_table_over_another_tables_folder_is_refused(platform) -> None:
    platform.load("first", tables=TABLES)
    other = platform.tables[_key(platform, "lineitem")]
    platform.tables[_key(platform, "orders")] = other
    if isinstance(platform, Glue):
        platform.definitions["orders"]["StorageDescriptor"]["Location"] = other
        _unlist_table_marks(platform)

    _assert_refused(platform, TABLES)


def _key(platform: Platform, table: str) -> str:
    return next(name for name in platform.tables if name.lower() == table)


def test_databricks_does_not_drop_a_kept_table_that_reads_an_unexpected_file(tmp_path) -> None:
    platform = Databricks(ObjectStore(), tmp_path)
    platform.load("first")
    before = dict(platform.tables)
    platform.files_in_folder = [("dbfs:/Volumes/main/bench/data/stray.parquet",)]

    with pytest.raises(ValueError, match="also reads"):
        platform.load("first")

    assert platform.writes == []
    assert platform.tables == before


@pytest.mark.parametrize(("column", "reported"), [("id", "int"), ("price", "decimal(10,2)"), ("ratio", "double")])
def test_databricks_refuses_a_table_with_another_column_type(column, reported, tmp_path) -> None:
    platform = Databricks(ObjectStore(), tmp_path)
    platform.load("first")
    platform.described = [(name, reported if name == column else kind) for name, kind in platform.described]
    before = _state(platform)
    platform.statements.clear()

    _assert_refused(platform, ("orders",))

    assert _state(platform) == before
    assert not [sql for sql in platform.statements if sql.startswith("REFRESH")]


def test_databricks_keeps_a_partitioned_table(tmp_path) -> None:
    platform = Databricks(ObjectStore(), tmp_path)
    path = tmp_path / "local" / "orders" / "region=eu" / "orders.parquet"
    path.parent.mkdir(parents=True)
    _write_parquet(path, "orders")
    platform.files = lambda *_: {"orders": [path]}
    platform.load("first")
    platform.described += [
        ("region", "string"),
        ("# Partition Information", ""),
        ("# col_name", "data_type"),
        ("region", "string"),
        ("", ""),
    ]

    assert platform.load("first") == []


SPARK_READS = [
    (pa.int8(), "tinyint"),
    (pa.int16(), "smallint"),
    (pa.int32(), "int"),
    (pa.int64(), "bigint"),
    (pa.uint8(), "smallint"),
    (pa.uint16(), "int"),
    (pa.uint32(), "bigint"),
    (pa.uint64(), "decimal(20,0)"),
    (pa.float32(), "float"),
    (pa.float64(), "double"),
    (pa.bool_(), "boolean"),
    (pa.string(), "string"),
    (pa.large_string(), "string"),
    (pa.dictionary(pa.int32(), pa.string()), "string"),
    (pa.binary(), "binary"),
    (pa.date32(), "date"),
    (pa.timestamp("us"), "timestamp_ntz"),
    (pa.timestamp("us", tz="UTC"), "timestamp"),
    (pa.list_(pa.float32()), "array<float>"),
    (pa.decimal128(38, 0), "decimal(38,0)"),
]
BENCHMARK_TYPES = [
    "BIGINT",
    "BOOLEAN",
    "CHAR(1)",
    "CHAR(100)",
    "DATE",
    "DECIMAL(5,2)",
    "DECIMAL(6,0)",
    "DECIMAL(6,5)",
    "DECIMAL(8,2)",
    "DECIMAL(10,2)",
    "DECIMAL(15,2)",
    "DECIMAL(15,5)",
    "DECIMAL(18,14)",
    "DOUBLE",
    "FLOAT_ARRAY",
    "INTEGER",
    "SMALLINT",
    "TEXT",
    "TIME",
    "TIMESTAMP",
    "VARCHAR",
    "VARCHAR(543)",
    "VARIANT",
]


def _spark_reads(arrow_type: pa.DataType) -> str:
    if pa.types.is_decimal(arrow_type):
        return f"decimal({arrow_type.precision},{arrow_type.scale})"
    return next(described for known, described in SPARK_READS if known == arrow_type)


def test_databricks_keeps_its_own_table_with_every_column_type_benchmarks_write(tmp_path) -> None:
    written = [(arrow_type, described) for arrow_type, described in SPARK_READS]
    for declared in BENCHMARK_TYPES:
        arrow_type = ArrowTypeMapper.map_sql_type_to_arrow(declared)
        written.append((arrow_type, _spark_reads(arrow_type)))
    names = [f"c{index}" for index in range(len(written))]
    source = tmp_path / "orders.parquet"
    pq.write_table(pa.table({name: pa.array([None], kind) for name, (kind, _) in zip(names, written)}), source)
    platform = Databricks(ObjectStore(), tmp_path)
    platform.described = [(name, described) for name, (_, described) in zip(names, written)]
    platform.tables["orders"] = "dbfs:/Volumes/main/bench/data/orders.parquet"
    existing = SimpleNamespace(
        execute=platform.execute, fetchall=lambda: platform.rows, fetchone=lambda: platform.rows[0], close=lambda: None
    )

    actions = platform.adapter._plan_external_locations(
        SimpleNamespace(cursor=lambda: existing),
        _benchmark({"orders": [source]}, 1.0),
        {"orders": platform.tables["orders"]},
        {"orders": [source]},
    )

    assert actions == {"orders": "keep"}
    unchecked = [name for name, (kind, _) in zip(names, written) if pa.types.is_list(kind)]
    platform.adapter.logger.warning.assert_called_once_with(
        f"Kept table orders without comparing the types of column(s): {', '.join(unchecked)}"
    )


@pytest.mark.parametrize("make", [BigQuery, Athena], ids=["bigquery", "athena"])
def test_a_failed_lookup_in_a_native_run_does_not_say_no_table_was_changed(make, tmp_path) -> None:
    adapter = make(ObjectStore(), tmp_path).adapter
    adapter.table_mode = "native"
    connection = MagicMock()
    connection.list_tables.side_effect = RuntimeError("catalog unavailable")
    connection.cursor.return_value.execute.side_effect = RuntimeError("catalog unavailable")

    with pytest.raises(RuntimeError) as refused:
        adapter.relation_objects(connection, {"orders"})

    assert str(refused.value) == "Cannot look up the existing table(s) orders: catalog unavailable"


def _native_run(platform: str, catalog: list[tuple[str, str]]) -> tuple[object, MagicMock, list[str]]:
    statements: list[str] = []
    connection = MagicMock()
    cursor = connection.cursor.return_value
    cursor.execute.side_effect = lambda sql, *_: statements.append(sql)
    connection.query.side_effect = lambda sql, *_, **__: statements.append(sql)
    if platform == "bigquery":
        from benchbox.platforms.bigquery import BigQueryAdapter

        adapter = BigQueryAdapter(project_id="p", dataset_id="d", storage_bucket="stage")
        types = {"view": "VIEW", "external table": "EXTERNAL", "table": "TABLE"}
        connection.list_tables.return_value = [
            SimpleNamespace(table_id=name, table_type=types[kind]) for name, kind in catalog
        ]
    elif platform == "snowflake":
        from benchbox.platforms.snowflake import SnowflakeAdapter

        adapter = SnowflakeAdapter(account="a", username="u", password="p", database="db")
        types = {"view": "VIEW", "external table": "EXTERNAL TABLE", "table": "BASE TABLE"}
        relations = [(name, types[kind], "NO", None) for name, kind in catalog]
        cursor.fetchall.side_effect = lambda: [] if "benchbox_tuning_metadata" in statements[-1].lower() else relations
    else:
        from benchbox.platforms.azure_synapse import AzureSynapseAdapter

        adapter = AzureSynapseAdapter(server="s", database="db", username="u", password="p")
        codes = {"external table": 0, "view": 1, "table": 2}
        cursor.fetchall.return_value = [(name, codes[kind]) for name, kind in catalog]
    adapter.benchmark_instance = SimpleNamespace(
        name="tpch",
        scale_factor=1.0,
        get_schema=lambda: {table: {"columns": [{"name": "id", "type": "INTEGER"}]} for table in TABLES},
    )
    drop = MagicMock()
    adapter.__dict__.update(
        drop_database=drop,
        reset_database_in_place=drop,
        check_database_exists=lambda **_: True,
        check_server_database_exists=lambda **_: True,
        _create_direct_connection=lambda **_: connection,
        close_connection=lambda *_: None,
        _get_existing_tables=lambda *_: [DATABASE_MARKER, "orders"],
        unlisted_objects_in_database=lambda *_: [],
        _validate_database_tunings=lambda **_: SimpleNamespace(is_valid=True, errors=[], warnings=[]),
        _check_pending_load=lambda: None,
        _guard_greybeam_database_write=lambda: None,
    )
    return adapter, drop, statements


NATIVE_PLATFORMS = ["bigquery", "snowflake", "synapse"]


@pytest.mark.parametrize("platform", NATIVE_PLATFORMS)
@pytest.mark.parametrize("reverse", [False, True], ids=["table first", "view first"])
def test_a_native_run_still_refuses_a_database_holding_case_only_twins(platform, reverse) -> None:
    catalog = [("ORDERS", "external table"), ("orders", "view")]
    adapter, drop, statements = _native_run(platform, catalog[::-1] if reverse else catalog)

    with pytest.raises(RuntimeError, match=r"Not native tables: ORDERS \(external table\), orders \(view\)") as refused:
        adapter.handle_existing_database()

    assert "External mode" not in str(refused.value)
    drop.assert_not_called()
    assert not [sql for sql in statements if "DROP" in sql.upper()]


@pytest.mark.parametrize("platform", NATIVE_PLATFORMS)
@pytest.mark.parametrize("reverse", [False, True], ids=["upper first", "lower first"])
def test_a_native_run_replaces_an_incomplete_database_of_real_case_only_twins(platform, reverse) -> None:
    catalog = [("ORDERS", "table"), ("orders", "table")]
    adapter, drop, _ = _native_run(platform, catalog[::-1] if reverse else catalog)

    adapter.handle_existing_database()

    drop.assert_called_once()


def test_snowflake_names_every_table_of_the_wrong_format_before_any_statement(tmp_path) -> None:
    platform = Snowflake(ObjectStore(), tmp_path)
    platform.adapter.requested_table_format = "parquet"
    columns = [column for column, _ in COLUMNS]
    files = platform.files("first", ("orders",))
    files |= {table: [_delta(tmp_path / "delta" / table, columns)] for table in ("lineitem", "part")}

    with pytest.raises(ValueError, match="source files are") as refused:
        platform.run(_benchmark(files, 1.0))

    assert platform.writes == []
    assert platform.statements == []
    assert "delta for table(s) lineitem, part" in str(refused.value)


def test_snowflake_checks_every_tables_staged_columns_before_creating_any(tmp_path) -> None:
    platform = Snowflake(ObjectStore(), tmp_path)
    columns = [column for column, _ in COLUMNS]
    execute = platform.execute

    def stage_lacking_a_lineitem_column(sql, *args):
        platform.staged_names = columns[:-1] if "/lineitem/" in sql else columns
        execute(sql, *args)

    platform.execute = Mock(side_effect=stage_lacking_a_lineitem_column)

    with pytest.raises(ValueError, match="table 'lineitem' do not all have its columns"):
        platform.run(_benchmark(platform.files("first", ("orders", "lineitem")), 1.0))

    assert platform.writes == []


BOTH = ("lineitem", "orders")


def _without_second_schema(platform: Platform) -> SimpleNamespace:
    benchmark = _benchmark(platform.files("first", BOTH), 1.0)
    benchmark.get_schema = lambda: _schema(["lineitem"])
    return benchmark


def _athena_without_a_statement(tmp_path, monkeypatch):
    platform = Athena(ObjectStore(), tmp_path)
    build = platform.adapter._build_external_table_statements

    def only_lineitem(benchmark, locations):
        return {table: sql for table, sql in build(benchmark, locations).items() if table != "orders"}

    monkeypatch.setattr(platform.adapter, "_build_external_table_statements", only_lineitem)
    return platform, _benchmark(platform.files("first", BOTH), 1.0), "No CREATE TABLE statement.*orders"


def _synapse_without_columns(tmp_path, monkeypatch):
    platform = Synapse(ObjectStore(), tmp_path)
    return platform, _without_second_schema(platform), "No schema definition.*orders"


def _trino_without_columns(tmp_path, monkeypatch):
    platform = Hive(ObjectStore(), tmp_path)
    return platform, _without_second_schema(platform), "No schema definition.*orders"


def _clickhouse_with_two_formats(tmp_path, monkeypatch):
    platform = ClickHouse(ObjectStore(), tmp_path)
    platform.adapter.requested_table_format = "parquet"
    benchmark = _supplied_file()
    benchmark.tables = {
        "lineitem": ["s3://data/lineitem.parquet"],
        "orders": ["s3://data/orders/metadata/v1.metadata.json"],
    }
    benchmark.get_schema = lambda: _schema(BOTH)
    return platform, benchmark, "source files are iceberg.*orders"


def _clickhouse_with_an_unreadable_kept_view(tmp_path, monkeypatch):
    platform = ClickHouse(ObjectStore(), tmp_path)
    platform.load("first", tables=BOTH)
    del platform.tables["lineitem"]
    execute = platform.execute

    def cannot_read_orders(sql):
        if sql == "SELECT COUNT(*) FROM orders":
            raise RuntimeError("403")
        return execute(sql)

    platform.execute = cannot_read_orders
    platform.writes = []
    return platform, _benchmark(platform.files("first", BOTH), 1.0), "cannot read the existing view orders"


def _snowflake_iceberg_without_a_volume(tmp_path, monkeypatch):
    platform = Snowflake(ObjectStore(), tmp_path)
    platform.adapter.iceberg_external_volume = None
    folder = _iceberg(tmp_path, "s3://bucket/sf1/bench/orders")
    platform.sources = {"lineitem": ["s3://cloud/lineitem.parquet"], "orders": [folder]}
    benchmark = _benchmark(platform.files("first", BOTH), 1.0)
    return platform, benchmark, "requires --platform-option iceberg_external_volume"


def _local_snowflake_files(platform: Snowflake, tmp_path: Path, extra: dict) -> dict:
    import pyarrow as pa
    import pyarrow.parquet as pq

    files = {}
    for table in BOTH:
        files[table] = [tmp_path / f"{table}.parquet"]
        pq.write_table(pa.table({name: [1] for name, _ in COLUMNS} | extra), files[table][0])
    return files


def _answer_for_orders(platform: Snowflake, query: str, rows: list[tuple]) -> None:
    execute = platform.execute

    def answer(sql, *args):
        execute(sql, *args)
        if query in sql and "/orders/" in sql:
            platform.rows = rows

    platform.execute = Mock(side_effect=answer)


def _snowflake_with_an_empty_stage(tmp_path, monkeypatch):
    platform = Snowflake(ObjectStore(), tmp_path)
    benchmark = _benchmark(_local_snowflake_files(platform, tmp_path, {}), 1.0)
    _answer_for_orders(platform, "SELECT 1 FROM", [])
    return platform, benchmark, "ORDERS has no rows"


def _snowflake_with_numeric_dates(tmp_path, monkeypatch):
    platform = Snowflake(ObjectStore(), tmp_path)
    benchmark = _benchmark(_local_snowflake_files(platform, tmp_path, {"day": [20240101]}), 1.0)
    schema = _schema(BOTH)
    for table in schema.values():
        table["columns"].append({"name": "day", "type": "DATE"})
    benchmark.get_schema = lambda: schema
    platform.staged_names = [*platform.staged_names, "day"]
    _answer_for_orders(platform, "TYPEOF", [("INTEGER",)])
    return platform, benchmark, "day .*ORDERS as numbers"


@pytest.mark.parametrize(
    "case",
    [
        _athena_without_a_statement,
        _synapse_without_columns,
        _trino_without_columns,
        _clickhouse_with_two_formats,
        _clickhouse_with_an_unreadable_kept_view,
        _snowflake_iceberg_without_a_volume,
        _snowflake_with_an_empty_stage,
        _snowflake_with_numeric_dates,
    ],
    ids=lambda case: case.__name__.lstrip("_"),
)
def test_a_problem_with_the_second_table_changes_nothing(tmp_path, monkeypatch, case) -> None:
    platform, benchmark, message = case(tmp_path, monkeypatch)
    before = dict(platform.tables)

    with pytest.raises(REFUSED) as refused:
        platform.run(benchmark)

    assert platform.writes == []
    assert platform.tables == before
    assert re.search(message, str(refused.value))


def _hide_orders_details(platform: Platform, query: str) -> None:
    execute = platform.execute

    def hidden(sql, *args):
        execute(sql, *args)
        if query in " ".join(sql.split()):
            platform.rows = [row for row in platform.rows if row[0].lower() != "orders"]

    platform.execute = Mock(side_effect=hidden)


@pytest.mark.parametrize(
    ("make", "query"),
    [(Synapse, "SELECT t.name, s.location"), (Snowflake, "information_schema.external_tables")],
    ids=["synapse", "snowflake"],
)
def test_an_existing_table_without_readable_details_is_refused_by_name(make, query, tmp_path) -> None:
    platform = make(ObjectStore(), tmp_path)
    platform.load("first", tables=BOTH)
    _hide_orders_details(platform, query)

    with pytest.raises(RuntimeError, match=r"cannot read the details of the existing external table\(s\) orders,"):
        platform.load("second", 10.0, BOTH)

    assert platform.writes == []


@pytest.mark.parametrize("rows", [None, [{"output": "+---+"}]], ids=["no result", "no table entry"])
def test_spark_stops_when_the_lookup_cannot_be_read(tmp_path, rows) -> None:
    platform = Spark(ObjectStore(), tmp_path)
    platform.adapter.execute_query = lambda *_, **__: {"status": "SUCCESS", "results": rows}

    with pytest.raises(ConfigurationError, match="no table was changed"):
        platform.load("first")

    assert platform.writes == []
    assert platform.store.uploads == []


def test_livy_stops_when_the_lookup_reply_has_no_data() -> None:
    from benchbox.platforms.azure.fabric_spark_adapter import FabricSparkAdapter

    adapter = object.__new__(FabricSparkAdapter)
    adapter._execute_statement = lambda *_, **__: {"status": "ok"}

    with pytest.raises(ConfigurationError, match="no table was changed"):
        adapter._lookup_spark_tables(None, "", ["orders"])


SPARK_REPLY_HEADER = (
    "Catalog: spark_catalog\nDatabase: default\nTable: orders\nCreated Time: Tue Dec 29 09:52:41 EST 2026\n"
    "Last Access: UNKNOWN\nCreated By: Spark 4.2.0\nType: EXTERNAL\n"
)
SPARK_REPLIES = {
    "parquet": "Provider: PARQUET\nLocation: {location}\nSchema: root\n |-- id: long (nullable = true)\n"
    " |-- name: string (nullable = true)\n |-- price: decimal(15,2) (nullable = true)\n"
    " |-- day: date (nullable = true)\n\n",
    "csv": "Provider: CSV\nLocation: {location}\nSchema: root\n |-- _c0: string (nullable = true)\n\n",
    "csv with options": "Provider: CSV\nLocation: {location}\nStorage Properties: [sep=|, header=true]\n"
    "Schema: root\n |-- id: string (nullable = true)\n |-- name: string (nullable = true)\n\n",
    "csv with columns": "Provider: CSV\nLocation: {location}\nStorage Properties: [delimiter=|]\n"
    "Schema: root\n |-- id: integer (nullable = true)\n |-- name: string (nullable = true)\n"
    " |-- tag: string (nullable = true)\n\n",
    "other separator": "Provider: CSV\nLocation: {location}\nStorage Properties: [sep=;]\n"
    "Schema: root\n |-- _c0: string (nullable = true)\n\n",
    "other column type": "Provider: PARQUET\nLocation: {location}\nSchema: root\n |-- id: string (nullable = true)\n"
    " |-- name: string (nullable = true)\n |-- price: decimal(15,2) (nullable = true)\n"
    " |-- day: date (nullable = true)\n\n",
    "added by the service": "Provider: PARQUET\nLocation: {location}\n"
    "Storage Properties: [serialization.format=1]\nSchema: root\n |-- id: long (nullable = true)\n"
    " |-- name: string (nullable = true)\n |-- price: decimal(15,2) (nullable = true)\n"
    " |-- day: date (nullable = true)\n\n",
}


@pytest.mark.parametrize(
    ("reply", "file_format", "kept"),
    [
        ("parquet", "parquet", True),
        ("added by the service", "parquet", True),
        ("other column type", "parquet", False),
        ("csv", "csv", False),
        ("csv with options", "csv", False),
        ("csv with columns", "csv", False),
        ("other separator", "csv", False),
    ],
)
def test_spark_compares_columns_and_read_options(tmp_path, reply, file_format, kept) -> None:
    import datetime
    import decimal

    import pyarrow as pa
    import pyarrow.parquet as pq

    source = tmp_path / "orders.parquet"
    pq.write_table(
        pa.table(
            {
                "id": pa.array([1], pa.int64()),
                "name": ["a"],
                "price": pa.array([decimal.Decimal("1.50")], pa.decimal128(15, 2)),
                "day": [datetime.date(2020, 1, 1)],
            }
        ),
        source,
    )
    platform = Spark(ObjectStore(), tmp_path)
    location = "s3://elsewhere/orders/"
    information = SPARK_REPLY_HEADER + SPARK_REPLIES[reply].format(location=location)
    adapter = platform.adapter
    adapter.execute_query = lambda *_, **__: {"status": "SUCCESS", "results": [{"information": information}]}
    adapter._source_paths = lambda table: [source]

    with contextlib.nullcontext() if kept else pytest.raises(ConfigurationError, match="orders"):
        adapter.register_spark_tables(None, {"orders": location}, file_format)

    assert platform.writes == []


@pytest.mark.parametrize("own_view_too", [False, True], ids=["lone other case", "beside a user view"])
def test_clickhouse_reads_only_the_view_with_the_exact_name(tmp_path, own_view_too) -> None:
    platform = ClickHouse(ObjectStore(), tmp_path)
    other = "SELECT id FROM finance.other"
    platform.tables["ORDERS"] = other
    if own_view_too:
        platform.tables["orders"] = "SELECT id FROM finance.orders"
    before = dict(platform.tables)

    with pytest.raises(RuntimeError, match="will not replace.*orders") if own_view_too else contextlib.nullcontext():
        platform.load("first")

    assert platform.tables["ORDERS"] == other
    if own_view_too:
        assert platform.writes == []
        assert platform.tables == before
    else:
        [write] = platform.writes
        assert write.startswith("CREATE VIEW orders ")


@pytest.mark.parametrize("make", [CsvSpark, CsvGlue], ids=["spark", "glue"])
@pytest.mark.parametrize("spoil", [_foreign, _delete_manifests], ids=["foreign folder", "no manifest"])
def test_a_csv_table_is_recreated_only_when_benchbox_can_show_it_made_it(make, spoil, tmp_path) -> None:
    platform = make(ObjectStore(), tmp_path)
    platform.load("first")

    assert platform.load("first")

    spoil(platform)
    before = _state(platform)

    with pytest.raises(REFUSED, match="(?i)will not replace the .*orders.*cannot compare") as refused:
        platform.load("first")

    assert "confirmed to match" not in str(refused.value)
    assert "drop them yourself" in str(refused.value)
    assert platform.writes == []
    assert _state(platform) == before


@pytest.mark.parametrize("requested", ["DOUBLE", "double", "DOUBLE PRECISION"], ids=["athena", "glue", "redshift"])
def test_a_hive_32_bit_float_column_does_not_match_a_double(requested) -> None:
    existing = ExternalDefinition("s3://stage/orders", "parquet", (("ratio", "float"),))

    assert not existing.matches(ExternalDefinition("s3://stage/orders", "parquet", (("ratio", requested),)))


def test_glue_does_not_keep_a_32_bit_float_column_for_64_bit_data(tmp_path, monkeypatch) -> None:
    platform = Glue(ObjectStore(), tmp_path)
    platform.load("first")
    _delete_manifests(platform)
    monkeypatch.setattr(sys.modules[__name__], "HIVE_TYPES", [*HIVE_TYPES[:-1], "double"])
    before = _state(platform)

    with pytest.raises(REFUSED, match="(?i)will not replace the .*orders"):
        platform.load("first")

    assert platform.writes == []
    assert _state(platform) == before


@pytest.mark.parametrize(
    ("reported", "source", "kept"),
    [
        ("float", "DOUBLE", True),
        ("float(53)", "DOUBLE", True),
        ("real", "REAL", True),
        ("real", "DOUBLE", False),
        ("float", "REAL", False),
    ],
)
def test_synapse_keeps_a_float_column_only_at_the_requested_width(reported, source, kept) -> None:
    from benchbox.platforms.azure_synapse import AzureSynapseAdapter

    requested = AzureSynapseAdapter._map_external_column_type(source)
    existing = ExternalDefinition("abfss://box/orders", "parquet", (("ratio", reported),))

    assert existing.matches(ExternalDefinition("abfss://box/orders", "parquet", (("ratio", requested),))) is kept


@pytest.mark.parametrize("manifest", [True, False], ids=["manifest", "no manifest"])
@pytest.mark.parametrize("change", [[], ["renamed"]], ids=["missing column", "renamed column"])
def test_clickhouse_does_not_keep_a_view_without_the_benchmark_columns(change, manifest, tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    platform = ClickHouse(ObjectStore(), tmp_path)
    platform.load("first")
    assert platform.load("first") == []
    platform.columns["orders"] = [*[name for name, _ in COLUMNS][:-1], *change]

    if manifest:
        [write] = platform.load("first")
        assert write.startswith("CREATE OR REPLACE VIEW orders ")
    else:
        _delete_manifests(platform)
        before = _state(platform)
        with pytest.raises(REFUSED, match="(?i)will not replace the .*orders"):
            platform.load("first")
        assert platform.writes == []
        assert _state(platform) == before


def _athena_ddl(old: str, new: str) -> Callable[[Platform], None]:
    return lambda platform: platform.tables.update(orders=platform.tables["orders"].replace(old, new))


def _glue_storage(**values) -> Callable[[Platform], None]:
    return lambda platform: platform.definitions["orders"]["StorageDescriptor"].update(values)


READ_SETTINGS = {
    "athena text format": (Athena, _athena_ddl("STORED AS PARQUET", "COMMENT 'not parquet' STORED AS TEXTFILE")),
    "athena by position": (
        Athena,
        _athena_ddl("STORED AS PARQUET", "STORED AS PARQUET TBLPROPERTIES ('parquet.column.index.access'='true')"),
    ),
    "athena partitioned": (Athena, _athena_ddl("STORED AS", "PARTITIONED BY (`day` string) STORED AS")),
    "synapse reject limit": (Synapse, lambda platform: setattr(platform, "reject_value", 5.0)),
    "synapse collation": (Synapse, lambda platform: setattr(platform, "collation", "Latin1_General_BIN2")),
    "bigquery connection": (
        BigQuery,
        lambda platform: platform.configuration.update(connection_id="projects/p/locations/us/connections/other"),
    ),
    "bigquery decimals as text": (
        BigQuery,
        lambda platform: platform.configuration.update(decimal_target_types=frozenset({"STRING"})),
    ),
    "spark modified before": (
        Spark,
        lambda platform: platform.extra.update(orders="Storage Properties: [modifiedBefore=2020-01-01]\n"),
    ),
    "spark partitioned": (Spark, lambda platform: platform.extra.update(orders="Partition Columns: [`day`]\n")),
    "glue text format": (Glue, _glue_storage(InputFormat="org.apache.hadoop.mapred.TextInputFormat")),
    "glue by position": (
        Glue,
        _glue_storage(
            SerdeInfo={
                "SerializationLibrary": "org.apache.hadoop.hive.ql.io.parquet.serde.ParquetHiveSerDe",
                "Parameters": {"parquet.column.index.access": "true"},
            }
        ),
    ),
    "glue partitioned": (
        Glue,
        lambda platform: platform.definitions["orders"].update(PartitionKeys=[{"Name": "day", "Type": "string"}]),
    ),
}


def _assert_refused_unchanged(platform: Platform) -> None:
    before = _state(platform)

    with pytest.raises(REFUSED, match="(?i)will not replace the .*orders"):
        platform.load("first")

    assert platform.writes == []
    assert _state(platform) == before


@pytest.mark.parametrize("setting", READ_SETTINGS)
def test_a_table_that_differs_only_in_a_read_setting_is_replaced_only_with_proof(setting, tmp_path) -> None:
    make, change = READ_SETTINGS[setting]
    platform = make(ObjectStore(), tmp_path)
    platform.load("first")
    assert platform.load("first") == []

    change(platform)
    assert platform.load("first")

    change(platform)
    _delete_manifests(platform)
    _assert_refused_unchanged(platform)


def test_athena_keeps_its_table_as_athena_prints_it(tmp_path) -> None:
    platform = Athena(ObjectStore(), tmp_path)
    platform.load("first")
    serde = "org.apache.hadoop.hive.ql.io.parquet"
    _athena_ddl(
        "STORED AS PARQUET",
        f"\nROW FORMAT SERDE \n  '{serde}.serde.ParquetHiveSerDe' \nSTORED AS INPUTFORMAT \n"
        f"  '{serde}.MapredParquetInputFormat' \nOUTPUTFORMAT \n  '{serde}.MapredParquetOutputFormat'\n",
    )(platform)
    platform.tables["orders"] += "\nTBLPROPERTIES (\n  'transient_lastDdlTime'='1700000000')"

    assert platform.load("first") == []


@pytest.mark.parametrize("connection", ["p.US.lake", "us.lake", "projects/p/locations/us/connections/lake"])
def test_bigquery_compares_the_connection_of_a_delta_table(connection, tmp_path) -> None:
    folder = _delta(tmp_path / "delta" / "orders", [column for column, _ in COLUMNS])
    platform = BigQuery(ObjectStore(), tmp_path)
    platform.files = lambda *_: {"orders": [folder]}
    platform.adapter.biglake_connection = connection
    platform.configuration.update(source_format="DELTA_LAKE", connection_id="projects/p/locations/us/connections/lake")
    platform.load("first")

    assert platform.load("first") == []

    platform.adapter.biglake_connection = "p.US.Lake"
    assert platform.load("first")

    platform.adapter.biglake_connection = "p.US.other"
    _delete_manifests(platform)
    _assert_refused_unchanged(platform)


@pytest.mark.parametrize(
    ("file_format", "options"),
    [
        ("ORC", ", \"format = 'PARQUET'\" = 1"),
        ("PARQUET", ", partitioned_by = ARRAY['day']"),
    ],
    ids=["quoted parquet", "partitioned"],
)
def test_trino_does_not_keep_a_table_read_another_way(file_format, options, tmp_path) -> None:
    platform = Hive(ObjectStore(), tmp_path)
    platform.load("first")
    assert platform.load("first") == []

    platform.file_format, platform.table_options = file_format, options

    _assert_refused_unchanged(platform)


@pytest.mark.parametrize(
    "rows",
    [
        [("Storage Properties", "[pathGlobFilter=a*]")],
        [("# Partition Information", ""), ("# col_name", "data_type"), ("day", "string"), ("", "")],
    ],
    ids=["path filter", "undeclared partition"],
)
def test_databricks_does_not_keep_a_table_read_another_way(rows, tmp_path) -> None:
    platform = Databricks(ObjectStore(), tmp_path)
    platform.load("first")
    assert platform.load("first") == []
    if rows[0][0].startswith("#"):
        platform.described += [("day", "string"), *rows]
    else:
        platform.detail_rows = rows

    _assert_refused_unchanged(platform)


def test_clickhouse_does_not_keep_a_view_whose_keys_it_cannot_compare(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "KEY")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "SECRET")
    platform = ClickHouse(ObjectStore(), tmp_path)
    platform.load("first")
    assert platform.load("first")

    _delete_manifests(platform)

    _assert_refused_unchanged(platform)


def _shards(folder: Path, *names: str, without: tuple[str, ...] = ()) -> list[Path]:
    paths = [folder / name for name in names]
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_parquet(path, path.name)
        if without:
            pq.write_table(pq.ParquetFile(path).read().drop_columns(list(without)), path)
    return paths


def _local_folder(root: Path) -> list[Path]:
    _shards(root / "orders", "orders_1.parquet", "orders_2.parquet")
    return [root / "orders"]


def _hive_files(root: Path) -> list[Path]:
    return _shards(root / "orders", "flag=a/orders.parquet", "flag=b/orders.parquet", without=("flag",))


def _iceberg_folder(root: Path) -> list[Path]:
    folder = root / "iceberg_source" / "orders"
    folder.parent.mkdir(parents=True)
    _make_real_iceberg_table(folder)
    return [folder]


PARTITION_ROWS = [("# Partition Information", ""), ("# col_name", "data_type"), ("flag", "string"), ("", "")]
SOURCE_FORMS: dict[str, Callable[[Path], list]] = {
    "one file": lambda root: _shards(root / "orders", "orders.parquet"),
    "shards": lambda root: _shards(root / "orders", "orders_1.parquet", "orders_2.parquet"),
    "local folder": _local_folder,
    "hive folders": _hive_files,
    "cloud file": lambda root: ["s3://data/orders/orders.parquet"],
    "cloud shards": lambda root: ["s3://data/orders/orders_1.parquet", "s3://data/orders/orders_2.parquet"],
    "cloud folder": lambda root: ["s3://data/orders/"],
    "cloud hive files": lambda root: [
        "s3://data/orders/flag=a/orders.parquet",
        "s3://data/orders/flag=b/orders.parquet",
    ],
    "cloud hive folder": lambda root: ["s3://data/hive/orders/"],
    "delta folder": lambda root: [_delta(root / "delta" / "orders", [column for column, _ in COLUMNS])],
    "iceberg folder": _iceberg_folder,
}
PARTITIONED_FORMS = {"hive folders", "cloud hive files", "cloud hive folder"}
EVERY_LOCAL_FORM = ("one file", "shards")
ACCEPTED_FORMS: dict[str, tuple[str, ...]] = {
    "athena": EVERY_LOCAL_FORM,
    "synapse": EVERY_LOCAL_FORM,
    "bigquery": (*EVERY_LOCAL_FORM, "cloud file", "cloud shards", "delta folder", "iceberg folder"),
    "clickhouse": (*EVERY_LOCAL_FORM, "cloud file", "cloud shards", "iceberg folder"),
    "spark": (*EVERY_LOCAL_FORM, "local folder"),
    "glue": (*EVERY_LOCAL_FORM, "local folder"),
    "trino": tuple(SOURCE_FORMS),
    "databricks": (
        *EVERY_LOCAL_FORM,
        "hive folders",
        "cloud file",
        "cloud shards",
        "cloud folder",
        "cloud hive files",
        "cloud hive folder",
    ),
    "snowflake": tuple(form for form in SOURCE_FORMS if form != "hive folders"),
}
REPEATED_PLATFORMS = {**MANIFEST_PLATFORMS, "trino": Hive, "databricks": Databricks, "snowflake": Snowflake}


@pytest.mark.parametrize(("name", "form"), [(name, form) for name, forms in ACCEPTED_FORMS.items() for form in forms])
def test_an_unchanged_rerun_keeps_the_table_for_every_source_form(name, form, tmp_path) -> None:
    platform = REPEATED_PLATFORMS[name](ObjectStore(), tmp_path)
    files = SOURCE_FORMS[form](tmp_path)
    if isinstance(platform, Snowflake) and form == "iceberg folder":
        files = [_iceberg(tmp_path, "s3://bucket/sf1/bench/orders")]
    platform.files = lambda *_: {"orders": files}
    if isinstance(platform, Databricks) and form in PARTITIONED_FORMS:
        platform.described += PARTITION_ROWS
    if isinstance(platform, BigQuery) and form in ("delta folder", "iceberg folder"):
        platform.adapter.biglake_connection = "p.US.lake"
        platform.configuration.update(
            source_format="DELTA_LAKE" if form == "delta folder" else "ICEBERG",
            connection_id="projects/p/locations/us/connections/lake",
        )
    assert platform.load("first")

    assert platform.load("first") == []


def _rename(platform: Platform, old: str, new: str) -> None:
    platform.tables[new] = platform.tables.pop(old)
    if isinstance(platform, Snowflake):
        platform.comments[new] = platform.comments.pop(old)
    if isinstance(platform, Synapse):
        platform.data_sources[new] = platform.data_sources.pop(old)


@pytest.mark.parametrize("make", [BigQuery, Snowflake], ids=["bigquery", "snowflake"])
def test_an_object_whose_name_differs_only_by_case_is_refused_by_name(make, tmp_path) -> None:
    platform = make(ObjectStore(), tmp_path)
    platform.load("first")
    _rename(platform, "ORDERS", "orders")
    before = _state(platform)

    with pytest.raises(REFUSED, match=r"orders \(external table\).*differ only by case"):
        platform.load("first")

    assert platform.writes == []
    assert _state(platform) == before


@pytest.mark.parametrize(
    ("collation", "kept"),
    [("SQL_Latin1_General_CP1_CI_AS", True), ("Latin1_General_100_CS_AS", False), ("Latin1_General_BIN2", False)],
    ids=["ignores case", "case-sensitive", "binary"],
)
def test_synapse_follows_the_database_collation_for_a_name_in_another_case(collation, kept, tmp_path) -> None:
    platform = Synapse(ObjectStore(), tmp_path)
    platform.load("first")
    _rename(platform, "orders", "Orders")
    platform.database_collation = platform.collation = collation
    before = _state(platform)
    refusal = pytest.raises(REFUSED, match=r"Orders \(external table\).*differ only by case")

    with contextlib.nullcontext() if kept else refusal:
        platform.load("first")

    assert platform.writes == []
    assert _state(platform) == before


class DeltaSpark(Spark):
    provider = "delta"

    def run(self, benchmark):
        source = Path(benchmark.tables["orders"][0]).parent
        self.adapter.stage_and_register_tables(
            benchmark, None, source, list(benchmark.tables), "delta", "delta", data_files=benchmark.tables
        )


@pytest.mark.parametrize("partitions", ["", "Partition Columns: [`flag`]\n"], ids=["flat", "partitioned"])
def test_an_unchanged_rerun_keeps_a_delta_table_on_managed_spark(partitions, tmp_path) -> None:
    platform = DeltaSpark(ObjectStore(), tmp_path)
    folder = _delta(tmp_path / "delta" / "orders", [column for column, _ in COLUMNS])
    platform.files = lambda *_: {"orders": [folder]}
    assert platform.load("first")
    platform.extra["orders"] = partitions

    assert platform.load("first") == []


def _glue_with_unnamed_mark(tmp_path) -> Glue:
    platform = Glue(ObjectStore(), tmp_path)
    platform.load("first", tables=("customer",))
    del platform.definitions["customer"]["Parameters"]["benchbox_benchmark"]
    return platform


@pytest.mark.parametrize(
    ("manifest", "cause"),
    [(True, "its manifest names benchmark tpch"), (False, "there is no _benchbox.json manifest")],
    ids=["manifest names tpch", "no manifest"],
)
def test_glue_refuses_an_unnamed_mark_table_another_benchmark_may_own(tmp_path, manifest, cause) -> None:
    platform = _glue_with_unnamed_mark(tmp_path)
    if not manifest:
        for key in _markers(platform.store):
            del platform.store.objects[key]
    definition = json.dumps(platform.definitions["customer"])
    platform.writes = []

    with pytest.raises(ConfigurationError, match=f"will not replace the .*customer.*{cause}"):
        platform.run(_benchmark(platform.files("second", ("customer",)), 10.0, "tpcds"))

    assert platform.writes == []
    assert json.dumps(platform.definitions["customer"]) == definition


def test_glue_replaces_an_unnamed_mark_table_whose_manifest_names_this_benchmark(tmp_path) -> None:
    platform = _glue_with_unnamed_mark(tmp_path)

    assert platform.load("second", 10.0, ("customer",)) == ["customer"]


def _reordered_hive(tmp_path, adapter: type) -> Hive:
    platform = Hive(ObjectStore(), tmp_path)
    platform.adapter.external_name_mapped_formats = adapter.external_name_mapped_formats
    platform.load("first")
    platform.column_order = [0, 2, 1, 3, 4]
    return platform


def test_presto_does_not_keep_a_parquet_table_with_swapped_columns(tmp_path) -> None:
    from benchbox.platforms.presto import PrestoAdapter

    platform = _reordered_hive(tmp_path, PrestoAdapter)
    platform.writes = []

    with pytest.raises(REFUSED, match="(?i)will not replace the .*orders"):
        platform.load("first")

    assert platform.writes == []


def test_trino_keeps_a_parquet_table_with_reordered_columns(tmp_path) -> None:
    from benchbox.platforms.trino import TrinoAdapter

    platform = _reordered_hive(tmp_path, TrinoAdapter)

    assert platform.load("first") == []


def test_glue_keeps_a_parquet_table_with_reordered_columns(tmp_path) -> None:
    platform = Glue(ObjectStore(), tmp_path)
    platform.load("first")
    columns = platform.definitions["orders"]["StorageDescriptor"]["Columns"]
    columns[1], columns[2] = columns[2], columns[1]

    assert platform.load("first") == []


@pytest.mark.parametrize("make", [BigQuery, Athena], ids=["bigquery", "athena"])
def test_a_failed_lookup_reports_its_cause_without_secrets(make, tmp_path) -> None:
    adapter = make(ObjectStore(), tmp_path).adapter
    failure = RuntimeError("login expired: password=hunter2 at https://box.example/c?sv=1&sig=c2VjcmV0")
    connection = MagicMock()
    connection.list_tables.side_effect = failure
    connection.cursor.return_value.execute.side_effect = failure

    with pytest.raises(RuntimeError) as refused:
        adapter.relation_objects(connection, {"orders"})

    assert "login expired" in str(refused.value)
    assert "hunter2" not in str(refused.value)
    assert "c2VjcmV0" not in str(refused.value)


def test_a_refusal_says_why_the_manifest_cannot_be_read(tmp_path) -> None:
    platform = Glue(ObjectStore(), tmp_path)
    platform.load("first")
    platform.definitions["orders"]["Parameters"] = {"classification": "parquet"}
    old_folder = platform.tables["orders"].removeprefix("s3://stage/").rsplit("/", 2)[0]
    listing = platform.store._listing

    def expired(bucket, prefix):
        if prefix.startswith(old_folder):
            raise RuntimeError("ExpiredToken: password=hunter2 rejected")
        return listing(bucket, prefix)

    platform.store._listing = expired

    with pytest.raises(ConfigurationError) as refused:
        platform.load("second", 10.0)

    assert "cannot read the manifest" in str(refused.value)
    assert "ExpiredToken" in str(refused.value)
    assert "hunter2" not in str(refused.value)


def test_databricks_keeps_a_parquet_table_with_reordered_columns(tmp_path) -> None:
    platform = Databricks(ObjectStore(), tmp_path)
    platform.load("first")
    platform.described[1], platform.described[2] = platform.described[2], platform.described[1]

    assert platform.load("first") == []


@pytest.mark.parametrize(("file_format", "kept"), [("iceberg", True), ("parquet", False)])
def test_redshift_keeps_a_reordered_table_only_when_columns_are_matched_by_name(file_format, kept) -> None:
    from benchbox.platforms.redshift import RedshiftAdapter

    adapter = object.__new__(RedshiftAdapter)
    columns = (("id", "bigint"), ("flag", "varchar(1)"), ("name", "varchar(1)"))
    existing = ExternalDefinition("s3://stage/orders", file_format, (columns[0], columns[2], columns[1]))
    requested = {"orders": ExternalDefinition("s3://stage/orders", file_format, columns)}

    with contextlib.nullcontext() if kept else pytest.raises(ValueError, match="will not replace the .*orders"):
        assert adapter.plan_external_tables(requested, {"orders": existing}, benchmark="") == {"orders": "keep"}
