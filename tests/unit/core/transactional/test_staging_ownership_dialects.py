from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any

import pytest

from benchbox.core.primitives_benchmark_utils import probe_table
from benchbox.core.transaction_primitives.benchmark import TransactionPrimitivesBenchmark
from benchbox.core.write_primitives.benchmark import WritePrimitivesBenchmark
from benchbox.platforms.athena import AthenaAdapter
from benchbox.platforms.aws.glue_adapter import AWSGlueAdapter
from benchbox.platforms.azure_synapse import AzureSynapseAdapter
from benchbox.platforms.doris import DorisAdapter, _DorisConnectionWrapper
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.platforms.fabric_warehouse import FabricWarehouseAdapter
from benchbox.platforms.firebolt import FireboltAdapter
from benchbox.platforms.redshift import RedshiftAdapter
from benchbox.platforms.singlestore import SingleStoreAdapter
from benchbox.platforms.starrocks import StarRocksAdapter
from benchbox.platforms.starrocks.setup import _StarRocksConnectionWrapper

pytestmark = [pytest.mark.unit, pytest.mark.medium]

_BENCHMARKS = [TransactionPrimitivesBenchmark, WritePrimitivesBenchmark]


class _SparkConnection:
    def __init__(self, spark: Any) -> None:
        self.spark = spark

    def execute(self, sql: str) -> Any:
        frame = self.spark.sql(sql)
        return SimpleNamespace(platform_result=None, fetchall=lambda: [tuple(row) for row in frame.collect()])


@pytest.fixture()
def spark(tmp_path, pyspark_test_environment, spark_runtime_environment):
    from pyspark.sql import SparkSession

    session = (
        SparkSession.builder.master("local[1]")
        .appName("staging-ownership")
        .config("spark.ui.enabled", "false")
        .config("spark.sql.warehouse.dir", str(tmp_path / "warehouse"))
        .getOrCreate()
    )
    session.sql("CREATE DATABASE IF NOT EXISTS staging_ownership")
    session.sql("USE staging_ownership")
    yield session
    session.sql("USE default")
    session.sql("DROP DATABASE staging_ownership CASCADE")


@pytest.mark.parametrize("benchmark_class", _BENCHMARKS)
def test_spark_records_ownership_and_refuses_a_users_staging_table(spark, benchmark_class):
    connection = _SparkConnection(spark)
    benchmark = benchmark_class(scale_factor=0.01)

    assert benchmark.record_staging_ownership(connection, "spark")
    table = benchmark._STAGING_TABLE_NAMES[0]
    spark.sql(f"CREATE TABLE {table} (note STRING) USING PARQUET")

    assert not benchmark_class(scale_factor=0.01).record_staging_ownership(connection, "spark")


@pytest.mark.parametrize("benchmark_class", _BENCHMARKS)
@pytest.mark.parametrize(
    "adapter_class",
    [AthenaAdapter, AWSGlueAdapter, AzureSynapseAdapter, FabricWarehouseAdapter, RedshiftAdapter],
)
def test_schema_creation_runs_no_ownership_sql_where_it_cannot_be_stored(adapter_class, benchmark_class, monkeypatch):
    adapter = adapter_class.__new__(adapter_class)
    adapter.dry_run_mode = False
    adapter.force_recreate = False
    monkeypatch.setattr(adapter, "database", "warehouse", raising=False)
    claimed: list[Any] = []

    def execute_query(*_: Any, **__: Any) -> None:
        raise AssertionError("the ownership check ran a query")

    monkeypatch.setattr(adapter, "execute_query", execute_query)
    monkeypatch.setattr(adapter, "claim_database_for_schema", lambda *args, **_: claimed.append(args))
    benchmark = benchmark_class(scale_factor=0.01)

    adapter._staging_ownership_claim(benchmark, object())
    adapter._record_primitive_table_created(benchmark, object(), benchmark._STAGING_TABLE_NAMES[0])

    assert bool(claimed) is not adapter.schema_is_namespace_only


