from __future__ import annotations

import json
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
from benchbox.core.runner.runner import ValidationOptions, _execute_load_only_mode
from benchbox.core.schemas import BenchmarkConfig
from benchbox.platforms.athena import AthenaAdapter
from benchbox.platforms.azure_synapse import AzureSynapseAdapter
from benchbox.platforms.base import PlatformAdapter
from benchbox.platforms.base.data_loading import DataSourceResolver, loading_from
from benchbox.platforms.bigquery import BigQueryAdapter
from benchbox.platforms.clickhouse_cloud import ClickHouseCloudAdapter
from benchbox.platforms.databricks.adapter import DatabricksAdapter
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.platforms.ducklake import DuckLakeAdapter
from benchbox.platforms.influxdb.adapter import InfluxDBAdapter
from benchbox.platforms.motherduck import MotherDuckAdapter
from benchbox.platforms.redshift import RedshiftAdapter
from benchbox.platforms.snowflake import SnowflakeAdapter
from benchbox.platforms.snowpark_connect import SnowparkConnectAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

WRITES = ("CREATE", "DROP", "COPY", "INSERT", "PUT ", "TRUNCATE", "ALTER")


class _Benchmark:
    name = "bench"
    scale_factor = 1

    def __init__(self, output_dir: Path, suffix: str = "tbl") -> None:
        self.output_dir = output_dir
        self.tables = {
            "customer": [output_dir / f"customer.{suffix}"],
            "orders": [output_dir / f"orders_1.{suffix}", output_dir / f"orders_2.{suffix}"],
        }

    def get_schema(self) -> dict[str, Any]:
        return {name: {"columns": [{"name": "id", "type": "INTEGER"}]} for name in self.tables}

    def get_create_tables_sql(self, **_: Any) -> str:
        return ";".join(f"CREATE TABLE {name} (id INTEGER)" for name in self.tables)

    def create_enhanced_benchmark_result(self, **_: Any) -> MagicMock:
        return MagicMock()


class _SkippedLoad(_Benchmark):
    SKIP_DATA_LOADING = True


class _Server:
    def __init__(self) -> None:
        self.statements: list[str] = []

    def connect(self, *_: Any, **__: Any) -> MagicMock:
        cursor = MagicMock()
        cursor.execute.side_effect = lambda sql, *_: self.statements.append(str(sql))
        cursor.fetchone.return_value = (1,)
        cursor.fetchall.return_value = []
        connection = MagicMock()
        connection.cursor.return_value = cursor
        connection.execute.side_effect = cursor.execute.side_effect
        return connection

    @property
    def writes(self) -> list[str]:
        return [sql for sql in self.statements if any(verb in sql.upper() for verb in WRITES)]


def _dataset(directory: Path, suffix: str = "tbl", *, missing: str = "orders_2") -> _Benchmark:
    directory.mkdir(parents=True, exist_ok=True)
    benchmark = _Benchmark(directory, suffix)
    listed: dict[str, Any] = {}
    for table, paths in benchmark.tables.items():
        for path in paths:
            if path.stem == missing:
                continue
            if suffix == "parquet":
                pq.write_table(pa.table({"id": pa.array([1], pa.int32())}), path)
            else:
                path.write_text("1|\n", encoding="utf-8")
        listed[table] = {"formats": {suffix: [{"path": p.name, "size_bytes": 1, "row_count": 1} for p in paths]}}
    manifest = {"version": 2, "benchmark": "bench", "scale_factor": 1, "format_preference": [suffix], "tables": listed}
    (directory / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return benchmark


def _run(adapter: PlatformAdapter, benchmark: _Benchmark) -> Any:
    adapter.benchmark_instance = benchmark
    return adapter.run_benchmark(benchmark)


def _refused(run: Callable[[], Any]) -> None:
    with pytest.raises(ConfigurationError, match=r"'orders'.*missing or empty.*orders_2"):
        run()


def _redshift(server: _Server) -> RedshiftAdapter:
    adapter = RedshiftAdapter(host="h", database="d", username="u", password="p")
    adapter._create_admin_connection = server.connect
    adapter._connect_with_driver = server.connect
    return adapter


def _snowflake(server: _Server, monkeypatch: pytest.MonkeyPatch) -> SnowflakeAdapter:
    driver = MagicMock()
    driver.connector.connect.side_effect = server.connect
    monkeypatch.setattr("benchbox.platforms.snowflake.snowflake", driver)
    return SnowflakeAdapter(account="a", username="u", password="p", compute_resource="w", database="d")


def _databricks(server: _Server, monkeypatch: pytest.MonkeyPatch) -> DatabricksAdapter:
    monkeypatch.setattr("benchbox.platforms.databricks.adapter.databricks_sql", MagicMock(connect=server.connect))
    adapter = DatabricksAdapter(
        server_hostname="h",
        http_path="p",
        access_token="t",
        uc_catalog="c",
        uc_schema="s",
        uc_volume="v",
        disable_result_cache=False,
    )
    adapter._upload_to_uc_volume = lambda *_, **__: server.statements.append("PUT upload")
    return adapter


CLOUD: dict[str, Callable[[_Server, pytest.MonkeyPatch], PlatformAdapter]] = {
    "redshift": lambda server, _: _redshift(server),
    "snowflake": _snowflake,
    "databricks": _databricks,
}


@pytest.mark.parametrize("platform", list(CLOUD))
@pytest.mark.parametrize("existing", [True, False], ids=["rebuild", "new-database"])
def test_refused_cloud_run_sends_no_ddl_and_uploads_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str, existing: bool
) -> None:
    server = _Server()
    adapter = CLOUD[platform](server, monkeypatch)
    adapter.force_recreate = existing
    monkeypatch.setattr(adapter, "check_server_database_exists", lambda **_: existing)

    _refused(lambda: _run(adapter, _dataset(tmp_path)))

    assert server.writes == []


