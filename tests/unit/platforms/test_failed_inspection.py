from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import duckdb
import pytest

from benchbox.clickbench import ClickBench
from benchbox.core.results.loader import reconstruct_benchmark_results
from benchbox.core.results.schema import build_result_payload
from benchbox.core.runner.runner import _collect_reused_table_stats
from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tuning.metadata import TuningMetadataManager
from benchbox.platforms.azure_synapse import AzureSynapseAdapter
from benchbox.platforms.base.models import DatabaseValidationResult
from benchbox.platforms.base.validation import DatabaseValidator, RowCountValidator, SchemaValidator
from benchbox.platforms.bigquery import BigQueryAdapter
from benchbox.platforms.databend.adapter import DatabendAdapter
from benchbox.platforms.databricks.adapter import DatabricksAdapter
from benchbox.platforms.doris import DorisAdapter
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.platforms.fabric_warehouse import FabricWarehouseAdapter
from benchbox.platforms.influxdb.adapter import InfluxDBAdapter
from benchbox.platforms.postgresql import PostgreSQLAdapter
from benchbox.platforms.questdb import QuestDBAdapter
from benchbox.platforms.redshift import RedshiftAdapter
from benchbox.platforms.singlestore import SingleStoreAdapter
from benchbox.platforms.snowflake import SnowflakeAdapter
from benchbox.platforms.sqlite import SQLiteAdapter
from benchbox.platforms.starrocks.adapter import StarRocksAdapter
from benchbox.platforms.timescaledb import TimescaleDBAdapter
from benchbox.tpch import TPCH
from benchbox.transaction_primitives import TransactionPrimitives
from benchbox.write_primitives import WritePrimitives
from tests.unit.platforms.test_no_implicit_database_drop import _Server
from tests.unit.platforms.test_server_database_marker import _ServerAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

SCHEMA = {"orders": {}, "lineitem": {}}
WITH_SCHEMA = SimpleNamespace(get_schema=lambda: SCHEMA, scale_factor=1.0)
WITHOUT_SCHEMA = SimpleNamespace(scale_factor=1.0)


class _FoldingServer(_Server):
    def fetchone(self) -> tuple | None:
        return (5,) if self.statements[-1].startswith("SELECT COUNT(*) FROM") else super().fetchone()

    def fetchall(self) -> list[tuple]:
        if "FROM sys.objects" in self.statements[-1]:
            return []
        if "FROM INFORMATION_SCHEMA.TABLES" in self.statements[-1]:
            return [(name,) for name in self.public]
        return super().fetchall()


def _redshift(monkeypatch: pytest.MonkeyPatch, server: _Server) -> Any:
    monkeypatch.setattr("benchbox.platforms.redshift.redshift_connector", MagicMock())
    monkeypatch.setattr("benchbox.platforms.redshift.get_dependency_group_packages", lambda platform: [])
    adapter = RedshiftAdapter(
        host="c.x.us-east-1.redshift.amazonaws.com", username="u", password="p", database="analytics"
    )
    monkeypatch.setattr(adapter, "_resolve_connect_timeout", lambda: 10)
    monkeypatch.setattr(adapter, "_connect_with_driver", lambda *a, **k: server)
    monkeypatch.setattr(adapter, "_create_admin_connection", lambda *a, **k: server)
    return adapter


def _postgresql(monkeypatch: pytest.MonkeyPatch, server: _Server) -> Any:
    monkeypatch.setattr("benchbox.platforms.postgresql.psycopg", MagicMock())
    adapter = PostgreSQLAdapter(database="analytics")
    monkeypatch.setattr(adapter, "check_database_exists", lambda **_: True)
    monkeypatch.setattr(adapter, "_create_direct_connection", lambda **_: server, raising=False)
    return adapter


def _synapse(monkeypatch: pytest.MonkeyPatch, server: _Server) -> Any:
    monkeypatch.setattr("benchbox.platforms.azure_synapse.pyodbc", MagicMock())
    monkeypatch.setattr("benchbox.platforms.azure_synapse.check_platform_dependencies", lambda *a, **k: (True, []))
    adapter = AzureSynapseAdapter(server="s.sql.azuresynapse.net", username="u", password="p", database="analytics")
    monkeypatch.setattr(adapter, "check_database_exists", lambda **_: True)
    monkeypatch.setattr(adapter, "_create_direct_connection", lambda **_: server, raising=False)
    return adapter


