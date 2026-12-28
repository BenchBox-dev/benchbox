# Copyright 2026 Joe Harris / BenchBox Project
# Licensed under the MIT License. See LICENSE file in the project root for details.


import os
import uuid
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
import trino

from benchbox.platforms.trino import TrinoAdapter
from tests.utilities.tuning_life_cycle import assert_tuning_life_cycle

from .common import SmokeBenchmark, connect_managing_database, create_one_row_table, fetch_rows
from .conftest import skip_unless_docker_service
from .open_table_parity import assert_insert_values, assert_open_tables_match_delimited

pytestmark = [
    pytest.mark.integration,
    pytest.mark.docker_integration,
    pytest.mark.live_integration,
    pytest.mark.live_trino,
]


@pytest.fixture
def trino_adapter():
    port = int(os.getenv("TRINO_HOST_PORT", "18080"))
    skip_unless_docker_service("localhost", port, platform="Trino")
    adapter = TrinoAdapter(
        host="localhost",
        port=port,
        user="benchbox",
        catalog="memory",
        schema="default",
    )
    adapter.skip_database_management = True
    yield adapter


class TestLiveTrinoConnection:
    def test_connection(self, trino_adapter):

        connection = trino_adapter.create_connection()
        try:
            assert hasattr(connection, "cursor")
        finally:
            trino_adapter.close_connection(connection)

    def test_platform_info(self, trino_adapter):

        info = trino_adapter.get_platform_info()
        assert info is not None
        assert info["platform_type"] == "trino"


class TestLiveTrinoQueryExecution:
    def test_create_schema(self, trino_adapter):

        connection = trino_adapter.create_connection()
        try:
            trino_adapter.execute_query(
                connection,
                "CREATE SCHEMA IF NOT EXISTS memory.benchbox_test",
                query_id="Q0",
                benchmark_type="tpch",
            )
            result = trino_adapter.execute_query(
                connection,
                "SHOW SCHEMAS FROM memory LIKE 'benchbox_test'",
                query_id="Q0",
                benchmark_type="tpch",
            )
            assert isinstance(result, dict)
        finally:
            trino_adapter.close_connection(connection)

    def test_execute_query(self, trino_adapter):
        connection = trino_adapter.create_connection()
        try:
            result = trino_adapter.execute_query(
                connection,
                "SELECT 1",
                query_id="Q0",
                benchmark_type="tpch",
            )
            assert isinstance(result, dict)
        finally:
            trino_adapter.close_connection(connection)


def test_tuning_records_work_on_the_memory_connector(trino_adapter):
    connection = trino_adapter.create_connection()
    try:
        trino_adapter.execute_query(connection, "DROP TABLE IF EXISTS benchbox_tuning_metadata", "life_cycle")
        assert_tuning_life_cycle(trino_adapter, connection)
    finally:
        trino_adapter.execute_query(connection, "DROP TABLE IF EXISTS benchbox_tuning_metadata", "life_cycle")
        trino_adapter.close_connection(connection)


def test_insert_preserves_char_spaces_and_parquet_column_identity(trino_adapter, tmp_path):
    assert_insert_values(trino_adapter, tmp_path)


@pytest.mark.timeout(900)
def test_delta_and_iceberg_folders_load_like_delimited_tpch(trino_adapter, tmp_path):
    assert_open_tables_match_delimited(trino_adapter, tmp_path)