@pytest.mark.parametrize("force", [True, False], ids=["force", "incompatible"])
def test_refused_duckdb_rebuild_keeps_the_existing_database(tmp_path: Path, force: bool) -> None:
    path = tmp_path / "run.duckdb"
    benchmark = _dataset(tmp_path / "data", missing="")
    first = DuckDBAdapter(database_path=str(path))
    first.close_connection(first.open_loaded_database(benchmark))
    with duckdb.connect(str(path)) as connection:
        if not force:
            connection.execute("DROP TABLE customer")
        before = connection.execute("SELECT count(*) FROM orders").fetchone()
    benchmark.tables["orders"][1].unlink()

    _refused(lambda: _run(DuckDBAdapter(database_path=str(path), force_recreate=force), benchmark))

    with duckdb.connect(str(path)) as connection:
        assert connection.execute("SELECT count(*) FROM orders").fetchone() == before == (2,)


def test_refused_duckdb_run_creates_no_database(tmp_path: Path) -> None:
    path = tmp_path / "run.duckdb"

    _refused(lambda: _run(DuckDBAdapter(database_path=str(path)), _dataset(tmp_path / "data")))

    assert not path.exists()


def _external(platform: str, **options: Any) -> PlatformAdapter:
    if platform == "athena":
        adapter: PlatformAdapter = AthenaAdapter(
            s3_bucket="bench-data", s3_prefix="p", database="d", table_mode="external"
        )
    elif platform == "synapse":
        adapter = AzureSynapseAdapter(
            server="s",
            database="d",
            username="u",
            password="p",
            storage_account="a",
            container="c",
            storage_sas_token="t",
        )
    elif platform == "bigquery":
        adapter = BigQueryAdapter(project_id="p", dataset_id="d", **({"storage_bucket": "b"} | options))
    elif platform == "databricks":
        adapter = DatabricksAdapter(
            server_hostname="h", http_path="p", access_token="t", uc_catalog="c", uc_schema="s", uc_volume="v"
        )
    elif platform == "clickhouse-cloud":
        adapter = ClickHouseCloudAdapter(host="h", password="p", s3_staging_url="s3://b/p/")
    else:
        adapter = SnowflakeAdapter(
            account="a", username="u", password="p", compute_resource="w", database="d", staging_root="s3://b/p"
        )
    adapter.table_mode = "external"
    adapter.force_recreate = True
    return adapter


