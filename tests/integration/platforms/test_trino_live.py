# Copyright 2026 Joe Harris / BenchBox Project
# Licensed under the MIT License. See LICENSE file in the project root for details.


import os
from pathlib import Path
from uuid import uuid4

import pytest

from benchbox.core.tpcdi.appendix import load_appendix_sql
from benchbox.core.tpcdi.schema import TPCDISchemaManager
from benchbox.platforms.trino import TrinoAdapter
from benchbox.utils.dialect_utils import union_branches

from .common import SmokeBenchmark
from .conftest import skip_unless_docker_service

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


@pytest.fixture
def tpcdi_cursor(trino_adapter):
    connection = trino_adapter.create_connection()
    schema_name = f"tpcdi_appendix_{uuid4().hex}"
    schema = TPCDISchemaManager()
    cursor = connection.cursor()

    def execute(sql: str) -> None:
        cursor.execute(sql).fetchall()

    try:
        execute(f"CREATE SCHEMA memory.{schema_name}")
        try:
            execute(f"USE memory.{schema_name}")
            schema.create_schema(connection, "trino", execute=execute)
            yield cursor
        finally:
            execute(f"DROP SCHEMA memory.{schema_name} CASCADE")
    finally:
        trino_adapter.close_connection(connection)


class TestLiveTrinoTPCDIAppendix:
    def test_audit_reports_market_history_date_window(self, tpcdi_cursor):
        cursor = tpcdi_cursor
        cursor.execute("""
            INSERT INTO Audit (DataSet, BatchID, Date, Attribute, Value) VALUES
                ('Batch', 1, DATE '2024-01-02', 'FirstDay', NULL),
                ('Batch', 1, DATE '2024-01-04', 'LastDay', NULL),
                ('Batch', 2, DATE '2024-01-04', 'FirstDay', NULL),
                ('Batch', 2, DATE '2024-01-06', 'LastDay', NULL),
                ('DimBroker', NULL, NULL, 'HR_BROKERS', 0)
        """).fetchall()
        cursor.execute("""
            INSERT INTO DimDate VALUES
                (1, DATE '2024-01-01', 'Jan 1', 2024, '2024', 1, 'Q1', 1, 'Jan', 1, 'Week 1',
                 1, 'Monday', 2024, 'FY 2024', 1, 'FQ1', false)
        """).fetchall()
        cursor.execute("""
            INSERT INTO FactMarketHistory VALUES
                (1, 1, 1, NULL, 1, 10, 1, 5, 1, 7, 8, 6, 100, 1),
                (2, 1, 1, NULL, 1, 10, 1, 5, 1, 7, 8, 6, 100, 2)
        """).fetchall()

        (statement,) = load_appendix_sql("audit", "trino").statements()
        branches = union_branches(statement, "trino")
        assert len(branches) == 130

        verdicts = {}
        for branch in branches:
            for test, batch, result, _ in cursor.execute(branch.sql).fetchall():
                if test in ("FactMarketHistory SK_DateID", "DimBroker row count"):
                    verdicts[test, batch] = result

        assert verdicts == {
            ("FactMarketHistory SK_DateID", 1): "OK",
            ("FactMarketHistory SK_DateID", 2): "Bad Date",
            ("DimBroker row count", None): "OK",
        }

    @pytest.mark.parametrize(
        ("appendix", "message_type", "joined"),
        [
            ("validation", "Validation", True),
            ("visibility_1", "Visibility_1", True),
            ("visibility_2", "Visibility_2", False),
        ],
        ids=["validation", "visibility_1", "visibility_2"],
    )
    def test_reporting_scripts_persist_typed_row_counts(self, tpcdi_cursor, appendix, message_type, joined):
        cursor = tpcdi_cursor
        cursor.execute("""
            INSERT INTO DImessages VALUES
                (TIMESTAMP '2024-01-01 00:00:00', 2, 'Seed', 'Start', 'Status', NULL)
        """).fetchall()
        cursor.execute("INSERT INTO StatusType VALUES ('ACTV', 'Active')").fetchall()
        cursor.execute("INSERT INTO FactCashBalances VALUES (1, 1, 1, 10, 2)").fetchall()

        for statement in load_appendix_sql(appendix, "trino").statements():
            cursor.execute(statement).fetchall()

        rows = cursor.execute(
            "SELECT BatchID, MessageSource, MessageText, MessageData FROM DImessages "
            "WHERE MessageType = ? AND MessageSource IN ('DimAccount', 'FactCashBalances', 'StatusType')",
            [message_type],
        ).fetchall()
        expected = [
            (2, "DimAccount", "Row count", "0"),
            (2, "FactCashBalances", "Row count", "1"),
            (2, "StatusType", "Row count", "1"),
        ]
        if joined:
            expected.append((2, "FactCashBalances", "Row count joined", "0"))
        assert sorted(map(tuple, rows)) == sorted(expected)
        if appendix == "validation":
            rows = cursor.execute(
                "SELECT BatchID, MessageSource, MessageText, MessageData FROM DImessages WHERE MessageType = 'PCR'"
            ).fetchall()
            assert rows == [[2, "Phase Complete Record", "Batch Complete", None]]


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
            "1,BUILDING,MAIL,Brand#45\n2,AUTOMOBILE,SHIP,Brand#12\n3,BUILDING,TRUCK,Brand#23\n",
            encoding="utf-8",
        )
        columns = "id INT, segment CHAR(10), shipmode CHAR(10), brand CHAR(10)"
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

            cursor.execute("SELECT segment FROM memory.default.trino_char_tbl WHERE id = 1")
            assert cursor.fetchone()[0].rstrip() == "BUILDING"
        finally:
            cursor.execute("DROP TABLE IF EXISTS memory.default.trino_char_tbl")
            adapter.close_connection(connection)
