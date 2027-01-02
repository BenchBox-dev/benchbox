# Copyright 2026 Joe Harris / BenchBox Project
# Licensed under the MIT License. See LICENSE file in the project root for details.


from __future__ import annotations

import json
import os
import uuid
import warnings
from functools import cache
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pyarrow.parquet as pq
import pytest

from benchbox.core.exceptions import ConfigurationError
from benchbox.platforms.ducklake import DuckLakeAdapter
from tests.integration._cli_e2e_utils import run_cli_command
from tests.integration.platforms.conftest import get_env_or_skip, skip_unless_docker_service

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
]


_PROBE_FAILURES: dict[str, str] = {}


@cache
def _probe_extension(name: str) -> bool:
    try:
        conn = duckdb.connect(":memory:")
        try:
            conn.execute(f"INSTALL {name}")
            conn.execute(f"LOAD {name}")
            return True
        finally:
            conn.close()
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"
        _PROBE_FAILURES[name] = reason
        warnings.warn(
            f"DuckDB extension probe failed for {name!r} ({reason}). This result is cached for the "
            f"whole session, so every DuckLake test depending on {name!r} will now skip. If this was "
            "a transient extension-repository/network failure, re-run rather than trusting the skips.",
            stacklevel=2,
        )
        return False


def _skip_unless_extensions(*names: str) -> None:
    missing = [name for name in names if not _probe_extension(name)]
    if missing:
        detail = ", ".join(f"{name} [{_PROBE_FAILURES.get(name, 'reason not recorded')}]" for name in missing)
        pytest.skip(f"DuckDB extension(s) not available: {detail}")


def test_local_ducklake_rechecks_stored_orders_on_reopen(tmp_path: Path) -> None:
    from benchbox import TPCH

    _skip_unless_extensions("ducklake")
    config = {"metadata_path": str(tmp_path / "lake.ducklake"), "data_path": str(tmp_path / "data")}
    first = DuckLakeAdapter(**config)
    connection = first.create_connection()
    try:
        connection.execute("CREATE TABLE orders AS SELECT * FROM range(15001)")
    finally:
        first.close_connection(connection)

    second = DuckLakeAdapter(**config)
    second.benchmark_instance = TPCH(scale_factor=0.01, output_dir=tmp_path)
    with pytest.raises(RuntimeError, match=r"orders \(15,001 rows, at most 15,000 expected"):
        second.create_connection()
    third = DuckLakeAdapter(**config)
    connection = third.create_connection()
    try:
        assert connection.execute("SELECT count(*) FROM orders").fetchone() == (15_001,)
    finally:
        third.close_connection(connection)


@pytest.mark.parametrize("format_name", ["delta", "iceberg", "ducklake"])
def test_ducklake_engine_loads_table_folder_into_the_lake(tmp_path: Path, format_name: str) -> None:
    import pyarrow as pa

    source_root = tmp_path / "source"
    table_dir = source_root / "orders"
    table_dir.mkdir(parents=True)
    rows = pa.table({"o_orderkey": [1, 2], "o_comment": ["", "kept"]})
    adapter = DuckLakeAdapter(metadata_path=str(tmp_path / "lake.ducklake"), data_path=str(tmp_path / "data"))
    adapter.requested_table_format = format_name
    connection = adapter.create_connection()
    try:
        if format_name == "delta":
            from deltalake import write_deltalake

            write_deltalake(str(table_dir), rows)
        elif format_name == "iceberg":
            from pyiceberg.catalog.sql import SqlCatalog

            catalog = SqlCatalog("test", uri=f"sqlite:///{source_root}/catalog.db", warehouse=source_root.as_uri())
            try:
                catalog.create_namespace("ns")
                catalog.create_table("ns.orders", schema=rows.schema, location=table_dir.as_uri()).append(rows)
            finally:
                catalog.engine.dispose()
        else:
            with duckdb.connect() as source:
                source.execute("LOAD ducklake")
                source.execute(f"ATTACH 'ducklake:{table_dir}/metadata.ducklake' AS src (DATA_PATH '{table_dir}/data')")
                source.register("rows", rows)
                source.execute("CREATE TABLE src.main.orders AS SELECT * FROM rows")

        benchmark = SimpleNamespace(
            tables={"orders": [table_dir]},
            get_create_tables_sql=lambda **_: "CREATE TABLE orders(o_orderkey BIGINT, o_comment VARCHAR)",
        )
        adapter.create_schema(benchmark, connection)
        stats, _, _ = adapter.load_data(benchmark, connection, source_root)
        assert stats == {"orders": 2}
        assert connection.execute("SELECT * FROM lake.main.orders ORDER BY 1").fetchall() == [(1, ""), (2, "kept")]
    finally:
        adapter.close_connection(connection)