@pytest.mark.parametrize("loaded", [WITH_SCHEMA, WITHOUT_SCHEMA], ids=["schema", "no-schema"])
@pytest.mark.parametrize(
    ("make_adapter", "listing"),
    [
        (_redshift, "information_schema.tables"),
        (_postgresql, "information_schema.tables"),
        (_synapse, "INFORMATION_SCHEMA.TABLES"),
    ],
    ids=["redshift", "postgresql", "synapse"],
)
def test_a_denied_table_listing_stops_names_the_cause_and_drops_nothing(monkeypatch, make_adapter, listing, loaded):
    server = _FoldingServer(public=list(SCHEMA), deny=listing)
    adapter = make_adapter(monkeypatch, server)
    adapter.benchmark_instance = loaded

    with pytest.raises(RuntimeError, match="Could not check existing database 'analytics': denied"):
        adapter.handle_existing_database()

    assert adapter.database_was_reused is False
    assert server.dropped == []


@pytest.mark.parametrize("cls", [AzureSynapseAdapter, FabricWarehouseAdapter])
def test_sql_server_platforms_count_rows_in_the_configured_schema(cls: type) -> None:
    adapter = object.__new__(cls)
    adapter.schema = "bench"
    cursor = MagicMock()
    cursor.fetchone.side_effect = lambda: (3,) if "[bench].[orders]" in cursor.execute.call_args.args[0] else (7,)

    assert adapter.get_table_row_count(SimpleNamespace(cursor=lambda: cursor), "orders") == 3


class _SchemaSession:
    def __init__(self) -> None:
        self.rows = {"public": 7, "sales": 3}
        self.committed = self.path = "public"
        self.result: tuple[int] | None = None

    def cursor(self) -> _SchemaSession:
        return self

    def execute(self, sql: str) -> None:
        if sql.startswith("SET search_path TO "):
            self.path = sql.split('"')[1]
        elif "COUNT(*)" in sql:
            self.result = (self.rows[self.path],)

    def fetchone(self) -> tuple[int] | None:
        return self.result

    def commit(self) -> None:
        self.committed = self.path

    def rollback(self) -> None:
        self.path = self.committed

    def close(self) -> None:
        pass


def test_redshift_validates_row_counts_in_the_configured_schema_even_after_a_rollback(monkeypatch):
    adapter = _redshift(monkeypatch, _SchemaSession())
    adapter.schema = "sales"

    connection = adapter._create_direct_connection(database="analytics")
    connection.rollback()

    assert adapter.get_table_row_count(connection, "orders") == 3


class _AbortingSession:
    def __init__(self) -> None:
        self.aborted = False

    def cursor(self) -> _AbortingSession:
        return self

    def execute(self, sql: str) -> None:
        if self.aborted:
            raise RuntimeError("current transaction is aborted")
        if "secret" in sql:
            self.aborted = True
            raise RuntimeError("permission denied for table secret")

    def fetchone(self) -> tuple[int]:
        return (3,)

    def rollback(self) -> None:
        self.aborted = False

    def close(self) -> None:
        pass


def test_a_denied_postgresql_count_does_not_make_the_next_table_unknown() -> None:
    adapter = PostgreSQLAdapter(host="localhost", username="u")
    session = _AbortingSession()

    with pytest.raises(RuntimeError, match="permission denied for table secret"):
        adapter.get_table_row_count(session, "secret")

    assert adapter.get_table_row_count(session, "orders") == 3


def test_a_denied_row_count_stops_and_drops_nothing(monkeypatch):
    server = _FoldingServer(public=list(SCHEMA), deny="COUNT(*) FROM lineitem")
    adapter = _redshift(monkeypatch, server)
    adapter.benchmark_instance = WITH_SCHEMA
    adapter.scale_factor = 1.0

    with pytest.raises(RuntimeError, match=r"Could not count the rows in table \w+: denied"):
        adapter.create_connection()

    assert server.dropped == []


def test_a_denied_object_kind_listing_stops_the_replacement_of_an_incomplete_database(monkeypatch):
    server = _FoldingServer(public=list(SCHEMA)[:1], deny="sys.external_tables")
    adapter = _synapse(monkeypatch, server)
    adapter.benchmark_instance = WITH_SCHEMA

    with pytest.raises(RuntimeError, match="Could not check existing database 'analytics': .*denied"):
        adapter.handle_existing_database()

    assert adapter.database_was_reused is False
    assert server.dropped == []


