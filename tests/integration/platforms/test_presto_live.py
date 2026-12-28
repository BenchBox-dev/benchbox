# Copyright 2026 Joe Harris / BenchBox Project
# Licensed under the MIT License. See LICENSE file in the project root for details.


import os
import uuid
from pathlib import Path

import prestodb
import pytest

from benchbox.platforms.presto import PrestoAdapter
from tests.utilities.tuning_life_cycle import assert_tuning_life_cycle

from .common import SmokeBenchmark, connect_managing_database, create_one_row_table, fetch_rows
from .conftest import skip_unless_docker_service
from .open_table_parity import assert_insert_values, assert_open_tables_match_delimited

pytestmark = [
    pytest.mark.integration,
    pytest.mark.docker_integration,
    pytest.mark.live_integration,
    pytest.mark.live_presto,
]


@pytest.fixture
def presto_adapter():
    port = int(os.getenv("PRESTO_HOST_PORT", "18081"))
    skip_unless_docker_service("localhost", port, platform="Presto")
    adapter = PrestoAdapter(
        host="localhost",
        port=port,
        user="benchbox",
        catalog="memory",
        schema="default",
    )
    adapter.skip_database_management = True
    yield adapter


class TestLivePrestoConnection:
    def test_connection(self, presto_adapter):

        connection = presto_adapter.create_connection()
        try:
            assert connection is not None
        finally:
            presto_adapter.close_connection(connection)

    def test_platform_info(self, presto_adapter):

        info = presto_adapter.get_platform_info()
        assert info is not None
        assert info["platform_type"] == "presto"


class TestLivePrestoQueryExecution:
    def test_create_schema(self, presto_adapter):

        connection = presto_adapter.create_connection()
        try:
            presto_adapter.execute_query(
                connection,
                "CREATE SCHEMA IF NOT EXISTS memory.benchbox_test",
                query_id="Q0",
                benchmark_type="tpch",
            )
            result = presto_adapter.execute_query(
                connection,
                "SHOW SCHEMAS FROM memory LIKE 'benchbox_test'",
                query_id="Q0",
                benchmark_type="tpch",
            )
            assert result is not None
        finally:
            presto_adapter.close_connection(connection)

    def test_execute_query(self, presto_adapter):
        connection = presto_adapter.create_connection()
        try:
            result = presto_adapter.execute_query(
                connection,
                "SELECT 1",
                query_id="Q0",
                benchmark_type="tpch",
            )
            assert result is not None
        finally:
            presto_adapter.close_connection(connection)


def test_tuning_records_work_on_the_memory_connector(presto_adapter):
    connection = presto_adapter.create_connection()
    try:
        presto_adapter.execute_query(connection, "DROP TABLE IF EXISTS benchbox_tuning_metadata", "life_cycle")
        assert_tuning_life_cycle(presto_adapter, connection)
    finally:
        presto_adapter.execute_query(connection, "DROP TABLE IF EXISTS benchbox_tuning_metadata", "life_cycle")
        presto_adapter.close_connection(connection)


def test_insert_preserves_char_spaces_and_parquet_column_identity(presto_adapter, tmp_path):
    assert_insert_values(presto_adapter, tmp_path)


@pytest.mark.timeout(900)
def test_delta_and_iceberg_folders_load_like_delimited_tpch(presto_adapter, tmp_path):
    assert_open_tables_match_delimited(presto_adapter, tmp_path)