class TestLiveTrinoBulkLoad:
    def test_bulk_load_external_table(self, trino_adapter, tmp_path):
        data_root = Path(os.getenv("BENCHBOX_DATA_DIR", str(tmp_path)))
        test_dir = data_root / "trino_bulk_test"
        test_dir.mkdir(parents=True, exist_ok=True)
        csv_file = test_dir / "trino_smoke_tbl.csv"
        csv_file.write_text("1,alpha\n2,beta\n", encoding="utf-8")

        benchmark = SmokeBenchmark(
            name="SmokeBenchmark",
            create_sql="CREATE TABLE trino_smoke_tbl (id INT, value VARCHAR)",
            tables={"trino_smoke_tbl": csv_file},
        )

        adapter = TrinoAdapter(
            host=trino_adapter.host,
            port=trino_adapter.port,
            user=trino_adapter.username,
            catalog="memory",
            schema="default",
            source_catalog="hive",
        )
        adapter.skip_database_management = True
        connection = adapter.create_connection()
        cursor = connection.cursor()
        try:
            cursor.execute("DROP TABLE IF EXISTS memory.default.trino_smoke_tbl")
            cursor.execute("CREATE TABLE memory.default.trino_smoke_tbl (id INT, value VARCHAR)")
            stats, _, _ = adapter.load_data(benchmark, connection, test_dir)
            assert stats.get("trino_smoke_tbl") == 2
            cursor.execute("SELECT count(*) FROM memory.default.trino_smoke_tbl")
            count = cursor.fetchone()[0]
            assert count == 2
        finally:
            cursor.execute("DROP TABLE IF EXISTS memory.default.trino_smoke_tbl")
            adapter.close_connection(connection)

    def test_bulk_load_rejects_values_the_column_type_cannot_hold(self, trino_adapter, tmp_path):
        data_root = Path(os.getenv("BENCHBOX_DATA_DIR", str(tmp_path)))
        test_dir = data_root / "trino_bulk_bad_test"
        test_dir.mkdir(parents=True, exist_ok=True)
        csv_file = test_dir / "trino_bad_tbl.csv"
        csv_file.write_text("1,alpha\nnot-a-number,beta\n", encoding="utf-8")

        benchmark = SmokeBenchmark(
            name="SmokeBenchmark",
            create_sql="CREATE TABLE trino_bad_tbl (id INT, value VARCHAR(8))",
            tables={"trino_bad_tbl": csv_file},
        )
        adapter = TrinoAdapter(
            host=trino_adapter.host,
            port=trino_adapter.port,
            user=trino_adapter.username,
            catalog="memory",
            schema="default",
            source_catalog="hive",
        )
        adapter.skip_database_management = True
        connection = adapter.create_connection()
        cursor = connection.cursor()
        try:
            cursor.execute("DROP TABLE IF EXISTS memory.default.trino_bad_tbl")
            cursor.execute("CREATE TABLE memory.default.trino_bad_tbl (id INT, value VARCHAR(8))")
            stats, _, _ = adapter.load_data(benchmark, connection, test_dir)
            assert stats.get("trino_bad_tbl") == 0
            cursor.execute("SELECT count(*) FROM memory.default.trino_bad_tbl WHERE id IS NULL")
            assert cursor.fetchone()[0] == 0
        finally:
            cursor.execute("DROP TABLE IF EXISTS memory.default.trino_bad_tbl")
            adapter.close_connection(connection)

    def test_tpch_char_predicates_match_unpadded_literals(self, trino_adapter, tmp_path):
        data_root = Path(os.getenv("BENCHBOX_DATA_DIR", str(tmp_path)))
        test_dir = data_root / "trino_char_test"
        test_dir.mkdir(parents=True, exist_ok=True)
        csv_file = test_dir / "trino_char_tbl.csv"
        csv_file.write_text(
            "1,BUILDING,MAIL,Brand#45, left\n2,AUTOMOBILE,SHIP,Brand#12,   \n3,BUILDING,TRUCK,Brand#23,null\n",
            encoding="utf-8",
        )
        columns = "id INT, segment CHAR(10), shipmode CHAR(10), brand CHAR(10), note CHAR(8)"
        benchmark = SmokeBenchmark(
            name="SmokeBenchmark",
            create_sql=f"CREATE TABLE trino_char_tbl ({columns})",
            tables={"trino_char_tbl": csv_file},
        )
        adapter = TrinoAdapter(
            host=trino_adapter.host,
            port=trino_adapter.port,
            user=trino_adapter.username,
            catalog="memory",
            schema="default",
            source_catalog="hive",
        )
        adapter.skip_database_management = True
        connection = adapter.create_connection()
        cursor = connection.cursor()

        def ids(predicate: str) -> list[int]:
            cursor.execute(f"SELECT id FROM memory.default.trino_char_tbl WHERE {predicate} ORDER BY id")
            return [row[0] for row in cursor.fetchall()]

        try:
            cursor.execute("DROP TABLE IF EXISTS memory.default.trino_char_tbl")
            cursor.execute(f"CREATE TABLE memory.default.trino_char_tbl ({columns})")
            stats, _, _ = adapter.load_data(benchmark, connection, test_dir)
            assert stats.get("trino_char_tbl") == 3

            assert ids("segment = 'BUILDING'") == [1, 3]
            assert ids("shipmode IN ('MAIL', 'SHIP')") == [1, 2]
            assert ids("brand <> 'Brand#45'") == [2, 3]
            cursor.execute("SELECT rtrim(CAST(note AS VARCHAR)) FROM memory.default.trino_char_tbl ORDER BY id")
            assert [row[0] for row in cursor.fetchall()] == [" left", "", "null"]

            cursor.execute("SELECT segment FROM memory.default.trino_char_tbl WHERE id = 1")
            assert cursor.fetchone()[0].rstrip() == "BUILDING"
        finally:
            cursor.execute("DROP TABLE IF EXISTS memory.default.trino_char_tbl")
            adapter.close_connection(connection)