def test_a_failed_row_count_is_unknown_in_the_saved_result_and_a_real_zero_stays_zero(tmp_path: Path):
    benchmark = ClickBench(scale_factor=0.01, output_dir=tmp_path)
    benchmark.get_schema = lambda: {"hits": {}, "gone": {}}
    adapter = SQLiteAdapter(database_path=":memory:")
    adapter.benchmark_instance = benchmark
    adapter.database_was_reused = True
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute("CREATE TABLE hits (v TEXT)")
        schema_time, schema_phase, loading_time, table_stats, loading_phase, saved = (
            adapter._setup_reused_database_phases(benchmark, connection)
        )
        validation = adapter._create_enhanced_validation_phase(benchmark, connection, table_stats)
        adapter._run_start_resources = {"available": True, "cpu": {"load_average": (9.0, 8.0, 7.0)}}
        result = adapter._create_failed_benchmark_result(
            benchmark, validation, table_stats, loading_time, schema_phase, loading_phase, None, None, saved, None
        )
        runner_stats = _collect_reused_table_stats(adapter, benchmark, connection)

    assert table_stats == runner_stats == {"hits": 0, "gone": None}
    assert loading_phase.per_table_stats["gone"].rows is None
    assert loading_phase.total_rows_loaded is None
    assert validation.row_count_validation == "FAILED"
    assert validation.validation_details["uncounted_tables"] == ["gone"]
    payload = build_result_payload(result)
    assert payload["tables"] == {"gone": {}, "hits": {"rows": 0}}
    assert payload["environment"]["host_load"]["start"]["load_average"] == [9.0, 8.0, 7.0]
    assert "rows_loaded" not in payload["summary"].get("data", {})


def test_a_file_database_is_still_reused(tmp_path: Path):
    database = tmp_path / "bench.duckdb"

    def open_database() -> tuple[DuckDBAdapter, Any]:
        adapter = DuckDBAdapter(database_path=str(database))
        adapter.benchmark_instance = WITH_SCHEMA
        adapter.scale_factor = 1.0
        return adapter, adapter.create_connection()

    adapter, connection = open_database()
    adapter.write_database_marker(connection)
    for table in SCHEMA:
        connection.execute(f"CREATE TABLE {table} AS SELECT 1 AS id")
    adapter.close_connection(connection)

    reopened, connection = open_database()
    with closing(connection):
        assert reopened.database_was_reused is True


def test_a_server_database_is_still_reused(tmp_path: Path):
    storage = tmp_path / "server"
    with closing(sqlite3.connect(storage)) as connection:
        for table in SCHEMA:
            connection.execute(f"CREATE TABLE {table} AS SELECT 1 AS id")
        connection.commit()
    adapter = _ServerAdapter(storage)
    adapter.benchmark_instance = WITH_SCHEMA

    adapter.create_connection().close()

    assert adapter.database_was_reused is True
    assert adapter.drop_calls == []


def test_a_failed_databend_count_is_not_zero(monkeypatch):
    adapter = DatabendAdapter.__new__(DatabendAdapter)
    adapter.logger = logging.getLogger(__name__)
    monkeypatch.setattr(adapter, "fetch_rows", MagicMock(side_effect=TimeoutError("count timed out")))

    with pytest.raises(TimeoutError, match="count timed out"):
        adapter.get_table_row_count(object(), "lineitem")

    adapter.fetch_rows.side_effect = None
    adapter.fetch_rows.return_value = []
    with pytest.raises(RuntimeError, match="returned no rows"):
        adapter.get_table_row_count(object(), "lineitem")

    adapter.fetch_rows.return_value = [(0,)]
    assert adapter.get_table_row_count(object(), "lineitem") == 0


def test_a_failed_questdb_table_check_stops_instead_of_reloading(monkeypatch):
    driver = MagicMock()
    driver.Error = ConnectionError
    monkeypatch.setattr("benchbox.platforms.questdb.psycopg", driver)
    adapter = QuestDBAdapter.__new__(QuestDBAdapter)
    adapter.logger = logging.getLogger(__name__)
    adapter.force_recreate = False
    monkeypatch.setattr(adapter, "_open_connection", MagicMock(side_effect=TimeoutError("probe timed out")))

    with pytest.raises(RuntimeError, match="Could not check existing tables: probe timed out"):
        adapter.check_benchmark_tables_exist()


@pytest.mark.parametrize("force_recreate", [False, True])
def test_a_failed_existence_check_stops_with_or_without_force(force_recreate):
    adapter = BigQueryAdapter.__new__(BigQueryAdapter)
    adapter.force_recreate = force_recreate
    adapter.drop_unrelated_tables = False
    adapter.dataset_id = "bench"
    adapter.manual_drop_hint = None
    adapter._create_admin_client = MagicMock(side_effect=PermissionError("list denied"))

    with pytest.raises(RuntimeError, match="Could not check whether database .* exists: list denied"):
        adapter.check_server_database_exists()


@pytest.mark.parametrize(("listed", "exists"), [([], False), (["bench"], True)])
def test_an_answered_existence_check_still_says_whether_the_database_is_there(listed, exists):
    adapter = BigQueryAdapter.__new__(BigQueryAdapter)
    adapter.dataset_id = "bench"
    client = MagicMock()
    client.list_datasets.return_value = [SimpleNamespace(dataset_id=name) for name in listed]
    adapter._create_admin_client = lambda **_: client

    assert adapter.check_server_database_exists() is exists


class _SnowflakeMissing(Exception):
    errno = 2043