def _record_drops(adapter: PlatformAdapter, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    drops: list[str] = []

    def reset(**_: Any) -> bool:
        drops.append("reset")
        raise RuntimeError("database reset")

    monkeypatch.setattr(adapter, "check_server_database_exists", lambda **_: True)
    monkeypatch.setattr(adapter, "reset_database_in_place", reset)
    return drops


@pytest.mark.parametrize("platform", ["athena", "synapse", "bigquery", "clickhouse-cloud", "databricks"])
def test_refused_external_cloud_rebuild_keeps_the_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    for driver in (
        "athena.boto3",
        "athena.athena_connect",
        "azure_synapse.pyodbc",
        "databricks.adapter.databricks_sql",
    ):
        monkeypatch.setattr(f"benchbox.platforms.{driver}", MagicMock())
    monkeypatch.setattr("benchbox.platforms.azure_synapse.check_platform_dependencies", lambda *_: (True, []))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "id")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    adapter = _external(platform)
    drops = _record_drops(adapter, monkeypatch)

    _refused(lambda: _run(adapter, _dataset(tmp_path, "parquet")))

    assert drops == []


def test_external_rebuild_without_a_staging_bucket_keeps_the_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = _external("bigquery", storage_bucket=None)
    drops = _record_drops(adapter, monkeypatch)

    with pytest.raises(ValueError, match="requires a GCS bucket"):
        _run(adapter, _dataset(tmp_path, "parquet", missing=""))

    assert drops == []


@pytest.mark.parametrize("existing", [True, False], ids=["rebuild", "new-database"])
def test_refused_external_duckdb_run_changes_nothing(tmp_path: Path, existing: bool) -> None:
    path = tmp_path / "run.duckdb"
    if existing:
        with duckdb.connect(str(path)) as connection:
            connection.execute("CREATE TABLE orders AS SELECT 7 AS id")
    adapter = DuckDBAdapter(database_path=str(path), force_recreate=existing)
    adapter.table_mode = "external"

    _refused(lambda: _run(adapter, _dataset(tmp_path / "data", "parquet")))

    assert path.exists() == existing
    if existing:
        with duckdb.connect(str(path)) as connection:
            assert connection.execute("SELECT id FROM orders").fetchall() == [(7,)]


@pytest.mark.parametrize("source", ["cloud-files", "cloud-folder", "staging-folder"])
def test_external_data_that_is_not_on_this_machine_is_not_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    monkeypatch.setattr("benchbox.platforms.snowflake.snowflake", MagicMock())
    adapter = _external("snowflake" if source == "staging-folder" else "bigquery")
    benchmark = _dataset(tmp_path, "parquet")
    if source == "cloud-files":
        benchmark.tables = {"orders": ["gs://b/data/orders_1.parquet", "gs://b/data/orders_2.parquet"]}
    elif source == "cloud-folder":
        benchmark.output_dir = "gs://b/data"
    adapter.benchmark_instance = benchmark
    drops = _record_drops(adapter, monkeypatch)
    monkeypatch.setattr(adapter, "find_unrelated_objects", lambda **_: ())

    with pytest.raises(RuntimeError, match="database reset"):
        adapter.handle_existing_database()

    assert drops == ["reset"]


def test_attached_external_tables_need_no_local_files(tmp_path: Path) -> None:
    adapter = RedshiftAdapter(
        host="h",
        database="d",
        username="u",
        password="p",
        table_mode="external",
        external_schema="lake",
        external_table_action="attach",
    )

    adapter._check_load_source(_dataset(tmp_path, "parquet"))

    assert adapter._load_source is None


def test_a_reused_external_database_is_not_checked_on_connect(tmp_path: Path) -> None:
    benchmark = _dataset(tmp_path / "data", "parquet", missing="")
    path = str(tmp_path / "run.duckdb")
    adapters = [DuckDBAdapter(database_path=path) for _ in range(2)]
    for adapter in adapters:
        adapter.table_mode = "external"
        adapter.benchmark_instance = benchmark
    adapters[0].close_connection(adapters[0].open_loaded_database(benchmark))
    benchmark.tables["orders"][1].unlink()

    adapters[1].create_connection()

    assert adapters[1].database_was_reused