def test_ducklake_loads_both_shards_after_the_missing_one_is_restored(tmp_path: Path) -> None:
    _skip_unless_extensions("ducklake")
    first, second = tmp_path / "orders_1.tbl", tmp_path / "orders_2.tbl"
    first.write_text("1|\n")
    benchmark = SimpleNamespace(
        name="bench",
        scale_factor=1,
        output_dir=tmp_path,
        tables={"orders": [first, second]},
        get_schema=lambda: {"orders": {"columns": [{"name": "id", "type": "INTEGER"}]}},
        get_create_tables_sql=lambda **_: "CREATE TABLE orders (id INTEGER)",
    )
    config = {"metadata_path": str(tmp_path / "catalog.ducklake"), "data_path": str(tmp_path / "files")}
    with pytest.raises(ConfigurationError, match=r"orders.*orders_2\.tbl"):
        DuckLakeAdapter(**config).open_loaded_database(benchmark)

    second.write_text("2|\n")
    connection = DuckLakeAdapter(**config).open_loaded_database(benchmark)
    try:
        assert connection.execute("SELECT id FROM orders ORDER BY id").fetchall() == [(1,), (2,)]
    finally:
        connection.close()


@pytest.mark.parametrize(("requested", "written"), [(None, "ZSTD"), ("snappy", "SNAPPY")])
def test_the_ducklake_platform_writes_the_requested_codec(tmp_path: Path, requested: str | None, written: str) -> None:
    _skip_unless_extensions("ducklake")
    config = {"metadata_path": str(tmp_path / "lake.ducklake"), "data_path": str(tmp_path / "data")}
    if requested:
        config["options"] = {"parquet_compression": requested}
    adapter = DuckLakeAdapter.from_config(config)
    connection = adapter.create_connection()
    try:
        connection.execute("CREATE TABLE t AS SELECT range AS k FROM range(20000)")
    finally:
        connection.close()

    files = list((tmp_path / "data").rglob("*.parquet"))
    assert files
    assert {pq.read_metadata(path).row_group(0).column(0).compression for path in files} == {written}


def _stored_codec(connection) -> str | None:
    row = connection.execute(
        "SELECT value FROM ducklake_options('lake') WHERE option_name = 'parquet_compression'"
    ).fetchone()
    return row[0] if row else None


@pytest.mark.parametrize(("requested", "expected"), [(None, "gzip"), ("snappy", "snappy")])
def test_the_ducklake_platform_keeps_a_stored_codec_unless_one_is_named(
    tmp_path: Path, requested: str | None, expected: str
) -> None:
    _skip_unless_extensions("ducklake")
    config = {"metadata_path": str(tmp_path / "lake.ducklake"), "data_path": str(tmp_path / "data")}
    connection = DuckLakeAdapter.from_config({**config, "options": {"parquet_compression": "gzip"}}).create_connection()
    connection.close()
    adapter = DuckLakeAdapter.from_config({**config, "options": {"parquet_compression": requested}})

    connection = adapter.create_connection()
    try:
        assert _stored_codec(connection) == expected
    finally:
        connection.close()
    assert adapter.get_platform_info()["configuration"]["write_parquet_compression"] == expected