@pytest.mark.parametrize(
    ("databases", "use_error", "exists"),
    [
        ([("", "BENCH")], None, True),
        ([], _SnowflakeMissing("Object does not exist"), False),
    ],
    ids=["present", "missing"],
)
def test_snowflake_answers_whether_the_database_is_there(monkeypatch, databases, use_error, exists):
    cursor = MagicMock()
    cursor.fetchall.return_value = databases
    cursor.execute.side_effect = lambda sql: _raise(use_error) if sql.startswith("USE DATABASE") else None
    adapter = SnowflakeAdapter.__new__(SnowflakeAdapter)
    adapter.database, adapter.schema = "BENCH", "PUBLIC"
    monkeypatch.setattr(adapter, "_create_admin_connection", lambda **_: MagicMock(cursor=lambda: cursor))
    monkeypatch.setattr(adapter, "_database_object_name", lambda name, kind: name)

    assert adapter.check_server_database_exists() is exists


def _raise(error: Exception | None) -> None:
    if error is not None:
        raise error


def test_snowflake_stops_when_the_schema_of_an_unlisted_database_cannot_be_checked(monkeypatch):
    cursor = MagicMock()
    cursor.fetchall.return_value = []
    cursor.execute.side_effect = lambda sql: _raise(
        TimeoutError("timed out") if sql.startswith("SHOW SCHEMAS") else None
    )
    adapter = SnowflakeAdapter.__new__(SnowflakeAdapter)
    adapter.database, adapter.schema, adapter.force_recreate = "BENCH", "PUBLIC", False
    monkeypatch.setattr(adapter, "_create_admin_connection", lambda **_: MagicMock(cursor=lambda: cursor))
    monkeypatch.setattr(adapter, "_database_object_name", lambda name, kind: name)

    with pytest.raises(RuntimeError, match="Could not check whether database 'BENCH' exists: timed out"):
        adapter.check_server_database_exists()


class _SparkMissingTable(Exception):
    def getErrorClass(self) -> str:
        return "TABLE_OR_VIEW_NOT_FOUND"


class _SnowflakeNoSchema(Exception):
    errno = 90106


@pytest.mark.parametrize(
    "missing",
    [
        _SparkMissingTable("The table or view `benchbox_tuning_metadata` cannot be found."),
        Exception("Table not found: [TABLE_OR_VIEW_NOT_FOUND] Table or view not found: benchbox_tuning_metadata"),
        _SnowflakeNoSchema("Cannot perform SELECT. This session does not have a current schema."),
    ],
    ids=["spark-3.5", "lakesail", "snowflake-no-schema"],
)
def test_a_missing_tuning_table_is_not_a_failed_check(missing):
    spark = SimpleNamespace(sql=MagicMock(side_effect=missing))
    adapter = SQLiteAdapter(database_path=":memory:")
    manager = TuningMetadataManager(adapter, connection=spark)

    assert manager.has_tuned_run_marker() is False
    assert manager.has_refresh_marker() is False


DENIALS = {
    "bigquery": "403 Access Denied: Table p:d.benchbox_tuning_metadata: User does not have permission to query table "
    "p:d.benchbox_tuning_metadata, or perhaps it does not exist.",
    "snowflake": "002003 (42S02): SQL compilation error: Object 'BENCHBOX_TUNING_METADATA' does not exist or not "
    "authorized.",
}


def _manager_over(message: str, listing: Any) -> TuningMetadataManager:
    adapter = SQLiteAdapter(database_path=":memory:")
    adapter._get_existing_tables = listing
    connection = SimpleNamespace(sql=MagicMock(side_effect=RuntimeError(message)))
    return TuningMetadataManager(adapter, connection=connection)


@pytest.mark.parametrize("probe", ["has_tuned_run_marker", "has_refresh_marker"])
@pytest.mark.parametrize("platform", DENIALS)
def test_a_denial_worded_like_a_missing_table_stops_when_the_table_is_listed(platform, probe):
    manager = _manager_over(DENIALS[platform], lambda _: ["orders", "benchbox_tuning_metadata"])

    with pytest.raises(RuntimeError, match="does not exist"):
        getattr(manager, probe)()


@pytest.mark.parametrize("probe", ["has_tuned_run_marker", "has_refresh_marker"])
@pytest.mark.parametrize("platform", DENIALS)
def test_an_empty_database_with_the_same_wording_has_no_records(platform, probe):
    manager = _manager_over(DENIALS[platform], lambda _: [])

    assert getattr(manager, probe)() is False


@pytest.mark.parametrize("platform", DENIALS)
def test_a_denial_stops_when_the_listing_fails_too(platform):
    manager = _manager_over(DENIALS[platform], MagicMock(side_effect=PermissionError("listing denied")))

    with pytest.raises(RuntimeError, match="does not exist"):
        manager.has_tuned_run_marker()


