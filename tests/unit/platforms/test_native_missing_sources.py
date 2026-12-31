from __future__ import annotations

import json
import logging
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.core.exceptions import ConfigurationError
from benchbox.core.runner.runner import _loaded_entries_valid, _resolve_loader_source
from benchbox.platforms.athena import AthenaAdapter
from benchbox.platforms.azure_synapse import AzureSynapseAdapter
from benchbox.platforms.bigquery import BigQueryAdapter
from benchbox.platforms.clickhouse_cloud import ClickHouseCloudAdapter
from benchbox.platforms.databend.adapter import DatabendAdapter
from benchbox.platforms.databricks.adapter import DatabricksAdapter
from benchbox.platforms.dataframe.benchmark_mixin import DataFrameRunOptions, DataLoadingError
from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter
from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter
from benchbox.platforms.datafusion import DataFusionAdapter
from benchbox.platforms.doris import DorisAdapter
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.platforms.fabric_warehouse import FabricWarehouseAdapter
from benchbox.platforms.firebolt import FireboltAdapter
from benchbox.platforms.gizmosql import GizmoSQLAdapter
from benchbox.platforms.polars_platform import PolarsAdapter
from benchbox.platforms.postgresql import PostgreSQLAdapter
from benchbox.platforms.questdb import QuestDBAdapter
from benchbox.platforms.redshift import RedshiftAdapter
from benchbox.platforms.singlestore import SingleStoreAdapter
from benchbox.platforms.snowflake import SnowflakeAdapter
from benchbox.platforms.spark import SparkAdapter
from benchbox.platforms.sqlite import SQLiteAdapter
from benchbox.platforms.starrocks import StarRocksAdapter
from benchbox.platforms.trino import TrinoAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]


class _Benchmark:
    name = "bench"
    scale_factor = 1

    def __init__(self, tables: dict[str, list[Any]]) -> None:
        self.tables = tables

    def get_schema(self) -> dict[str, Any]:
        return {name: {"columns": [{"name": "id", "type": "INTEGER"}]} for name in self.tables}

    def get_create_tables_sql(self, **_: Any) -> str:
        return ";".join(f"CREATE TABLE {name} (id INTEGER)" for name in self.tables)


class _Loads:
    def __init__(self) -> None:
        self.files: list[str] = []

    def record(self, *args: Any, **kwargs: Any) -> Any:
        for value in (*args, *kwargs.values()):
            for path in value if isinstance(value, list) else [value]:
                if isinstance(path, Path) and path.name.startswith("orders"):
                    self.files.append(path.name)
        return 1


def _connection() -> MagicMock:
    connection = MagicMock()
    connection.cursor.return_value.fetchone.return_value = (1,)
    connection.cursor.return_value.fetchall.return_value = []
    connection.cursor.return_value.rowcount = 1
    connection.execute.return_value = [(1,)]
    return connection


def _bare(adapter_class: type, **attributes: Any) -> Any:
    adapter = object.__new__(adapter_class)
    defaults = {
        "table_mode": "native",
        "requested_table_format": None,
        "platform_config": {},
        "logger": logging.getLogger(__name__),
        "tuning_enabled": False,
        "unified_tuning_configuration": None,
        "get_effective_tuning_configuration": lambda: None,
        "verbose_enabled": False,
        "very_verbose_enabled": False,
        "force_upload": False,
        "dry_run_mode": False,
        "force_recreate": False,
        "schema": "s",
        "database": "db",
        "catalog": "c",
    }
    for name, value in (defaults | attributes).items():
        try:
            setattr(adapter, name, value)
        except AttributeError:
            adapter.__dict__[f"_{name}"] = value
    return adapter


def _redshift(loads: _Loads, **attributes: Any) -> Any:
    return _bare(
        RedshiftAdapter,
        **{"s3_bucket": None, "_load_table_via_insert": loads.record, "_load_table_via_s3": loads.record} | attributes,
        _create_s3_client=MagicMock(),
    )


def _snowflake(loads: _Loads) -> Any:
    return _bare(
        SnowflakeAdapter,
        query_tag="t",
        _guard_greybeam_database_write=lambda: None,
        _create_load_file_formats=lambda cursor: cursor.execute("CREATE FILE FORMAT f"),
        _load_table_from_stage=loads.record,
    )


def _bigquery(loads: _Loads, bucket: str | None = None) -> Any:
    return _bare(
        BigQueryAdapter,
        project_id="p",
        dataset_id="d",
        storage_bucket=bucket,
        _create_storage_bucket=MagicMock(),
        _load_table_direct=loads.record,
        _load_table_via_cloud_storage=loads.record,
    )


