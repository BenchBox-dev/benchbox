from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.core.exceptions import ConfigurationError
from benchbox.core.runner.runner import ValidationOptions, _execute_load_only_mode
from benchbox.core.schemas import BenchmarkConfig
from benchbox.platforms.base import PlatformAdapter
from benchbox.platforms.base.data_loading import DataSourceResolver
from benchbox.platforms.databricks.adapter import DatabricksAdapter
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.platforms.ducklake import DuckLakeAdapter
from benchbox.platforms.motherduck import MotherDuckAdapter
from benchbox.platforms.redshift import RedshiftAdapter
from benchbox.platforms.snowflake import SnowflakeAdapter
from benchbox.platforms.snowpark_connect import SnowparkConnectAdapter

pytestmark = [pytest.mark.unit, pytest.mark.fast]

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

    def counted(self: DataSourceResolver, benchmark: Any, data_dir: Path) -> Any:
        resolved.append(data_dir)
        return locate(self, benchmark, data_dir)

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