PLAIN_DENIALS = {
    "redshift": "permission denied for relation benchbox_tuning_metadata",
    "starrocks": "Access denied; you need (at least one of) the SELECT privilege(s) on TABLE "
    "benchbox_tuning_metadata for this operation",
    "synapse": "The SELECT permission was denied on the object 'benchbox_tuning_metadata', database 'd', schema 'dbo'.",
    "trino": "Access Denied: Cannot select from table hive.bench.benchbox_tuning_metadata",
}


@pytest.mark.parametrize("platform", PLAIN_DENIALS)
def test_a_plain_denial_is_a_failed_check_whatever_the_listing_says(platform):
    manager = _manager_over(PLAIN_DENIALS[platform], lambda _: [])

    with pytest.raises(RuntimeError, match="(?i)denied"):
        manager.has_tuned_run_marker()


def test_a_schema_qualified_records_table_is_found_by_its_bare_name_in_the_listing():
    manager = _manager_over(
        "Table hive.bench.benchbox_tuning_metadata does not exist or not authorized",
        lambda _: ["benchbox_tuning_metadata"],
    )
    manager._metadata_table_name = "hive.bench.benchbox_tuning_metadata"

    with pytest.raises(RuntimeError, match="does not exist"):
        manager.has_tuned_run_marker()


@pytest.mark.parametrize("partial", [True, False])
def test_tigerdata_does_not_reuse_excess_orders(monkeypatch, tmp_path, partial):
    from benchbox import TPCH

    tables = {"orders": [1] * 15_001}
    if not partial:
        tables["customer"] = [1] * 1_500
    adapter = _timescale_cloud(monkeypatch, _CloudTables(tables))
    adapter.benchmark_instance = TPCH(scale_factor=0.01, output_dir=tmp_path)
    with pytest.raises(RuntimeError, match=r"orders \(15,001 rows, at most 15,000 expected"):
        adapter.check_benchmark_tables_exist()
    assert len(tables["orders"]) == 15_001


class _CloudTables:
    def __init__(self, tables: dict[str, list[int]], error: Exception | None = None):
        self.tables, self.error, self.row = tables, error, None

    def cursor(self) -> Any:
        return self

    def __enter__(self) -> Any:
        return self

    def __exit__(self, *exc: object) -> None:
        pass

    def execute(self, sql: str) -> None:
        _raise(self.error)
        rows = self.tables[sql.replace('"', "").removesuffix(" LIMIT 1").split("FROM ")[1].split(".")[-1]]
        if sql.startswith("SELECT COUNT(*)"):
            self.row = (len(rows),)
        else:
            self.row = (1,) if rows else None

    def fetchone(self) -> tuple | None:
        return self.row

    def close(self) -> None:
        pass


@pytest.mark.parametrize(
    ("tables", "reused"),
    [
        ({}, False),
        ({"orders": [1]}, False),
        ({"orders": [1], "lineitem": []}, False),
        (dict.fromkeys(SCHEMA, [1]), True),
    ],
    ids=["empty-database", "partial", "empty-table", "loaded"],
)
def test_timescaledb_cloud_reuses_only_a_loaded_database(monkeypatch, tables, reused):
    adapter = _timescale_cloud(monkeypatch, _CloudTables(tables))

    adapter.handle_existing_database()

    assert adapter.database_was_reused is reused


def test_timescaledb_cloud_stops_when_its_tables_cannot_be_checked(monkeypatch):
    adapter = _timescale_cloud(monkeypatch, _CloudTables(dict.fromkeys(SCHEMA, [1]), PermissionError("denied")))

    with pytest.raises(RuntimeError, match="Could not check existing database 'analytics': denied"):
        adapter.handle_existing_database()


def _primitives_database(benchmark: Any, *, loaded_sources: bool) -> dict[str, list[int]]:
    staging = set(benchmark._impl._STAGING_TABLE_NAMES)
    sources = ("region", "nation", "customer", "supplier", "part", "partsupp", "orders", "lineitem")
    tables = {name: [1] if loaded_sources else [] for name in sources}
    tables.update(dict.fromkeys(staging, []))
    return tables


@pytest.mark.parametrize("benchmark_class", [WritePrimitives, TransactionPrimitives])
def test_timescaledb_cloud_reuses_a_loaded_primitives_database_and_passes_validation(
    tmp_path, monkeypatch, benchmark_class
):
    benchmark = benchmark_class(scale_factor=0.01, output_dir=tmp_path)
    connection = _CloudTables(_primitives_database(benchmark, loaded_sources=True))
    adapter = _timescale_cloud(monkeypatch, connection)
    adapter.benchmark_instance = benchmark

    adapter.handle_existing_database()
    assert adapter.database_was_reused is True

    table_stats = adapter._setup_reused_database_phases(benchmark, connection)[3]
    validation = adapter._create_enhanced_validation_phase(benchmark, connection, table_stats)

    assert 0 in table_stats.values()
    assert adapter._check_validation_failure(validation) is False