def _athena(loads: _Loads) -> Any:
    client = MagicMock()
    client.get_paginator.return_value.paginate.return_value = []
    client.upload_file.side_effect = lambda path, *_: loads.record(Path(path))
    return _bare(
        AthenaAdapter,
        s3_bucket="b",
        s3_prefix="p",
        data_format="text",
        _get_s3_client=lambda: client,
        _load_text_mode_table=lambda **kwargs: kwargs["uploaded_rows"],
    )


def _synapse(loads: _Loads, account: str | None = None) -> Any:
    def upload(_table: str, files: list[Path]) -> list[str]:
        loads.record(files)
        return [path.name for path in files]

    return _bare(
        AzureSynapseAdapter,
        storage_account=account,
        container=account,
        storage_sas_token=None,
        storage_credential=None,
        _setup_external_data_source=lambda _: None,
        _upload_to_blob=upload,
    )


def _clickhouse_cloud(loads: _Loads) -> Any:
    return _bare(
        ClickHouseCloudAdapter,
        s3_staging_url="s3://b/p/",
        s3_region=None,
        _ingest_staged_glob=loads.record,
    )


def _firebolt(loads: _Loads, staging: str | None = None) -> Any:
    client = MagicMock()
    client.upload_file.side_effect = lambda path, *_: loads.record(Path(path))
    return _bare(
        FireboltAdapter,
        deployment_mode="cloud" if staging else "core",
        core_native_load=False,
        s3_staging_url=staging,
        s3_region=None,
        _create_s3_client=lambda: client,
        _get_parameter_placeholder=lambda _: "?",
        _core_native_load_eligible=lambda *_: False,
        _load_file_via_insert=loads.record,
    )


def _databricks(loads: _Loads) -> Any:
    return _bare(
        DatabricksAdapter,
        table_format="delta",
        staging_root=None,
        uc_catalog="c",
        uc_schema="s",
        uc_volume="v",
        server_hostname="h",
        access_token="t",
        _ensure_uc_volume_exists=lambda *_: None,
        _try_reuse_uc_volume_data=lambda *_: None,
        _load_single_table=lambda *_: (1, 0.0, 0.0),
        _upload_file_content_to_uc=loads.record,
    )


def _mysql_wire(adapter_class: type) -> Callable[[_Loads], Any]:
    return lambda loads: _bare(
        adapter_class,
        _load_resolved_data_file=loads.record,
        optimize_table=lambda *_, **__: None,
        analyze_table=lambda *_, **__: None,
    )


def _gizmosql(loads: _Loads) -> Any:
    return _bare(
        GizmoSQLAdapter,
        require_writable=lambda _: None,
        _connect=MagicMock(),
        _configure_session=lambda _: None,
        _commit=lambda _: None,
        load_table_files=loads.record,
    )


@pytest.mark.parametrize("adapter_class", [PolarsDataFrameAdapter, PandasDataFrameAdapter])
@pytest.mark.parametrize("prefer_parquet", [False, True])
@pytest.mark.parametrize("unusable", ["missing", "zero-byte"])
def test_dataframe_rejects_an_unusable_shard_before_loading_any_table(
    tmp_path: Path, adapter_class: type, prefer_parquet: bool, unusable: str
) -> None:
    first, second = tmp_path / "orders_1.tbl", tmp_path / "orders_2.tbl"
    first.write_text("1|\n2|\n")
    if unusable == "zero-byte":
        second.touch()
    adapter = adapter_class(working_dir=str(tmp_path / "work"))
    adapter.load_table = MagicMock()
    benchmark = _Benchmark({"orders": [first, second]})
    options = DataFrameRunOptions(prefer_parquet=prefer_parquet)

    error = ConfigurationError if unusable == "zero-byte" else DataLoadingError
    with pytest.raises(error, match=r"orders.*orders_2\.tbl"):
        adapter.load_benchmark_into_context(benchmark, tmp_path, scale_factor=1, options=options)
    adapter.load_table.assert_not_called()


@pytest.mark.parametrize("adapter_class", [PolarsDataFrameAdapter, PandasDataFrameAdapter])
def test_dataframe_loads_all_listed_shards(tmp_path: Path, adapter_class: type) -> None:
    paths = [tmp_path / "orders_1.tbl", tmp_path / "orders_2.tbl"]
    for number, path in enumerate(paths):
        path.write_text(f"{number}\n")
    adapter = adapter_class(working_dir=str(tmp_path / "work"))
    context = adapter.load_benchmark_into_context(
        _Benchmark({"orders": paths}), tmp_path, scale_factor=1, options=DataFrameRunOptions(prefer_parquet=False)
    )
    assert adapter.get_row_count(context.get_table("orders").native) == 2