@pytest.mark.parametrize("existing", [True, False], ids=["rebuild", "new-database"])
def test_bigquery_without_a_bucket_refuses_cloud_files_before_the_dataset_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: bool
) -> None:
    driver = MagicMock()
    monkeypatch.setattr("benchbox.platforms.bigquery.bigquery", driver)
    adapter = BigQueryAdapter(project_id="p", dataset_id="d")
    adapter.force_recreate = existing
    drops = _record_drops(adapter, monkeypatch)
    monkeypatch.setattr(adapter, "check_server_database_exists", lambda **_: existing)
    monkeypatch.setattr(adapter, "_load_credentials", lambda *_: None)
    benchmark = _dataset(tmp_path)
    benchmark.tables = {"orders": ["gs://b/data/orders_2.tbl"]}

    with pytest.raises(ConfigurationError, match=r"'orders'.*cloud file.*gs://b/data/orders_2\.tbl.*storage_bucket"):
        _run(adapter, benchmark)

    assert drops == []
    assert driver.mock_calls == []


def test_refused_load_only_run_keeps_the_existing_database(tmp_path: Path) -> None:
    path = tmp_path / "run.duckdb"
    with duckdb.connect(str(path)) as connection:
        connection.execute("CREATE TABLE orders AS SELECT 7 AS id")
    benchmark = _dataset(tmp_path / "data")
    adapter = DuckDBAdapter(database_path=str(path), force_recreate=True)
    adapter.benchmark_instance = benchmark

    _refused(
        lambda: _execute_load_only_mode(
            benchmark=benchmark,
            benchmark_config=BenchmarkConfig(name="bench", display_name="bench", scale_factor=1),
            adapter=adapter,
            platform_config={},
            validation_opts=ValidationOptions(),
        )
    )

    with duckdb.connect(str(path)) as connection:
        assert connection.execute("SELECT id FROM orders").fetchall() == [(7,)]


@pytest.mark.parametrize("managed", [True, False], ids=["managed-database", "database-without-tables"])
def test_a_kept_database_is_checked_before_connecting_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, managed: bool
) -> None:
    server = _Server()
    adapter = _redshift(server)
    adapter.skip_database_management = managed
    adapter.benchmark_instance = _dataset(tmp_path)
    kept = SimpleNamespace(is_valid=False, can_reuse=False, warnings=[], issues=[], holds_tables=False)
    monkeypatch.setattr(adapter, "check_server_database_exists", lambda **_: True)
    monkeypatch.setattr(adapter, "check_benchmark_tables_exist", lambda **_: False)
    monkeypatch.setattr(adapter, "_validate_database_compatibility", lambda **_: kept)

    _refused(adapter.create_connection)

    assert server.statements == []


def _rows_dataset(directory: Path, first: int, rows: int) -> _Benchmark:
    benchmark = _dataset(directory, missing="")
    benchmark.tables["orders"][0].write_text("".join(f"{first + n}|\n" for n in range(rows)), encoding="utf-8")
    benchmark.tables["orders"][1].write_text(f"{first + rows}|\n", encoding="utf-8")
    return benchmark


def _load_only(adapter: PlatformAdapter, benchmark: _Benchmark) -> None:
    adapter.benchmark_instance = benchmark
    _execute_load_only_mode(
        benchmark=benchmark,
        benchmark_config=BenchmarkConfig(name="bench", display_name="bench", scale_factor=1),
        adapter=adapter,
        platform_config={},
        validation_opts=ValidationOptions(),
    )


@pytest.mark.parametrize("scale_factors", [(1, 1), (1, 10)], ids=["two-benchmarks", "two-scale-factors"])
def test_an_adapter_used_again_loads_the_files_of_the_new_run(tmp_path: Path, scale_factors: tuple[int, int]) -> None:
    path = tmp_path / "run.duckdb"
    adapter = DuckDBAdapter(database_path=str(path), force_recreate=True)
    first, second = _rows_dataset(tmp_path / "a", 1, 1), _rows_dataset(tmp_path / "b", 100, 5)
    first.scale_factor, second.scale_factor = scale_factors
    adapter.close_connection(adapter.open_loaded_database(first))

    _load_only(adapter, second)

    with duckdb.connect(str(path)) as connection:
        assert connection.execute("SELECT min(id), count(*) FROM orders").fetchone() == (100, 6)


def test_an_adapter_used_again_checks_the_files_of_the_new_run(tmp_path: Path) -> None:
    path = tmp_path / "run.duckdb"
    adapter = DuckDBAdapter(database_path=str(path), force_recreate=True)
    adapter.close_connection(adapter.open_loaded_database(_dataset(tmp_path / "a", missing="")))

    _refused(lambda: _load_only(adapter, _dataset(tmp_path / "b")))

    with duckdb.connect(str(path)) as connection:
        assert connection.execute("SELECT count(*) FROM orders").fetchone() == (2,)