@pytest.mark.parametrize("benchmark_class", [WritePrimitives, TransactionPrimitives])
def test_timescaledb_cloud_does_not_reuse_an_interrupted_primitives_load(tmp_path, monkeypatch, benchmark_class):
    benchmark = benchmark_class(scale_factor=0.01, output_dir=tmp_path)
    adapter = _timescale_cloud(monkeypatch, _CloudTables(_primitives_database(benchmark, loaded_sources=False)))
    adapter.benchmark_instance = benchmark

    adapter.handle_existing_database()

    assert adapter.database_was_reused is False


def test_timescaledb_cloud_checks_the_declared_tables_before_the_data_is_resolved(monkeypatch):
    adapter = _timescale_cloud(monkeypatch, _CloudTables({}))
    adapter.benchmark_instance = SimpleNamespace(
        get_available_tables=list, get_create_tables_sql=lambda: "CREATE TABLE title (id INTEGER);"
    )

    assert adapter.check_benchmark_tables_exist() is False


def _timescale_cloud(monkeypatch: pytest.MonkeyPatch, connection: _CloudTables) -> TimescaleDBAdapter:
    monkeypatch.setattr("benchbox.platforms.postgresql.psycopg", MagicMock())
    adapter = TimescaleDBAdapter(
        _deployment_selector="cloud", host="h.tsdb.cloud.timescale.com", password="p", database="analytics"
    )
    adapter.benchmark_instance = WITH_SCHEMA
    monkeypatch.setattr(adapter, "_create_direct_connection", lambda **_: connection, raising=False)
    monkeypatch.setattr(adapter, "close_connection", lambda _: None)
    monkeypatch.setattr(adapter, "_get_existing_tables", lambda _: list(connection.tables))
    monkeypatch.setattr(adapter, "_require_unrefreshed_managed_database", lambda **_: None)
    monkeypatch.setattr(adapter, "tuning_metadata_unsupported_reason", lambda: "not stored in this test")
    return adapter


def _databricks(catalog: str, error: Exception) -> tuple[Any, Any]:
    cursor = MagicMock()
    cursor.execute.side_effect = lambda sql: _raise(error if "information_schema" in sql else None)
    cursor.fetchall.return_value = [("s", "lineitem", False)]
    adapter = DatabricksAdapter.__new__(DatabricksAdapter)
    adapter.catalog, adapter.schema = catalog, "s"
    return adapter, SimpleNamespace(cursor=lambda: cursor)


def test_databricks_stops_when_table_types_are_denied():
    adapter, connection = _databricks("main", PermissionError("[INSUFFICIENT_PERMISSIONS] information_schema.tables"))

    with pytest.raises(RuntimeError, match="lineitem.*INSUFFICIENT_PERMISSIONS"):
        adapter.relation_kinds(connection, {"lineitem"})


@pytest.mark.parametrize(
    ("catalog", "message"),
    [
        ("hive_metastore", "no such namespace"),
        ("legacy", "[TABLE_OR_VIEW_NOT_FOUND] The table or view `legacy`.`information_schema`.`tables`"),
    ],
)
def test_databricks_still_lists_tables_where_there_is_no_information_schema(catalog, message):
    adapter, connection = _databricks(catalog, RuntimeError(message))

    assert set(adapter.relation_kinds(connection, {"lineitem"})) == {"lineitem"}


def test_a_failed_tpcdi_count_keeps_the_finished_run(tmp_path, monkeypatch):
    benchmark = TPCDIBenchmark(scale_factor=0.01, output_dir=tmp_path)
    module = "benchbox.core.tpcdi.benchmark"
    monkeypatch.setattr(f"{module}.run_audit", lambda *a, **k: MagicMock())
    for name in ("export_warehouse", "staging_is_unchanged"):
        monkeypatch.setattr(f"{module}.{name}", lambda *a, **k: True)
    recorded = MagicMock()
    monkeypatch.setattr(benchmark, "record_power_phases", recorded)

    def row_count(name: str) -> int:
        if name == "gone":
            raise TimeoutError("count timed out")
        return 3

    _finish_tpcdi(benchmark, monkeypatch, row_count, ("kept", "gone"))

    assert benchmark._table_statistics == {"kept": 3, "gone": None}
    recorded.assert_called_once()