LOADERS: dict[str, Callable[[_Loads], Any]] = {
    "redshift-insert": _redshift,
    "redshift-s3": lambda loads: _redshift(loads, s3_bucket="b", boto3=True),
    "snowflake": _snowflake,
    "bigquery-direct": _bigquery,
    "bigquery-bucket": lambda loads: _bigquery(loads, "b"),
    "athena": _athena,
    "synapse-direct": _synapse,
    "synapse-blob": lambda loads: _synapse(loads, "a"),
    "clickhouse-cloud": _clickhouse_cloud,
    "databend": lambda loads: _bare(DatabendAdapter, _insert_files_batched=loads.record),
    "fabric-warehouse": lambda loads: _bare(FabricWarehouseAdapter, _load_data_via_onelake=loads.record),
    "firebolt-insert": _firebolt,
    "firebolt-s3": lambda loads: _firebolt(loads, "s3://b/p/"),
    "databricks": _databricks,
    "polars": lambda loads: _bare(PolarsAdapter, execution_mode="lazy", _load_table=loads.record),
    "datafusion": lambda loads: _bare(
        DataFusionAdapter,
        data_format="parquet",
        _load_table_parquet=loads.record,
        _create_empty_schema_tables=MagicMock(),
    ),
    "postgresql": lambda loads: _bare(PostgreSQLAdapter),
    "questdb": lambda loads: _bare(
        QuestDBAdapter, loading_method="rest", _load_table_via_rest_api=loads.record, _http_ping=None
    ),
    "doris": _mysql_wire(DorisAdapter),
    "starrocks": lambda loads: _bare(StarRocksAdapter, host="h", http_port=1, port=1, username="u", password="p"),
    "singlestore": _mysql_wire(SingleStoreAdapter),
    "trino": lambda loads: _bare(TrinoAdapter, source_catalog=None),
    "spark": lambda loads: _bare(SparkAdapter),
    "gizmosql": _gizmosql,
    "duckdb": lambda loads: DuckDBAdapter(database_path=":memory:"),
    "sqlite": lambda loads: SQLiteAdapter(database_path=":memory:"),
}


LOCAL_CONNECTIONS = {"duckdb": lambda: duckdb.connect(), "sqlite": lambda: sqlite3.connect(":memory:")}
UNRECORDED = {"duckdb", "sqlite", "postgresql", "synapse-direct", "trino", "spark", "starrocks"}
ALL_LOADERS = pytest.mark.parametrize("loader", list(LOADERS))


def _write_manifest(directory: Path, tables: dict[str, list[Path]]) -> None:
    listed = {
        table: {"formats": {"tbl": [{"path": path.name, "size_bytes": 1, "row_count": 1} for path in paths]}}
        for table, paths in tables.items()
    }
    manifest = {"version": 2, "benchmark": "bench", "scale_factor": 1, "format_preference": ["tbl"], "tables": listed}
    (directory / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def _load(loader: str, directory: Path, tables: dict[str, list[Path]], loads: _Loads) -> tuple[Any, dict[str, int]]:
    _write_manifest(directory, tables)
    connection = LOCAL_CONNECTIONS.get(loader, _connection)()
    benchmark = _Benchmark(tables)
    adapter = LOADERS[loader](loads)
    if loader in LOCAL_CONNECTIONS:
        adapter.write_database_marker(connection)
        for statement in benchmark.get_create_tables_sql().split(";"):
            connection.execute(statement)
    elif loader == "datafusion":
        adapter.create_schema(benchmark, connection)
    elif loader not in {"snowflake", "bigquery-direct", "bigquery-bucket", "databend", "fabric-warehouse"}:
        adapter._get_existing_tables = lambda _: [*tables, "benchbox_database_marker"]
    elif loader in {"snowflake", "bigquery-direct", "bigquery-bucket", "databend", "fabric-warehouse"}:
        catalog = [*tables, "benchbox_database_marker"]
        if loader.startswith("bigquery"):
            connection.list_tables.return_value = [SimpleNamespace(table_id=name) for name in catalog]
        elif loader == "databend":
            connection.query_iter.side_effect = lambda _: iter((name,) for name in catalog)
        else:
            connection.cursor.return_value.fetchall.return_value = [(name,) for name in catalog]
    try:
        return connection, adapter.load_data(benchmark, connection, directory)[0]
    except ConfigurationError:
        for table in tables if loader in LOCAL_CONNECTIONS else ():
            assert connection.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)
        statements = " ".join(str(call) for call in getattr(connection, "mock_calls", ()))
        assert not any(verb in statements for verb in ("CREATE", "COPY", "INSERT", "PUT"))
        raise


@pytest.fixture(autouse=True)
def _no_cloud_clients(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "id")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    monkeypatch.setitem(sys.modules, "databricks.sdk", SimpleNamespace(WorkspaceClient=MagicMock()))
    monkeypatch.setitem(
        sys.modules, "databricks.sdk.errors", SimpleNamespace(NotFound=type("NotFound", (Exception,), {}))
    )


