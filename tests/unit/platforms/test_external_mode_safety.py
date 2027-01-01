from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.core.dryrun import DryRunExecutor
from benchbox.platforms.azure_synapse import AzureSynapseAdapter
from benchbox.platforms.base.external_objects import TABLE
from benchbox.platforms.base.external_table_mixin import external_columns
from benchbox.platforms.base.validation import SchemaValidator
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.platforms.ducklake import DuckLakeAdapter
from benchbox.platforms.snowflake import SnowflakeAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

ORDERS_DICT = {"orders": {"columns": [{"name": "o_orderkey", "type": "INTEGER"}]}}


def _database(path, *statements):
    connection = duckdb.connect(str(path))
    for statement in statements:
        connection.execute(statement)
    connection.close()
    return path


def _adapter(path, table_mode, schema=ORDERS_DICT):
    adapter = DuckDBAdapter(database_path=str(path))
    adapter.table_mode = table_mode
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: schema)
    return adapter


def _tables(path):
    connection = duckdb.connect(str(path), read_only=True)
    rows = connection.execute("SELECT table_schema || '.' || table_name FROM information_schema.tables").fetchall()
    connection.close()
    return {row[0] for row in rows}


@pytest.mark.duckdb
@pytest.mark.parametrize(
    ("table_mode", "statements", "message"),
    [
        (
            "native",
            ["CREATE TABLE mine (i INTEGER)", "CREATE VIEW orders AS SELECT 1 AS o_orderkey"],
            r"orders \(view\)",
        ),
        ("external", ["CREATE TABLE orders (o_orderkey INTEGER)"], r"real \(non-external\) tables: orders"),
        ("native", ["CREATE TABLE mine (i INTEGER)"], r"do not belong to this benchmark \(mine\)"),
        (
            "native",
            ["CREATE SCHEMA other", "CREATE TABLE other.mine (i INTEGER)"],
            r"do not belong to this benchmark \(other\.mine\)",
        ),
    ],
)
def test_database_file_with_data_is_never_deleted_unasked(tmp_path, table_mode, statements, message):
    path = _database(tmp_path / "user.duckdb", *statements)
    before = _tables(path)

    with pytest.raises(RuntimeError, match=message):
        _adapter(path, table_mode).handle_existing_database(database_path=str(path))

    assert _tables(path) == before


@pytest.mark.duckdb
@pytest.mark.parametrize("statement", ["CREATE TABLE mine (i INTEGER)", "CREATE VIEW orders AS SELECT 1 AS o_orderkey"])
def test_external_run_loads_into_an_incomplete_database_file_without_deleting_it(tmp_path, statement):
    schema = {**ORDERS_DICT, "lineitem": {"columns": [{"name": "l_orderkey", "type": "INTEGER"}]}}
    path = _database(tmp_path / "user.duckdb", statement)
    before = _tables(path)
    adapter = _adapter(path, "external", schema)

    adapter.handle_existing_database(database_path=str(path))

    assert _tables(path) == before
    assert adapter.database_was_reused is False


@pytest.mark.duckdb
@pytest.mark.parametrize("table_mode", ["native", "external"])
def test_a_database_file_that_cannot_be_opened_is_kept(tmp_path, table_mode, monkeypatch):
    path = tmp_path / "user.duckdb"
    path.write_bytes(b"not a database this version can read")

    with pytest.raises(RuntimeError, match="will not drop a database it could not inspect"):
        _adapter(path, table_mode).handle_existing_database(database_path=str(path))
    assert path.read_bytes() == b"not a database this version can read"

    monkeypatch.setattr("benchbox.utils.path_utils.resolve_benchmark_runs_dir", lambda: tmp_path / "runs")
    forced = _adapter(path, table_mode)
    forced.force_recreate = True
    with pytest.raises(RuntimeError, match="outside the BenchBox output directory"):
        forced.handle_existing_database(database_path=str(path))
    assert path.read_bytes() == b"not a database this version can read"

    monkeypatch.setattr("benchbox.utils.path_utils.resolve_benchmark_runs_dir", lambda: tmp_path)
    inside = _adapter(path, table_mode)
    inside.force_recreate = True
    inside.handle_existing_database(database_path=str(path))
    assert not path.exists()