def _finish_tpcdi(benchmark: Any, monkeypatch: pytest.MonkeyPatch, row_count: Any, tables: tuple[str, ...]) -> None:
    monkeypatch.setattr("benchbox.core.tpcdi.benchmark.evaluate_validity", lambda *a, **k: MagicMock())
    now = datetime(2026, 1, 1)
    phase = SimpleNamespace(batch_id=3, completed_mono=1.0, completed_at=now)
    benchmark._measured_phases = (phase, (phase, phase, phase), MagicMock())
    benchmark._staging_manifest = object()
    runtime = MagicMock()
    runtime.profile.sql_engine = None
    benchmark.finish_power_test(
        object(),
        audit_runtime=runtime,
        export_runtime=runtime,
        audit_engine="sut",
        row_count=row_count,
        tables=tables,
    )


@pytest.mark.parametrize(("total", "saved"), [(None, None), (0, 0), (7, 7)])
def test_the_loaded_row_total_survives_a_reload(tmp_path, total, saved):
    benchmark = ClickBench(scale_factor=0.01, output_dir=tmp_path)
    result = benchmark.create_enhanced_benchmark_result(
        platform="SQLite", query_results=[], table_statistics={"hits": 0 if total == 0 else total}
    )
    result.total_rows_loaded = total

    payload = build_result_payload(result)
    reloaded = reconstruct_benchmark_results(payload)

    assert payload["summary"].get("data", {}).get("rows_loaded") == saved
    assert reloaded.total_rows_loaded == saved


class _CaseSensitiveServer:
    def __init__(self) -> None:
        self.rows: list[tuple] = []
        self.statements: list[str] = []
        self.open_cursors = 0

    def cursor(self) -> Any:
        self.open_cursors += 1
        return self

    def execute(self, sql: str) -> None:
        self.statements.append(sql)
        if sql == "SHOW TABLES":
            self.rows = [("DimAccount",)]
            return
        name = sql.split("FROM ")[1].split()[0].strip("`")
        if name != "DimAccount":
            raise LookupError(f"Unknown table '{name}'")
        self.rows = [(3,)]

    def fetchone(self) -> tuple:
        return self.rows[0]

    def fetchall(self) -> list[tuple]:
        return self.rows

    def close(self) -> None:
        self.open_cursors -= 1


@pytest.mark.parametrize("adapter_class", [DorisAdapter, StarRocksAdapter, SingleStoreAdapter])
def test_a_case_sensitive_server_lists_its_tables_only_for_a_name_it_does_not_know(adapter_class):
    adapter = adapter_class.__new__(adapter_class)
    adapter.logger = logging.getLogger(__name__)
    server = _CaseSensitiveServer()

    assert adapter.get_table_row_count(server, "DimAccount") == 3
    assert adapter._validate_data_integrity(None, server, {"DimAccount": 3})[0] == "PASSED"
    assert "SHOW TABLES" not in server.statements
    with pytest.raises(LookupError, match="missing"):
        adapter.get_table_row_count(server, "missing")
    assert server.open_cursors == 0


@pytest.mark.parametrize("adapter_class", [DorisAdapter, StarRocksAdapter, SingleStoreAdapter])
def test_a_case_sensitive_server_is_asked_for_the_table_name_it_lists(adapter_class):
    adapter = adapter_class.__new__(adapter_class)
    adapter.logger = logging.getLogger(__name__)
    adapter.scale_factor = 1.0
    adapter.benchmark_instance = SimpleNamespace()
    server = _CaseSensitiveServer()

    result = RowCountValidator(adapter, {}).validate(server, {"dimaccount"})
    status, _ = adapter._validate_data_integrity(None, server, {"dimaccount": 3})

    assert (result.check_error, result.errors, status) == (None, [], "PASSED")


def test_an_external_rerun_replaces_views_whose_files_are_gone(tmp_path: Path):
    database = tmp_path / "bench.duckdb"
    data = tmp_path / "lineitem.parquet"
    with closing(duckdb.connect(str(database))) as connection:
        connection.execute(f"COPY (SELECT 1 AS id) TO '{data}' (FORMAT parquet)")
        connection.execute(f"CREATE VIEW lineitem AS SELECT * FROM read_parquet('{data}')")
    data.unlink()
    adapter = DuckDBAdapter(database_path=str(database))
    adapter.table_mode = "external"
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"lineitem": {}})
    adapter.scale_factor = 1.0

    adapter.handle_existing_database()

    assert adapter.database_was_reused is False
    assert database.exists()


def test_bigquery_does_not_inspect_tables_outside_the_benchmark(monkeypatch):
    adapter = BigQueryAdapter.__new__(BigQueryAdapter)
    adapter.project_id, adapter.dataset_id = "p", "d"
    adapter.benchmark_instance = WITH_SCHEMA
    listed = [SimpleNamespace(table_id=name, reference=name) for name in ("orders", "lineitem", "hr_salaries")]

    def get_table(name: str) -> Any:
        if name == "hr_salaries":
            raise PermissionError("tables.get denied on hr_salaries")
        return SimpleNamespace(num_rows=5)

    client = MagicMock(list_tables=lambda _: listed, get_table=get_table)
    adapter._create_admin_client = lambda **_: client
    valid = DatabaseValidationResult(is_valid=True, can_reuse=True, issues=[], warnings=[])
    monkeypatch.setattr(DatabaseValidator, "validate", lambda self: valid)

    result = adapter._validate_database_compatibility()

    assert (result.is_valid, result.check_error) == (True, None)