class TestDuckLakeLiveConnection:
    def setup_method(self) -> None:
        _skip_unless_extensions("ducklake")

    def test_cursor_defaults_to_lake_catalog(self, tmp_path):
        metadata_path = tmp_path / "catalog.ducklake"
        data_path = tmp_path / "data"
        adapter = DuckLakeAdapter(metadata_path=str(metadata_path), data_path=str(data_path))

        connection = adapter.create_connection()
        try:
            connection.execute("CREATE TABLE nation (id INTEGER, name VARCHAR)")
            connection.execute("INSERT INTO nation VALUES (1, 'ALGERIA')")

            cur = connection.cursor()
            cur.execute("SELECT 1 FROM nation LIMIT 1")
            assert cur.fetchone() is not None

            assert connection.cursor().execute("SELECT current_catalog()").fetchone()[0] == "lake"

            assert connection.execute("SELECT count(*) FROM nation").fetchone()[0] == 1
        finally:
            connection.close()

    def test_create_connection_attaches_lake_catalog(self, tmp_path):
        metadata_path = tmp_path / "catalog.ducklake"
        data_path = tmp_path / "data"
        adapter = DuckLakeAdapter(metadata_path=str(metadata_path), data_path=str(data_path))

        conn = adapter.create_connection()
        try:
            assert metadata_path.parent.is_dir()
            assert data_path.is_dir()

            conn.execute("CREATE TABLE ducklake_smoke (id INTEGER, name VARCHAR)")
            conn.execute("INSERT INTO ducklake_smoke SELECT i, 'name-' || i::VARCHAR FROM range(12) AS rows(i)")
            rows = conn.execute("SELECT * FROM ducklake_smoke ORDER BY id").fetchall()
            assert rows == [(i, f"name-{i}") for i in range(12)]

            current_catalog = conn.execute("SELECT current_catalog()").fetchone()[0]
            assert current_catalog == "lake"
        finally:
            conn.close()

        assert metadata_path.exists()
        parquet_files = list(data_path.rglob("*.parquet"))
        assert len(parquet_files) >= 1

    def test_force_recreate_rebuilds_fresh_catalog(self, tmp_path):
        metadata_path = tmp_path / "catalog.ducklake"
        data_path = tmp_path / "data"

        adapter1 = DuckLakeAdapter(metadata_path=str(metadata_path), data_path=str(data_path))
        conn1 = adapter1.create_connection()
        try:
            conn1.execute("CREATE TABLE t (id INTEGER)")
            conn1.execute("INSERT INTO t SELECT i FROM range(12) AS rows(i)")
        finally:
            conn1.close()
        assert metadata_path.exists()
        assert list(data_path.rglob("*.parquet"))

        adapter2 = DuckLakeAdapter(
            metadata_path=str(metadata_path),
            data_path=str(data_path),
            force_recreate=True,
            drop_unrelated_tables=True,
        )
        assert adapter2.force_recreate is True

        conn2 = adapter2.create_connection()
        try:
            conn2.execute("CREATE TABLE t (id INTEGER)")
            count = conn2.execute("SELECT COUNT(*) FROM t").fetchone()[0]
            assert count == 0
        finally:
            conn2.close()
        assert adapter2.database_was_reused is False

    def test_handle_existing_database_force_removes_artifacts(self, tmp_path):
        metadata_path = tmp_path / "catalog.ducklake"
        data_path = tmp_path / "data"

        adapter = DuckLakeAdapter(metadata_path=str(metadata_path), data_path=str(data_path))
        conn = adapter.create_connection()
        try:
            conn.execute("CREATE TABLE t (id INTEGER)")
        finally:
            conn.close()
        assert metadata_path.exists()
        assert data_path.exists()

        adapter._reset_run_scoped_state()
        adapter.force_recreate = True
        adapter.drop_unrelated_tables = True
        adapter.handle_existing_database()

        assert not metadata_path.exists()
        assert not data_path.exists() or not any(data_path.iterdir())
        assert adapter.database_was_reused is False

    def test_get_platform_info_reports_ducklake_metadata(self, tmp_path):
        metadata_path = tmp_path / "catalog.ducklake"
        data_path = tmp_path / "data"
        adapter = DuckLakeAdapter(metadata_path=str(metadata_path), data_path=str(data_path))

        conn = adapter.create_connection()
        try:
            info = adapter.get_platform_info(conn)
        finally:
            conn.close()

        assert info["platform_type"] == "ducklake"
        assert info["platform_name"] == "DuckLake"
        assert info["catalog_backend"] == "duckdb"
        assert info["metadata_path"] == str(metadata_path)
        assert info["data_path"] == str(data_path)
        assert "ducklake_extension_version" in info

    def test_sqlite_catalog_end_to_end(self, tmp_path):
        metadata_path = tmp_path / "catalog.ducklake"
        data_path = tmp_path / "data"
        adapter = DuckLakeAdapter(
            metadata_path=str(metadata_path),
            data_path=str(data_path),
            catalog="sqlite",
        )
        sqlite_metadata_path = tmp_path / "catalog.sqlite"
        assert adapter.metadata_path == sqlite_metadata_path

        conn = adapter.create_connection()
        try:
            conn.execute("CREATE TABLE sqlite_smoke (id INTEGER, name VARCHAR)")
            conn.execute("INSERT INTO sqlite_smoke SELECT i, 'name-' || i::VARCHAR FROM range(12) AS rows(i)")
            rows = conn.execute("SELECT * FROM sqlite_smoke ORDER BY id").fetchall()
            assert rows == [(i, f"name-{i}") for i in range(12)]

            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM sqlite_smoke")
            assert cur.fetchone()[0] == 12
        finally:
            conn.close()

        assert sqlite_metadata_path.exists()
        assert not metadata_path.exists()
        parquet_files = list(data_path.rglob("*.parquet"))
        assert len(parquet_files) >= 1