@pytest.mark.duckdb
@pytest.mark.parametrize(
    "schema",
    [[{"name": "orders"}], "CREATE TABLE IF NOT EXISTS orders (o_orderkey INTEGER);"],
    ids=["list", "sql"],
)
def test_real_tables_are_found_for_every_schema_shape(tmp_path, schema):
    path = _database(tmp_path / "user.duckdb", "CREATE TABLE orders (o_orderkey INTEGER)")
    connection = duckdb.connect(str(path))

    result = SchemaValidator(_adapter(path, "external", schema), {}).validate(connection)
    connection.close()

    assert result.object_type_issue == "Existing real (non-external) tables: orders"


@pytest.mark.duckdb
def test_ducklake_has_no_external_mode_and_refuses_reused_views():
    connection = duckdb.connect()
    connection.execute("ATTACH ':memory:' AS lake")
    connection.execute("CREATE VIEW lake.main.orders AS SELECT 1 AS o_orderkey")
    adapter = object.__new__(DuckLakeAdapter)
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: ORDERS_DICT)

    assert DuckLakeAdapter.supports_external_tables is False
    with pytest.raises(RuntimeError, match="Not native tables: orders"):
        adapter._refuse_reused_views(connection)


def _benchmark(schema):
    return SimpleNamespace(get_schema=lambda: schema)


@pytest.mark.parametrize(
    "schema",
    [
        [{"name": "orders", "columns": []}],
        "CREATE TABLE orders (i INTEGER)",
        {"orders": SimpleNamespace(columns=[])},
        {"orders": {"columns": [{"name": "v", "type": "FLOAT_ARRAY"}]}},
        {"orders": {"columns": [{"name": "v", "type": "VARIANT"}]}},
    ],
)
def test_unsupported_external_schema_shapes_and_types_are_explained(schema):
    with pytest.raises(ValueError, match="not supported"):
        external_columns(_benchmark(schema), "orders", "Trino")


def test_columns_declared_as_a_mapping_are_read():
    schema = {"orders": {"columns": {"o_orderkey": {"type": "BIGINT"}}}}

    assert external_columns(_benchmark(schema), "orders", "Trino") == [("o_orderkey", "BIGINT")]


def test_synapse_reports_real_tables():
    cursor = MagicMock()
    cursor.fetchall.return_value = [("orders", 2), ("part", 0)]
    adapter = object.__new__(AzureSynapseAdapter)
    adapter.schema = "dbo"

    kinds = adapter.relation_kinds(SimpleNamespace(cursor=lambda: cursor), {"orders", "part"})

    assert kinds["orders"] == TABLE
    assert kinds["part"] != TABLE
    assert "sys.tables" in cursor.execute.call_args.args[0]


class _Cursor:
    def __init__(self, existing=(), count=3, fail=None):
        self.existing = list(existing)
        self.count = count
        self.fail = fail
        self.statements = []

    def execute(self, sql, *_args):
        self.statements.append(" ".join(sql.split()))
        if self.fail and self.fail in self.statements[-1]:
            raise RuntimeError("no such file")

    def fetchall(self):
        return self.existing if "information_schema" in self.statements[-1] else []

    def fetchone(self):
        return (None,) if "TYPEOF(" in self.statements[-1] else (self.count,)

    def close(self):
        pass


def _snowflake(tables, columns, cursor):
    adapter = object.__new__(SnowflakeAdapter)
    adapter.__dict__.update(
        {
            "schema": "PUBLIC",
            "database": "BENCH_EXTERNAL",
            "staging_root": "s3://bucket/staging",
            "delta_table_format": "DELTA",
            "external_format": None,
            "requested_table_format": None,
            "logger": MagicMock(),
            "log_operation_start": MagicMock(),
            "log_operation_complete": MagicMock(),
            "_resolve_data_files": lambda *_: SimpleNamespace(tables=tables),
        }
    )
    schema = {"orders": {"columns": [{"name": name, "type": kind} for name, kind in columns]}}
    return adapter.create_external_tables(_benchmark(schema), SimpleNamespace(cursor=lambda: cursor), None)