def _trino_port() -> int:
    port = int(os.getenv("TRINO_HOST_PORT", "18080"))
    skip_unless_docker_service("localhost", port, platform="Trino")
    return port


@pytest.mark.timeout(900)
def test_command_line_load_uses_the_generated_schema(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from click.testing import CliRunner

    from benchbox.cli.main import cli

    port = _trino_port()
    schema = "tpch_sf001_notuning_noconstraints"
    monkeypatch.setenv("HOME", str(tmp_path))
    data_root = Path(os.getenv("BENCHBOX_DATA_DIR", str(tmp_path)))
    with (
        TemporaryDirectory(dir=data_root) as output,
        closing(trino.dbapi.connect(host="localhost", port=port, user="benchbox", catalog="iceberg")) as connection,
    ):
        Path(output).chmod(0o755)
        monkeypatch.setenv("BENCHBOX_OUTPUT_DIR", output)
        assert (schema,) not in fetch_rows(connection, "SHOW SCHEMAS FROM iceberg")
        args = [
            "run",
            "--platform",
            "trino",
            "--benchmark",
            "tpch",
            "--scale",
            "0.01",
            "--phases",
            "generate,load",
            "--non-interactive",
        ]
        for option in (f"port={port}", "catalog=iceberg", "source_catalog=hive"):
            args.extend(["--platform-option", option])
        try:
            result = CliRunner().invoke(cli, args)
            assert result.exit_code == 0, result.output
            assert fetch_rows(connection, f"SELECT count(*) FROM iceberg.{schema}.orders") == [(15000,)]
        finally:
            fetch_rows(connection, f"DROP SCHEMA IF EXISTS iceberg.{schema} CASCADE")


@pytest.fixture
def shared_schema():
    schema = f"benchbox_recreate_{uuid.uuid4().hex[:12]}"
    connection = trino.dbapi.connect(host="localhost", port=_trino_port(), user="benchbox", catalog="memory")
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
        TrinoAdapter(
            host="localhost",
            port=_trino_port(),
            user="benchbox",
            catalog="memory",
            schema=schema,
            force_recreate=True,
            **options,
        )
    )


def _tables(connection, schema: str) -> set[str]:
    return {row[0] for row in fetch_rows(connection, f"SHOW TABLES FROM memory.{schema}")}


class TestLiveTrinoForcedRecreate:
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