class TestDuckLakeSqliteCatalogLive:
    def setup_method(self) -> None:
        _skip_unless_extensions("ducklake", "sqlite")

    def test_tpch_sf001_sqlite_catalog_end_to_end(self, tmp_path: Path) -> None:
        result = run_cli_command(
            [
                "run",
                "--platform",
                "ducklake",
                "--benchmark",
                "tpch",
                "--scale",
                "0.01",
                "--platform-option",
                "catalog=sqlite",
                "--queries",
                "Q1,Q6,Q17",
                "--seed",
                "7",
                "--non-interactive",
            ],
            cwd=tmp_path,
        )
        assert result.returncode == 0, (
            f"benchbox run failed (exit {result.returncode}).\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        )

        result_files = sorted((tmp_path / "benchmark_runs" / "results").glob("*.json"))
        assert result_files, f"No result JSON exported.\nSTDOUT:\n{result.stdout}"
        payload = json.loads(result_files[-1].read_text(encoding="utf-8"))

        summary = payload["summary"]
        assert summary["validation"] == "passed", summary
        assert summary["queries"]["failed"] == 0, summary["queries"]
        measured_counts = {(row["id"], row["rows"]) for row in payload["queries"] if row["run_type"] == "measurement"}
        assert measured_counts == {("1", 4), ("6", 1), ("17", 1)}
        assert payload["platform"]["config"]["catalog_backend"] == "sqlite"

        databases_dir = tmp_path / "benchmark_runs" / "databases"
        sqlite_metadata_files = list(databases_dir.rglob("*.sqlite"))
        assert sqlite_metadata_files, f"Expected a .sqlite DuckLake catalog file under {databases_dir}"

        parquet_files = list(databases_dir.rglob("*.parquet"))
        assert parquet_files, f"Expected DuckLake Parquet data files under {databases_dir}"


class TestDuckLakeTpchRefreshLive:
    def setup_method(self) -> None:
        _skip_unless_extensions("ducklake")

    def test_rf1_rf2_values_path_with_expected_counts(self, tmp_path: Path) -> None:
        from benchbox.core.contracts.platform_capabilities import resolve_refresh_ingester
        from tests.integration._tpch_refresh_utils import _check_rf1_rf2_with_expected_counts, _load_sf001_base_read_csv

        adapter = DuckLakeAdapter(metadata_path=str(tmp_path / "catalog.ducklake"), data_path=str(tmp_path / "data"))
        assert DuckLakeAdapter.supports_refresh_functions is True
        assert resolve_refresh_ingester(adapter) is None

        connection = adapter.create_connection()
        try:
            _check_rf1_rf2_with_expected_counts(connection, tmp_path, _load_sf001_base_read_csv)
        finally:
            connection.close()


class TestDuckLakeWritePrimitivesLive:
    def setup_method(self) -> None:
        _skip_unless_extensions("ducklake")

    def test_write_primitives_succeed_skip_engine_specific_and_record_no_row_count_reference(
        self, tmp_path: Path
    ) -> None:
        result = run_cli_command(
            [
                "run",
                "--platform",
                "ducklake",
                "--benchmark",
                "write_primitives",
                "--scale",
                "0.01",
                "--queries",
                "insert_single_row,merge_scd_type2_basic,ddl_create_index_on_existing",
                "--non-interactive",
            ],
            cwd=tmp_path,
        )
        assert result.returncode == 0, (
            f"benchbox run failed (exit {result.returncode}).\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        )

        result_files = sorted((tmp_path / "benchmark_runs" / "results").glob("*.json"))
        assert len(result_files) == 1, result_files
        payload = json.loads(result_files[0].read_text(encoding="utf-8"))
        assert payload["summary"]["validation"] == "no_reference"
        assert payload["summary"]["queries"]["failed"] == 0
        statuses: dict[str, set[str]] = {}
        for query in payload["queries"]:
            statuses.setdefault(query["id"], set()).add(query["status"])
        assert statuses["insert_single_row"] == {"SUCCESS"}
        assert statuses["merge_scd_type2_basic"] == {"SUCCESS"}
        assert statuses["ddl_create_index_on_existing"] == {"SKIPPED"}
        assert payload["platform"]["config"]["catalog_backend"] == "duckdb"

        databases_dir = tmp_path / "benchmark_runs" / "databases"
        assert list(databases_dir.rglob("*.ducklake"))
        assert list(databases_dir.rglob("*.parquet"))


@pytest.mark.docker_integration
@pytest.mark.live_integration
@pytest.mark.live_postgresql
class TestDuckLakePostgresCatalogLive:
    def test_postgres_catalog_attach_and_query(self, tmp_path: Path) -> None:
        _skip_unless_extensions("ducklake", "postgres")
        adapter = DuckLakeAdapter(
            metadata_path=str(tmp_path / "unused-for-postgres-catalog.ducklake"),
            data_path=str(tmp_path / "data"),
            catalog="postgres",
            pg_host=os.getenv("PG_DUCKLAKE_HOST", "localhost"),
            pg_port=int(os.getenv("PG_DUCKLAKE_PORT", "5432")),
            pg_user=os.getenv("PG_DUCKLAKE_USER", "benchbox"),
            pg_password=os.getenv("PG_DUCKLAKE_PASSWORD", "benchbox"),
            pg_database=os.getenv("PG_DUCKLAKE_DATABASE", "benchbox_test"),
        )
        assert adapter.catalog == "postgres"

        attach_target = adapter._build_catalog_attach_target()
        assert attach_target.startswith("postgres:")
        assert "dbname=benchbox_test" in attach_target
        assert f"host={adapter.pg_host}" in attach_target

        skip_unless_docker_service(adapter.pg_host, adapter.pg_port, platform="DuckLake PostgreSQL catalog")

        connection = adapter.create_connection()
        table = f"ducklake_pg_smoke_{uuid.uuid4().hex[:8]}"
        try:
            connection.execute(f"DROP TABLE IF EXISTS {table}")
            connection.execute(f"CREATE TABLE {table} (id INTEGER, name VARCHAR)")
            connection.execute(f"INSERT INTO {table} VALUES (1, 'alpha'), (2, 'beta')")
            count = connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            assert count == 2
        finally:
            try:
                connection.execute(f"DROP TABLE IF EXISTS {table}")
            except Exception:
                pass
            connection.close()


@pytest.mark.live_integration
class TestDuckLakeS3DataPathLive:
    def test_s3_data_path_credential_chain_attach_and_query(self, tmp_path: Path) -> None:
        _skip_unless_extensions("ducklake", "httpfs")
        bucket = os.getenv("BENCHBOX_S3_TEST_BUCKET")
        if not bucket:
            pytest.skip("Requires BENCHBOX_S3_TEST_BUCKET for DuckLake S3 DATA_PATH tests")
        get_env_or_skip("AWS_ACCESS_KEY_ID", "DuckLake S3")
        get_env_or_skip("AWS_SECRET_ACCESS_KEY", "DuckLake S3")

        run_id = uuid.uuid4().hex[:8]
        data_path = f"s3://{bucket}/benchbox_ducklake_test/{run_id}"

        adapter = DuckLakeAdapter(
            metadata_path=str(tmp_path / "catalog.ducklake"),
            data_path=data_path,
        )
        assert adapter._data_path_is_cloud is True

        connection = adapter.create_connection()
        table = f"ducklake_s3_smoke_{run_id}"
        try:
            connection.execute(f"CREATE TABLE {table} (id INTEGER, name VARCHAR)")
            connection.execute(f"INSERT INTO {table} VALUES (1, 'alpha'), (2, 'beta')")
            count = connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            assert count == 2
        finally:
            try:
                connection.execute(f"DROP TABLE IF EXISTS {table}")
            except Exception:
                pass
            connection.close()