def test_a_denied_listing_is_reported_with_its_own_cause():
    cursor = MagicMock()
    cursor.execute.side_effect = PermissionError("permission denied for schema")
    connection = MagicMock()
    connection.cursor.return_value = cursor
    connection.execute.side_effect = RuntimeError("current transaction is aborted")

    with pytest.raises(PermissionError, match="permission denied for schema"):
        SQLiteAdapter.__mro__[1]._get_existing_tables(SQLiteAdapter(database_path=":memory:"), connection)


class _ViewAwareConnection:
    def __init__(self, relations: dict[str, str]):
        self.relations = relations
        self.sql = ""

    def cursor(self) -> _ViewAwareConnection:
        return self

    def execute(self, sql: str, *_: Any) -> None:
        self.sql = sql

    def fetchall(self) -> list[tuple[str]]:
        if "NOT LIKE '%VIEW'" in self.sql or "= 'BASE TABLE'" in self.sql:
            return [(name,) for name, kind in self.relations.items() if kind == "BASE TABLE"]
        return [(name,) for name, kind in self.relations.items() if kind == "VIEW"]

    def close(self) -> None:
        pass


@pytest.mark.parametrize(
    ("adapter_class", "relations", "stopped"),
    [
        (SnowflakeAdapter, {"orders": "VIEW"}, True),
        (SnowflakeAdapter, {"unrelated": "VIEW"}, False),
        (SnowflakeAdapter, {}, False),
        (AzureSynapseAdapter, {"orders": "VIEW"}, True),
        (AzureSynapseAdapter, {"unrelated": "VIEW"}, True),
        (AzureSynapseAdapter, {}, False),
    ],
)
def test_views_missing_from_the_table_listing_keep_a_failed_type_check(adapter_class, relations, stopped):
    adapter = adapter_class.__new__(adapter_class)
    adapter.schema = "public"
    adapter.table_mode = "native"
    adapter.benchmark_instance = TPCH(scale_factor=0.01)
    adapter.relation_kinds = MagicMock(side_effect=PermissionError("denied"))

    result = SchemaValidator(adapter, {}).validate(_ViewAwareConnection(relations))

    assert (result.object_type_check_error is not None) is stopped


class _DeniedCatalogConnection(_ViewAwareConnection):
    def fetchone(self) -> None:
        return None

    def execute(self, sql: str, *_: Any) -> None:
        if "is_iceberg" in sql or "sys.external_tables" in sql:
            raise PermissionError("object types denied")
        if "AND table_type LIKE '%VIEW'" in sql or "TABLE_TYPE = 'VIEW'" in sql:
            raise PermissionError("views denied")
        super().execute(sql)


def _snowflake_without_driver(monkeypatch: pytest.MonkeyPatch, server: Any) -> Any:
    monkeypatch.setattr("benchbox.platforms.snowflake.snowflake", MagicMock())
    monkeypatch.setattr("benchbox.platforms.snowflake.check_platform_dependencies", lambda *a, **k: (True, []))
    adapter = SnowflakeAdapter(account="a", username="u", password="p", database="analytics")
    monkeypatch.setattr(adapter, "check_database_exists", lambda **_: True)
    monkeypatch.setattr(adapter, "_create_direct_connection", lambda **_: server, raising=False)
    return adapter


@pytest.mark.parametrize("make_adapter", [_snowflake_without_driver, _synapse], ids=["snowflake", "synapse"])
def test_a_failed_view_listing_keeps_the_failed_type_check(monkeypatch, make_adapter):
    adapter = make_adapter(monkeypatch, _DeniedCatalogConnection({}))
    adapter.benchmark_instance = TPCH(scale_factor=0.01)

    with pytest.raises(RuntimeError, match="Could not check existing database.*object types denied.*views denied"):
        adapter.handle_existing_database()

    assert adapter.database_was_reused is False


def test_a_failed_influxdb_count_or_listing_is_not_empty(monkeypatch):
    monkeypatch.setattr("benchbox.platforms.influxdb.adapter.INFLUXDB_AVAILABLE", True)
    adapter = InfluxDBAdapter(token="t", _deployment_selector="core", host="localhost", ssl=False)
    connection = MagicMock()
    connection.execute.return_value = []

    with pytest.raises(RuntimeError, match="returned no rows"):
        adapter.get_table_row_count(connection, "cpu")

    connection.execute.side_effect = ConnectionError("down")
    with pytest.raises(ConnectionError, match="down"):
        adapter.get_tables(connection)