def test_a_checked_source_is_not_used_for_another_benchmark_or_folder(tmp_path: Path) -> None:
    first, second = (_dataset(tmp_path / name, missing="") for name in ("a", "b"))
    resolver = DataSourceResolver(platform_name="duckdb")
    checked = resolver.resolve(first, first.output_dir)

    with loading_from((first, first.output_dir, checked)):
        assert resolver.resolve(first, first.output_dir) is checked
        assert resolver.resolve(second, second.output_dir).tables == second.tables
        assert resolver.resolve(first, second.output_dir) is not checked


def test_a_file_that_disappears_after_the_check_stops_the_load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    server = _Server()
    adapter = _redshift(server)
    monkeypatch.setattr(adapter, "check_server_database_exists", lambda **_: True)
    monkeypatch.setattr(adapter, "database_was_reused", False)
    benchmark = _dataset(tmp_path, missing="")

    def create_schema(*_: Any) -> float:
        benchmark.tables["orders"][1].unlink()
        return 0.0

    monkeypatch.setattr(adapter, "create_schema", create_schema)

    _refused(lambda: adapter._setup_fresh_database_phases(benchmark, server.connect(), None))

    assert not [sql for sql in server.statements if "INSERT" in sql or "COPY" in sql]


def test_a_first_ducklake_run_works_after_a_refused_one(tmp_path: Path) -> None:
    metadata = tmp_path / "lake" / "catalog.ducklake"
    benchmark = _dataset(tmp_path / "data")

    def adapter() -> DuckLakeAdapter:
        return DuckLakeAdapter(metadata_path=str(metadata), data_path=str(tmp_path / "files"), database_path=":memory:")

    _refused(lambda: _run(adapter(), benchmark))

    assert not metadata.exists()
    assert not (tmp_path / "files").exists()

    benchmark.tables["orders"][1].write_text("2|\n", encoding="utf-8")
    second = adapter()
    connection = second.open_loaded_database(benchmark)

    assert connection.execute("SELECT count(*) FROM orders").fetchone() == (2,)


@pytest.mark.parametrize("force", [True, False], ids=["force", "empty-catalog"])
def test_refused_ducklake_run_on_postgres_names_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, force: bool
) -> None:
    adapter = DuckLakeAdapter(
        metadata_path=str(tmp_path / "catalog.ducklake"),
        data_path=str(tmp_path / "files"),
        catalog="postgres",
        pg_database="benchdb",
        force_recreate=force,
    )
    statements: list[str] = []
    connection = MagicMock()
    connection.execute.side_effect = lambda sql, *_: statements.append(sql) or MagicMock(fetchall=list)
    monkeypatch.setattr(
        DuckDBAdapter, "create_connection", lambda self, **_: self.handle_existing_database() or connection
    )

    _refused(lambda: _run(adapter, _dataset(tmp_path / "data")))

    assert bool([sql for sql in statements if sql.startswith("ATTACH")]) is not force
    assert not [sql for sql in statements if sql.startswith(("CREATE", "DROP"))]


def test_refused_ducklake_rebuild_keeps_the_catalog(tmp_path: Path) -> None:
    metadata = tmp_path / "catalog.ducklake"
    metadata.write_bytes(b"catalog")
    adapter = DuckLakeAdapter(
        metadata_path=str(metadata), data_path=str(tmp_path / "files"), database_path=":memory:", force_recreate=True
    )

    _refused(lambda: _run(adapter, _dataset(tmp_path / "data")))

    assert metadata.read_bytes() == b"catalog"


def test_refused_ducklake_rebuild_keeps_a_shared_postgres_catalog(tmp_path: Path) -> None:
    adapter = DuckLakeAdapter(
        metadata_path=str(tmp_path / "catalog.ducklake"),
        data_path=str(tmp_path / "files"),
        catalog="postgres",
        pg_database="benchdb",
        force_recreate=True,
    )
    adapter.benchmark_instance = _dataset(tmp_path / "data")
    with duckdb.connect() as connection:
        connection.execute("ATTACH ':memory:' AS lake")
        connection.execute("CREATE TABLE lake.orders AS SELECT 7 AS id")

        _refused(lambda: adapter._resolve_postgres_catalog_reuse(connection))

        assert connection.execute("SELECT id FROM lake.orders").fetchall() == [(7,)]