@ALL_LOADERS
@pytest.mark.parametrize("unusable", ["missing", "zero-byte"])
def test_native_load_stops_before_a_listed_file_is_skipped(tmp_path: Path, loader: str, unusable: str) -> None:
    customer, first, second = (tmp_path / f"{name}.tbl" for name in ("customer", "orders_1", "orders_2"))
    for path in (customer, first):
        path.write_text("1|\n2|\n", encoding="utf-8")
    if unusable == "zero-byte":
        second.touch()
    loads = _Loads()

    with pytest.raises(ConfigurationError, match=r"'orders'.*missing or empty.*orders_2\.tbl"):
        _load(loader, tmp_path, {"customer": [customer], "orders": [first, second]}, loads)

    assert not loads.files


@pytest.mark.parametrize(
    "loader",
    [name for name in LOADERS if name not in UNRECORDED],
)
def test_native_load_reads_every_listed_file(tmp_path: Path, loader: str) -> None:
    paths = [tmp_path / "orders_1.tbl", tmp_path / "orders_2.tbl"]
    for path in paths:
        path.write_text("1|\n", encoding="utf-8")
    loads = _Loads()

    _load(loader, tmp_path, {"orders": paths}, loads)

    assert sorted(set(loads.files)) == ["orders_1.tbl", "orders_2.tbl"]


@pytest.mark.parametrize("adapter_class", [DuckDBAdapter, PolarsAdapter, DataFusionAdapter])
def test_native_load_accepts_a_parquet_file_without_rows(tmp_path: Path, adapter_class: type) -> None:
    paths = [tmp_path / "orders_1.parquet", tmp_path / "orders_2.parquet"]
    for rows, path in enumerate(paths):
        pq.write_table(pa.table({"id": pa.array(range(rows), pa.int32())}), path)
    benchmark = _Benchmark({"orders": paths})
    if adapter_class is DuckDBAdapter:
        adapter, connection = DuckDBAdapter(database_path=":memory:"), duckdb.connect()
        adapter.write_database_marker(connection)
        connection.execute(benchmark.get_create_tables_sql())
    else:
        adapter = adapter_class(working_dir=str(tmp_path / "work"))
        connection = adapter.create_connection()
        adapter.create_schema(benchmark, connection)

    assert adapter.load_data(benchmark, connection, tmp_path)[0] == {"orders": 1}


def test_databricks_loads_staged_files_that_are_not_on_this_machine(tmp_path: Path) -> None:
    adapter = _databricks(_Loads())
    adapter.staging_root = "s3://bucket/data"
    benchmark = _Benchmark({"orders": [tmp_path / "orders_1.tbl", tmp_path / "orders_2.tbl"]})

    assert adapter.load_data(benchmark, _connection(), tmp_path)[0] == {"orders": 1}


def test_databricks_refuses_a_cloud_table_beside_local_ones(tmp_path: Path) -> None:
    local = tmp_path / "customer.tbl"
    local.write_text("1|\n", encoding="utf-8")
    benchmark = _Benchmark({"customer": [local], "orders": ["dbfs:/Volumes/c/s/v/data/orders_1.tbl"]})
    connection = _connection()

    with pytest.raises(ConfigurationError, match=r"'orders'.*cloud file.*orders_1\.tbl.*only cloud files"):
        _databricks(_Loads()).load_data(benchmark, connection, tmp_path)

    executed = [call.args[0] for call in connection.cursor.return_value.execute.call_args_list]
    assert all(sql.startswith(("SELECT", "SHOW")) for sql in executed)


def test_bigquery_loads_cloud_files_only_with_a_bucket(tmp_path: Path) -> None:
    benchmark = _Benchmark({"orders": ["gs://bucket/orders_1.tbl"]})

    connection = _connection()
    connection.list_tables.return_value = [
        SimpleNamespace(table_id="orders"),
        SimpleNamespace(table_id="benchbox_database_marker"),
    ]
    assert _bigquery(_Loads(), "b").load_data(benchmark, connection, tmp_path)[0] == {"ORDERS": 1}
    with pytest.raises(ConfigurationError, match=r"'orders'.*orders_1\.tbl"):
        _bigquery(_Loads()).load_data(benchmark, connection, tmp_path)


def test_a_missing_listed_file_still_makes_the_runner_regenerate(tmp_path: Path) -> None:
    present = tmp_path / "orders_1.tbl"
    present.write_text("1|\n", encoding="utf-8")
    tables = {"orders": [present, tmp_path / "orders_2.tbl"]}
    _write_manifest(tmp_path, tables)
    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))

    source = _resolve_loader_source(SimpleNamespace(tables={}), tmp_path, {}, "duckdb", None, manifest)
    assert not _loaded_entries_valid(manifest, tmp_path, source, None)