def test_firebolt_looks_for_staging_tables_without_to_regclass():
    statements: list[str] = []

    class Connection:
        platform_adapter = SimpleNamespace(has_to_regclass=FireboltAdapter.has_to_regclass)

        def execute(self, sql: str) -> Any:
            statements.append(sql)
            raise RuntimeError('relation "txn_orders" does not exist')

    assert not probe_table(Connection(), "txn_orders", "postgres")
    assert statements == ['SELECT 1 FROM "txn_orders" LIMIT 0']


class _TsqlConnection:
    def __init__(self) -> None:
        self.tables: set[str] = set()
        self.statements: list[str] = []

    def execute(self, sql: str) -> Any:
        self.statements.append(sql)
        if re.search(r"\bLIMIT\b|IF NOT EXISTS", sql):
            raise RuntimeError(f"Incorrect syntax near a keyword in: {sql}")
        if match := re.match(r'CREATE TABLE "(\w+)"', sql):
            self.tables.add(match[1])
        elif (match := re.search(r'FROM "(\w+)"', sql)) and match[1] not in self.tables:
            raise RuntimeError(f"Invalid object name '{match[1]}'.")
        return SimpleNamespace(platform_result=None, fetchall=list)


@pytest.mark.parametrize("benchmark_class", _BENCHMARKS)
def test_tsql_records_ownership_without_limit_or_if_not_exists(benchmark_class):
    connection = _TsqlConnection()

    for _ in range(2):
        assert benchmark_class(scale_factor=0.01).record_staging_ownership(connection, "tsql")

    assert sum(sql.startswith("CREATE TABLE") for sql in connection.statements) == 1


@pytest.mark.parametrize("benchmark_class", _BENCHMARKS)
@pytest.mark.parametrize(
    ("adapter", "wrap", "expected"),
    [
        (
            DorisAdapter(host="localhost", replication_num=2),
            lambda raw, adapter: _DorisConnectionWrapper(raw, ddl_optimizer=adapter._translate_create_table),
            "'replication_num'='2'",
        ),
        (
            StarRocksAdapter(host="localhost"),
            lambda raw, adapter: _StarRocksConnectionWrapper(raw, ddl_optimizer=adapter._translate_schema_statement),
            "DISTRIBUTED BY HASH",
        ),
    ],
    ids=["doris", "starrocks"],
)
def test_manifest_table_gets_the_layout_the_connection_adds(adapter, wrap, expected, benchmark_class, monkeypatch):
    statements: list[str] = []

    class Cursor:
        description = None
        rowcount = 0

        def execute(self, sql: str, _params: Any = None) -> None:
            statements.append(sql)

        def fetchall(self) -> list[tuple[Any, ...]]:
            return []

        def close(self) -> None:
            pass

    monkeypatch.setattr(adapter, "claim_database_for_schema", lambda *_, **__: None)
    benchmark = benchmark_class(scale_factor=0.01)
    monkeypatch.setattr(benchmark, "_present_staging_tables", lambda _connection: [])
    connection = wrap(SimpleNamespace(cursor=Cursor, commit=lambda: None, rollback=lambda: None), adapter)

    adapter._staging_ownership_claim(benchmark, connection)

    created = [sql for sql in statements if sql.startswith("CREATE TABLE")]
    assert len(created) == 1
    assert "staging_manifest" in created[0]
    assert expected in created[0]


@pytest.mark.parametrize("benchmark_class", _BENCHMARKS)
def test_schema_creation_reads_ownership_through_the_adapter(benchmark_class, monkeypatch):
    adapter = DuckDBAdapter(database_path=":memory:")
    connection = adapter.create_connection()

    class ListClient:
        def execute(self, sql: str) -> list[tuple[Any, ...]]:
            return connection.execute(sql).fetchall()

    client = ListClient()
    calls: list[str] = []

    def execute_query(target: Any, sql: str, query_id: str, **_: Any) -> dict[str, Any]:
        calls.append(sql)
        rows = target.execute(sql)
        return {"query_id": query_id, "status": "SUCCESS", "rows_returned": len(rows), "results": rows}

    monkeypatch.setattr(adapter, "execute_query", execute_query)
    monkeypatch.setattr(adapter, "claim_database_for_schema", lambda *_, **__: None)

    for _ in range(2):
        adapter._staging_ownership_claim(benchmark_class(scale_factor=0.01), client)

    assert any("staging_manifest" in sql for sql in calls)