def _parquet(path, names):
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table({name: ["x"] for name in names}), path)
    return path


@pytest.mark.parametrize(
    ("stored", "columns", "cursor", "message"),
    [
        ("orders.parquet", [("value", "INTEGER")], _Cursor(), "column 'value'"),
        ("orders/day=1/p.parquet", [("k", "INTEGER"), ("day", "INTEGER")], _Cursor(), "partitioned Delta"),
        (
            "orders.parquet",
            [("k", "INTEGER")],
            _Cursor(existing=[("ORDERS", "VIEW", "NO", None)]),
            "existing view",
        ),
        (
            "orders.parquet",
            [("k", "INTEGER")],
            _Cursor(count=0),
            "s3://bucket/staging/bench_external/orders/",
        ),
    ],
)
def test_snowflake_external_setup_explains_what_it_cannot_do(tmp_path, stored, columns, cursor, message):
    path = _parquet(tmp_path / stored, [name for name, _ in columns if name != "day"])
    source = tmp_path / "orders" if "/" in stored else path

    with pytest.raises((ValueError, RuntimeError), match=message):
        _snowflake({"orders": [source]}, columns, cursor)


def test_snowflake_date_check_skips_null_values(tmp_path):
    cursor = _Cursor()

    _snowflake({"orders": [_parquet(tmp_path / "orders.parquet", ["d"])]}, [("d", "DATE")], cursor)

    staged, registered = [sql for sql in cursor.statements if "TYPEOF(" in sql]
    assert '$1:"d" IS NOT NULL AND NOT IS_NULL_VALUE($1:"d")' in staged
    assert 'VALUE:"d" IS NOT NULL AND NOT IS_NULL_VALUE(VALUE:"d")' in registered


def test_snowflake_iceberg_failure_names_the_external_volume_requirement(tmp_path):
    table = tmp_path / "orders"
    (table / "metadata").mkdir(parents=True)
    location = "s3://bucket/staging/bench/orders"
    (table / "metadata" / "v1.metadata.json").write_text(f'{{"location": "{location}"}}', encoding="utf-8")
    adapter = object.__new__(SnowflakeAdapter)
    adapter.iceberg_external_volume = "VOL"
    adapter.iceberg_catalog = "OBJECT_STORE"

    with pytest.raises(RuntimeError, match="STORAGE_BASE_URL of external volume VOL"):
        adapter._create_iceberg_table_from_metadata(_Cursor(fail="ICEBERG"), "ORDERS", [table], location)


@pytest.mark.parametrize(("attaches", "verb"), [(True, "attached"), (False, "created")])
def test_external_setup_says_whether_it_created_or_attached(monkeypatch, attaches, verb):
    console = MagicMock()
    monkeypatch.setattr("benchbox.platforms.base.adapter.quiet_console", console)
    adapter = DuckDBAdapter(database_path=":memory:")
    adapter.table_mode = "external"
    adapter.attaches_external_tables = attaches
    monkeypatch.setattr(adapter, "create_external_tables", lambda *_: ({"orders": 1}, 0.1, None))

    adapter._setup_fresh_database_phases(MagicMock(), duckdb.connect(), None)

    printed = " ".join(str(call.args[0]) for call in console.print.call_args_list)
    assert f"External tables {verb}" in printed


@pytest.mark.parametrize("name", ["tpch", "tpcds"])
@pytest.mark.parametrize(("phases", "expected"), [(["power", "throughput"], False), (["power", "maintenance"], True)])
def test_dry_run_previews_maintenance_only_when_requested(monkeypatch, name, phases, expected):
    executor = DryRunExecutor()
    monkeypatch.setattr(executor, "_extract_standard_queries", lambda *_: {"1": "SELECT 1"})
    monkeypatch.setattr(executor, f"_extract_{name}_maintenance_operations", lambda *_: {"RF1": "INSERT"})
    config = SimpleNamespace(name=name, test_execution_type="combined", options={"requested_phases": phases})

    queries = executor._extract_queries(MagicMock(), config, execution_mode="sql", platform_adapter=None)

    assert ("RF1" in queries) is expected