class TestLivePrestoBulkLoad:
    def test_bulk_load_external_table(self, presto_adapter, tmp_path):
        data_root = Path(os.getenv("BENCHBOX_DATA_DIR", str(tmp_path)))
        test_dir = data_root / "presto_bulk_test"
        test_dir.mkdir(parents=True, exist_ok=True)
        csv_file = test_dir / "presto_smoke_tbl.csv"
        csv_file.write_text("1,alpha\n2,beta\n", encoding="utf-8")

        benchmark = SmokeBenchmark(
            name="SmokeBenchmark",
            create_sql="CREATE TABLE presto_smoke_tbl (id INT, value VARCHAR)",
            tables={"presto_smoke_tbl": csv_file},
        )

        adapter = PrestoAdapter(
            host=presto_adapter.host,
            port=presto_adapter.port,
            user=presto_adapter.username,
            catalog="memory",
            schema="default",
            source_catalog="hive",
        )
        adapter.skip_database_management = True
        connection = adapter.create_connection()
        cursor = connection.cursor()
        try:
            cursor.execute("DROP TABLE IF EXISTS memory.default.presto_smoke_tbl")
            cursor.execute("CREATE TABLE memory.default.presto_smoke_tbl (id INT, value VARCHAR)")
            stats, _, _ = adapter.load_data(benchmark, connection, test_dir)
            assert stats.get("presto_smoke_tbl") == 2
            cursor.execute("SELECT count(*) FROM memory.default.presto_smoke_tbl")
            count = cursor.fetchone()[0]
            assert count == 2
        finally:
            cursor.execute("DROP TABLE IF EXISTS memory.default.presto_smoke_tbl")
            adapter.close_connection(connection)

    def _bulk_adapter(self, presto_adapter):
        adapter = PrestoAdapter(
            host=presto_adapter.host,
            port=presto_adapter.port,
            user=presto_adapter.username,
            catalog="memory",
            schema="default",
            source_catalog="hive",
        )
        adapter.skip_database_management = True
        return adapter

    def test_bulk_load_casts_bounded_varchar_and_keeps_nulls(self, presto_adapter, tmp_path):
        import pyarrow as pa
        import pyarrow.parquet as pq

        data_root = Path(os.getenv("BENCHBOX_DATA_DIR", str(tmp_path)))
        test_dir = data_root / "presto_varchar_test"
        test_dir.mkdir(parents=True, exist_ok=True)
        parquet_file = test_dir / "presto_varchar_tbl.parquet"
        pq.write_table(pa.table({"id": pa.array([1, 2], pa.int32()), "value": ["alpha", None]}), parquet_file)

        benchmark = SmokeBenchmark(
            name="SmokeBenchmark",
            create_sql="CREATE TABLE presto_varchar_tbl (id INT, value VARCHAR(8))",
            tables={"presto_varchar_tbl": parquet_file},
        )
        adapter = self._bulk_adapter(presto_adapter)
        connection = adapter.create_connection()
        cursor = connection.cursor()
        try:
            cursor.execute("DROP TABLE IF EXISTS memory.default.presto_varchar_tbl")
            cursor.execute("CREATE TABLE memory.default.presto_varchar_tbl (id INT, value VARCHAR(8))")
            stats, _, _ = adapter.load_data(benchmark, connection, test_dir)
            assert stats.get("presto_varchar_tbl") == 2
            cursor.execute("SELECT id, value FROM memory.default.presto_varchar_tbl ORDER BY id")
            assert [tuple(row) for row in cursor.fetchall()] == [(1, "alpha"), (2, None)]
        finally:
            cursor.execute("DROP TABLE IF EXISTS memory.default.presto_varchar_tbl")
            adapter.close_connection(connection)

    def test_bulk_load_fails_on_values_longer_than_varchar_n(self, presto_adapter, tmp_path):
        data_root = Path(os.getenv("BENCHBOX_DATA_DIR", str(tmp_path)))
        test_dir = data_root / "presto_varchar_overflow_test"
        test_dir.mkdir(parents=True, exist_ok=True)
        csv_file = test_dir / "presto_overflow_tbl.csv"
        csv_file.write_text("1,alpha\n2,much-too-long\n", encoding="utf-8")

        benchmark = SmokeBenchmark(
            name="SmokeBenchmark",
            create_sql="CREATE TABLE presto_overflow_tbl (id INT, value VARCHAR(8))",
            tables={"presto_overflow_tbl": csv_file},
        )
        adapter = self._bulk_adapter(presto_adapter)
        connection = adapter.create_connection()
        cursor = connection.cursor()
        try:
            cursor.execute("DROP TABLE IF EXISTS memory.default.presto_overflow_tbl")
            cursor.execute("CREATE TABLE memory.default.presto_overflow_tbl (id INT, value VARCHAR(8))")
            stats, _, _ = adapter.load_data(benchmark, connection, test_dir)
            assert stats.get("presto_overflow_tbl") == 0
            cursor.execute("SELECT count(*) FROM memory.default.presto_overflow_tbl")
            assert cursor.fetchone()[0] == 0
        finally:
            cursor.execute("DROP TABLE IF EXISTS memory.default.presto_overflow_tbl")
            adapter.close_connection(connection)


def _presto_port() -> int:
    port = int(os.getenv("PRESTO_HOST_PORT", "18081"))
    skip_unless_docker_service("localhost", port, platform="Presto")
    return port


@pytest.fixture
def shared_schema():
    schema = f"benchbox_recreate_{uuid.uuid4().hex[:12]}"
    connection = prestodb.dbapi.connect(host="localhost", port=_presto_port(), user="benchbox", catalog="memory")
    try:
        fetch_rows(connection, f"CREATE SCHEMA memory.{schema}")
        create_one_row_table(connection, f"memory.{schema}.lineitem")
        yield schema, connection
    finally:
        for table in ("lineitem", "payroll"):
            fetch_rows(connection, f"DROP TABLE IF EXISTS memory.{schema}.{table}")
        fetch_rows(connection, f"DROP SCHEMA IF EXISTS memory.{schema}")
        connection.close()


def _forced_run(schema: str, **options) -> None:
    connect_managing_database(
        PrestoAdapter(
            host="localhost",
            port=_presto_port(),
            user="benchbox",
            catalog="memory",
            schema=schema,
            force_recreate=True,
            **options,
        )
    )


def _tables(connection, schema: str) -> set[str]:
    return {row[0] for row in fetch_rows(connection, f"SHOW TABLES FROM memory.{schema}")}


class TestLivePrestoForcedRecreate:
    def test_unrelated_table_stops_the_run_and_nothing_changes(self, shared_schema):
        schema, connection = shared_schema
        create_one_row_table(connection, f"memory.{schema}.payroll")

        with pytest.raises(RuntimeError, match=r"do not belong to this benchmark \(payroll\)"):
            _forced_run(schema)

        assert _tables(connection, schema) == {"lineitem", "payroll"}
        for table in ("lineitem", "payroll"):
            assert fetch_rows(connection, f"SELECT id FROM memory.{schema}.{table}") == [(1,)]

    def test_drop_unrelated_tables_replaces_the_whole_schema(self, shared_schema):
        schema, connection = shared_schema
        create_one_row_table(connection, f"memory.{schema}.payroll")

        _forced_run(schema, drop_unrelated_tables=True)

        assert _tables(connection, schema) == set()

    def test_benchmark_only_schema_is_replaced_without_the_option(self, shared_schema):
        schema, connection = shared_schema

        _forced_run(schema)

        assert _tables(connection, schema) == set()