def test_refused_motherduck_run_creates_no_tables(tmp_path: Path) -> None:
    adapter = MotherDuckAdapter(token="t", database="d")
    with duckdb.connect() as connection:
        adapter.connection = connection.cursor()

        _refused(lambda: _run(adapter, _dataset(tmp_path, "parquet")))

        assert connection.execute("SELECT table_name FROM duckdb_tables()").fetchall() == []


def test_refused_snowpark_connect_run_creates_and_uploads_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("benchbox.platforms.snowpark_connect.SNOWPARK_AVAILABLE", True)
    adapter = SnowparkConnectAdapter(
        account="a", user="u", password="p", database="d", schema="s", compute_resource="w"
    )
    adapter._session = session = MagicMock()

    _refused(lambda: _run(adapter, _dataset(tmp_path, "parquet")))

    statements = [str(call.args[0]).upper() for call in session.sql.call_args_list]
    assert not [sql for sql in statements if any(verb in sql for verb in WRITES)]
    session.file.put.assert_not_called()


def test_sources_are_resolved_once_for_a_run_that_loads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    locate = DataSourceResolver.locate
    resolved: list[Path] = []

    def counted(self: DataSourceResolver, benchmark: Any, data_dir: Path, manifest_data=None) -> Any:
        resolved.append(data_dir)
        return locate(self, benchmark, data_dir, manifest_data)

    monkeypatch.setattr(DataSourceResolver, "locate", counted)
    adapter = DuckDBAdapter(database_path=str(tmp_path / "run.duckdb"))
    connection = adapter.open_loaded_database(_dataset(tmp_path / "data", missing=""))

    assert connection.execute("SELECT count(*) FROM orders").fetchone() == (2,)
    assert resolved == [tmp_path / "data"]


def test_a_second_run_checks_the_files_again(tmp_path: Path) -> None:
    benchmark = _dataset(tmp_path / "data", missing="")
    adapter = DuckDBAdapter(database_path=str(tmp_path / "run.duckdb"), force_recreate=True)
    adapter.close_connection(adapter.open_loaded_database(benchmark))
    benchmark.tables["orders"][1].unlink()

    _refused(lambda: adapter.open_loaded_database(benchmark))


def test_a_reused_database_needs_no_source_files(tmp_path: Path) -> None:
    benchmark = _dataset(tmp_path / "data", missing="")
    path = str(tmp_path / "run.duckdb")
    first = DuckDBAdapter(database_path=path)
    first.close_connection(first.open_loaded_database(benchmark))
    benchmark.tables["orders"][1].unlink()

    adapter = DuckDBAdapter(database_path=path)
    adapter.benchmark = adapter.benchmark_instance = benchmark
    connection = adapter.create_connection()

    assert adapter.database_was_reused
    assert connection.execute("SELECT count(*) FROM orders").fetchone() == (2,)


def test_a_benchmark_that_loads_no_files_is_not_checked(tmp_path: Path) -> None:
    _dataset(tmp_path / "data")
    adapter = DuckDBAdapter(database_path=str(tmp_path / "run.duckdb"))

    connection = adapter.open_loaded_database(_SkippedLoad(tmp_path / "data"))

    assert connection.execute("SELECT count(*) FROM orders").fetchone() == (0,)


def test_influxdb_refuses_a_listed_table_file_that_is_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("benchbox.platforms.influxdb.adapter.INFLUXDB_AVAILABLE", True)
    monkeypatch.setattr("benchbox.platforms.influxdb._dependencies.INFLUXDB3_AVAILABLE", True)
    present = tmp_path / "cpu.csv"
    present.write_text("time,hostname,usage_user\n2026-01-01T00:00:00Z,h1,1.5\n", encoding="utf-8")
    benchmark = SimpleNamespace(tables={"cpu": present, "mem": tmp_path / "mem.csv"})
    connection = MagicMock()

    with pytest.raises(ConfigurationError, match=r"'mem'.*missing or empty.*mem\.csv"):
        InfluxDBAdapter(host="h", token="t", database="d").load_data(benchmark, connection, tmp_path)

    connection.write_table.assert_not_called()
