from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import duckdb
import pytest

from benchbox.cli.orchestrator import BenchmarkOrchestrator
from benchbox.core.dryrun import DryRunExecutor
from benchbox.core.schemas import BenchmarkConfig, DatabaseConfig
from benchbox.core.system import SystemProfiler
from benchbox.platforms import get_platform_adapter
from benchbox.platforms.athena import AthenaAdapter
from benchbox.platforms.base.external_objects import ExternalObjectGuardMixin
from benchbox.platforms.base.external_table_mixin import HiveExternalTableMixin
from benchbox.platforms.base.validation import SchemaValidator
from benchbox.platforms.bigquery import BigQueryAdapter
from benchbox.platforms.clickhouse_cloud import ClickHouseCloudAdapter
from benchbox.platforms.databricks.adapter import DatabricksAdapter
from benchbox.platforms.duckdb import DuckDBAdapter, _create_duckdb_external_views
from benchbox.platforms.snowflake import SnowflakeAdapter
from benchbox.utils.database_naming import generate_database_filename, generate_database_name

pytestmark = [pytest.mark.unit, pytest.mark.medium]


class RecordingCursor:
    def __init__(self, responses):
        self.responses = responses
        self.statements: list[str] = []
        self._rows: list = []

    def execute(self, sql, *_args):
        self.statements.append(" ".join(sql.split()))
        self._rows = next((rows for marker, rows in self.responses if marker in self.statements[-1]), [])

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else (1,)

    def close(self):
        pass

    @property
    def description(self):
        return [("name",), ("table_format",)]


def _connection(cursor):
    return SimpleNamespace(cursor=lambda: cursor)


def _bare_adapter(adapter_class, **attributes):
    adapter = object.__new__(adapter_class)
    adapter.external_format = None
    adapter.requested_table_format = None
    adapter.__dict__.update(attributes)
    adapter.logger = logging.getLogger(__name__)
    return adapter


def _destructive(statements):
    return [sql for sql in statements if sql.upper().startswith(("DROP", "CREATE", "ALTER", "TRUNCATE"))]


class TestExternalNames:
    def test_external_name_differs_and_survives_truncation(self):
        for benchmark in ("tpch", "a_very_long_benchmark_name_that_fills_the_whole_identifier_limit"):
            native = generate_database_name(benchmark, 0.01, "duckdb")
            external = generate_database_name(benchmark, 0.01, "duckdb", table_mode="external")
            assert external != native
            assert external.endswith("_external")
            assert len(external) <= 63
            assert generate_database_filename(benchmark, 0.01, "duckdb", table_mode="native") == f"{native}.duckdb"

    def test_user_given_names_are_not_renamed(self):
        assert generate_database_name("tpch", 1, "duckdb", custom_name="mine", table_mode="external") == "mine"
        tuning = {"_metadata": {"database_name": "tuneddb"}}
        assert generate_database_name("tpch", 1, "duckdb", tuning, table_mode="external") == "tuneddb"

    def test_python_api_adapter_gets_external_database_name(self, tmp_path):
        options = {"benchmark": "tpch", "scale_factor": 0.01, "output_dir": str(tmp_path)}
        native = get_platform_adapter("duckdb", **options)
        external = get_platform_adapter("duckdb", table_mode="external", **options)
        explicit = get_platform_adapter(
            "duckdb", table_mode="external", database_path=str(tmp_path / "x.db"), **options
        )

        assert str(external.database_path) != str(native.database_path)
        assert str(external.database_path).endswith("_external.duckdb")
        assert str(explicit.database_path) == str(tmp_path / "x.db")


def _run_duckdb(output_dir, table_mode):
    orchestrator = BenchmarkOrchestrator(base_dir=str(output_dir / "results"))
    orchestrator.set_custom_output_dir(str(output_dir))
    config = BenchmarkConfig(
        name="tpch",
        display_name="TPC-H",
        scale_factor=0.01,
        queries=["6"],
        options={"table_mode": table_mode, "power_iterations": 1, "power_warmup_iterations": 0},
        test_execution_type="power",
    )
    return orchestrator.execute_benchmark(
        config,
        SystemProfiler().get_system_profile(),
        DatabaseConfig(type="duckdb", name="duckdb"),
        phases_to_run=["generate", "load", "power"],
    )


def _object_types(output_dir):
    types = {}
    for path in output_dir.rglob("*.duckdb"):
        connection = duckdb.connect(str(path), read_only=True)
        try:
            types[path.name] = {
                row[0]
                for row in connection.execute(
                    "SELECT table_type FROM information_schema.tables WHERE table_name = 'lineitem'"
                ).fetchall()
            }
        finally:
            connection.close()
    return types


def _reported_table_mode(result):
    return result.execution_metadata["run_config"].get("table_mode")


@pytest.mark.duckdb
@pytest.mark.parametrize("order", [("external", "native"), ("native", "external")])
def test_external_and_native_runs_in_one_output_directory_stay_separate(tmp_path, order):
    results = {mode: _run_duckdb(tmp_path, mode) for mode in order}

    types = _object_types(tmp_path)
    external = {name: kinds for name, kinds in types.items() if name.endswith("_external.duckdb")}
    native = {name: kinds for name, kinds in types.items() if name not in external}
    assert list(native.values()) == [{"BASE TABLE"}]
    assert list(external.values()) == [{"VIEW"}]
    assert _reported_table_mode(results["external"]) == "external"
    assert _reported_table_mode(results["native"]) in (None, "native")


@pytest.fixture
def duckdb_connection():
    connection = duckdb.connect()
    yield connection
    connection.close()


def _schema_check(connection, table_mode):
    adapter = DuckDBAdapter(database_path=":memory:")
    adapter.table_mode = table_mode
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"orders": {}})
    return SchemaValidator(adapter, {}).validate(connection)


@pytest.mark.duckdb
def test_native_run_does_not_accept_views_as_its_tables(duckdb_connection):
    duckdb_connection.execute("CREATE VIEW orders AS SELECT 1 AS o_orderkey")

    native = _schema_check(duckdb_connection, "native")

    assert not native.is_valid
    assert "orders (view)" in native.object_type_issue
    assert _schema_check(duckdb_connection, "external").is_valid


@pytest.mark.duckdb
def test_native_run_survives_an_unreadable_type_lookup(duckdb_connection, monkeypatch):
    duckdb_connection.execute("CREATE TABLE orders (o_orderkey INTEGER)")
    monkeypatch.setattr(DuckDBAdapter, "relation_kinds", MagicMock(side_effect=PermissionError("denied")))

    result = _schema_check(duckdb_connection, "native")

    assert result.is_valid
    assert any("native or external" in warning and "denied" in warning for warning in result.warnings)


def test_server_database_with_non_native_objects_is_not_dropped():
    adapter = DuckDBAdapter(database_path=":memory:")
    validation = SimpleNamespace(
        check_error=None, object_type_issue="Not native tables: orders (view)", holds_tables=True
    )

    with pytest.raises(RuntimeError, match=r"orders \(view\).*will not drop"):
        adapter._refuse_unsafe_replacement(validation, "'db'")


@pytest.mark.duckdb
def test_duckdb_external_setup_refuses_real_table_and_replaces_its_own_view(tmp_path, duckdb_connection):
    source = tmp_path / "orders.parquet"
    duckdb_connection.execute(f"COPY (SELECT 1 AS o_orderkey) TO '{source}' (FORMAT PARQUET)")
    benchmark = SimpleNamespace(tables={"orders": source})
    adapter = DuckDBAdapter(database_path=":memory:")
    duckdb_connection.execute("CREATE TABLE orders AS SELECT 42 AS o_orderkey")

    with pytest.raises(RuntimeError, match="orders"):
        _create_duckdb_external_views(adapter, benchmark, duckdb_connection, tmp_path)
    assert duckdb_connection.execute("SELECT * FROM orders").fetchall() == [(42,)]

    duckdb_connection.execute("DROP TABLE orders")
    _create_duckdb_external_views(adapter, benchmark, duckdb_connection, tmp_path)
    _create_duckdb_external_views(adapter, benchmark, duckdb_connection, tmp_path)
    assert duckdb_connection.execute("SELECT * FROM orders").fetchall() == [(1,)]
    assert adapter.external_format == "parquet"

    adapter.requested_table_format = "delta"
    with pytest.raises(ValueError, match="delta.*parquet"):
        _create_duckdb_external_views(adapter, benchmark, duckdb_connection, tmp_path)


class _HiveAdapter(HiveExternalTableMixin):
    catalog = "hive"
    schema = "bench"
    staging_root = "s3://bucket/root"

    def _resolve_data_files(self, _benchmark, _data_dir):
        return {"orders": []}


def _hive_setup(ddl):
    cursor = RecordingCursor(
        [
            ("information_schema.tables", [("orders", "BASE TABLE")]),
            ("information_schema.columns", [("orders", "id", "integer")]),
            ("SHOW CREATE TABLE", [(ddl,)]),
        ]
    )
    benchmark = SimpleNamespace(get_schema=lambda: {"orders": {"columns": [{"name": "id", "type": "INT"}]}})
    _HiveAdapter().create_external_tables(benchmark, _connection(cursor), None)
    return cursor.statements


def test_trino_presto_setup_tells_external_from_managed_tables():
    with pytest.raises(RuntimeError, match="orders"):
        _hive_setup("CREATE TABLE hive.bench.orders (id integer) WITH (format = 'ORC')")

    ddl = "CREATE TABLE hive.bench.orders (id integer) WITH (external_location = '{}')"
    with pytest.raises(RuntimeError, match="external table.*orders"):
        _hive_setup(ddl.format("s3://b/o/"))

    identical = "CREATE TABLE hive.bench.orders (id integer) WITH (external_location = '{}', format = 'PARQUET')"
    assert not _destructive(_hive_setup(identical.format("s3://bucket/root/orders")))


def _athena_setup(tmp_path, ddl_line):
    source = tmp_path / "orders.parquet"
    source.write_bytes(b"PAR1")
    cursor = RecordingCursor(
        [("information_schema.tables", [("orders", "BASE TABLE")]), ("SHOW CREATE TABLE", [(ddl_line,)])]
    )
    adapter = _bare_adapter(AthenaAdapter, database="bench", s3_bucket="b", s3_prefix="p")
    adapter._upload_external_tables = lambda *_: {"orders": "s3://b/p/datasets/0123456789abcdef/orders/"}
    adapter._resolve_data_files = lambda *_: {"orders": [source]}
    adapter._build_external_table_statements = lambda *_: {"orders": "CREATE EXTERNAL TABLE orders (id int)"}
    adapter.create_external_tables(None, _connection(cursor), tmp_path)
    return adapter, cursor


def test_athena_setup_refuses_iceberg_table_before_touching_anything(tmp_path):
    with pytest.raises(RuntimeError, match="orders"):
        _athena_setup(tmp_path, "CREATE TABLE bench.orders (id int)")


def test_athena_setup_keeps_an_identical_external_table(tmp_path):
    location = "s3://b/p/datasets/0123456789abcdef/orders/"
    ddl = f"CREATE EXTERNAL TABLE `orders`(\n  `id` int)\nSTORED AS PARQUET\nLOCATION '{location}'"
    _, cursor = _athena_setup(tmp_path, ddl)
    assert not _destructive(cursor.statements)


def _databricks_setup(responses, tmp_path):
    return _databricks_setup_on(RecordingCursor(responses), tmp_path)


def _databricks_setup_on(cursor, tmp_path, tables=None):
    adapter = _bare_adapter(DatabricksAdapter, catalog="main", schema="bench")
    adapter._resolve_databricks_data_files = lambda *_: tables or {"orders": "dbfs:/x/orders.parquet"}
    adapter._resolve_stage_root = lambda _: "dbfs:/x"
    adapter._maybe_upload_to_uc_volume = lambda tables, *_, **__: tables
    adapter.create_external_tables(None, _connection(cursor), tmp_path)
    return cursor.statements


def _databricks_external_table(location):
    details = [("# Detailed Table Information", "", "")]
    if location:
        details += [("Provider", "parquet", ""), ("Location", location, "")]
    return [
        ("information_schema.tables", [("orders", "EXTERNAL")]),
        ("DESCRIBE TABLE EXTENDED main.bench.ORDERS", [("o_orderkey", "bigint", None), *details]),
    ]


@pytest.mark.parametrize(
    "responses", [[], _databricks_external_table("dbfs:/x"), _databricks_external_table("dbfs:/x/")]
)
def test_databricks_setup_creates_on_empty_schema_and_keeps_an_identical_table(tmp_path, responses):
    statements = _databricks_setup(responses, tmp_path)

    created = any(sql.startswith("CREATE TABLE ORDERS USING PARQUET") for sql in statements)
    assert created is not bool(responses)
    assert not any(sql.startswith("DROP") for sql in statements)


@pytest.mark.parametrize("location", ["s3://finance/orders", "dbfs:/x-archive", "dbfs:/x/finance", None])
def test_databricks_setup_refuses_external_table_at_another_location(tmp_path, location):
    cursor = RecordingCursor(_databricks_external_table(location))
    with pytest.raises(RuntimeError, match="orders"):
        _databricks_setup_on(cursor, tmp_path)
    assert not any(sql.startswith(("DROP", "CREATE")) for sql in cursor.statements)


_VOLUME = "dbfs:/Volumes/c/s/v"


@pytest.mark.parametrize(
    ("orders", "lineitem"),
    [
        ("orders.parquet", "lineitem.parquet"),
        ("orders.parquet", "lineitem/lineitem.parquet"),
        ("tpch/orders/orders.parquet", "tpch/lineitem.parquet"),
    ],
)
def test_databricks_setup_refuses_overlapping_folders(tmp_path, orders, lineitem):
    cursor = RecordingCursor([])
    tables = {"orders": f"{_VOLUME}/{orders}", "lineitem": f"{_VOLUME}/{lineitem}"}
    with pytest.raises(ValueError, match="would also read the files of"):
        _databricks_setup_on(cursor, tmp_path, tables)
    assert not any(sql.startswith(("DROP", "CREATE")) for sql in cursor.statements)


@pytest.mark.parametrize("root", ["s3://b", "gs://b", "abfss://b@a.dfs.core.windows.net", _VOLUME])
def test_databricks_rejects_shards_in_unrelated_folders_before_ddl(tmp_path, root):
    cursor = RecordingCursor([])
    files = [f"{root}/a/orders_0_1.parquet", f"{root}/c/orders_0_2.parquet"]
    with pytest.raises(ValueError, match=r"orders.*orders_0_1\.parquet.*orders_0_2\.parquet"):
        _databricks_setup_on(cursor, tmp_path, {"orders": files})
    assert not cursor.statements


def test_databricks_registers_the_parent_of_all_listed_hive_partitions(tmp_path):
    files = [f"s3://b/orders/region={n}/orders_0_{n}.parquet" for n in (1, 2)]
    cursor = RecordingCursor([("_metadata.file_path", [(path,) for path in files])])
    statements = _databricks_setup_on(cursor, tmp_path, {"orders": files})
    assert "CREATE TABLE ORDERS USING PARQUET LOCATION 's3://b/orders'" in statements


def test_databricks_setup_accepts_folders_that_only_share_a_prefix(tmp_path):
    tables = {name: f"{_VOLUME}/{name}/{name}.parquet" for name in ("part", "partsupp")}
    statements = _databricks_setup_on(RecordingCursor([]), tmp_path, tables)

    assert sum(sql.startswith("CREATE TABLE") for sql in statements) == 2


@pytest.mark.parametrize("extra", ["old/orders.parquet", "customer.parquet", "orders.parquet.bak.parquet"])
def test_databricks_setup_refuses_files_from_another_dataset(tmp_path, extra):
    read = [(f"{_VOLUME}/orders.parquet",), (f"{_VOLUME}/{extra}",)]
    cursor = RecordingCursor([("_metadata.file_path", read)])
    with pytest.raises(ValueError, match="not part of this run"):
        _databricks_setup_on(cursor, tmp_path, {"orders": f"{_VOLUME}/orders.parquet"})
    assert cursor.statements[-1] == "DROP TABLE IF EXISTS ORDERS"


def test_databricks_setup_drops_a_table_whose_files_cannot_be_checked(tmp_path):
    class OldRuntimeCursor(RecordingCursor):
        def execute(self, sql, *args):
            super().execute(sql, *args)
            if "_metadata" in sql:
                raise RuntimeError("UNRESOLVED_COLUMN _metadata")

    cursor = OldRuntimeCursor([])
    with pytest.raises(RuntimeError, match="_metadata"):
        _databricks_setup_on(cursor, tmp_path)
    assert cursor.statements[-1] == "DROP TABLE IF EXISTS ORDERS"


@pytest.mark.parametrize(
    ("source", "read"),
    [
        (f"{_VOLUME}/my data/orders.parquet", ["/Volumes/c/s/v/my%20data/orders.parquet"]),
        ([f"{_VOLUME}/o/orders.{n}.parquet" for n in (1, 2)], [f"{_VOLUME}/o/orders.{n}.parquet" for n in (1, 2)]),
        (f"{_VOLUME}/orders", [f"{_VOLUME}/orders/part-0.parquet", f"{_VOLUME}/orders/part-1.parquet"]),
    ],
    ids=["encoded-path", "sharded", "whole-folder"],
)
def test_databricks_setup_accepts_the_files_of_this_run(tmp_path, source, read):
    cursor = RecordingCursor([("_metadata.file_path", [(path,) for path in read])])

    assert _databricks_setup_on(cursor, tmp_path, {"orders": source})


def test_databricks_setup_refuses_managed_table(tmp_path):
    with pytest.raises(RuntimeError, match="orders"):
        _databricks_setup([("information_schema.tables", [("orders", "MANAGED")])], tmp_path)


def test_databricks_without_table_types_refuses_any_existing_table(tmp_path):
    cursor = RecordingCursor([("SHOW TABLES", [("bench", "orders", False)])])
    cursor_execute = cursor.execute

    def execute(sql, *args):
        if "information_schema" in sql:
            raise RuntimeError("TABLE_OR_VIEW_NOT_FOUND")
        cursor_execute(sql, *args)

    cursor.execute = execute
    adapter = _bare_adapter(DatabricksAdapter, catalog="hive_metastore", schema="bench")
    adapter.log_verbose = MagicMock()

    with pytest.raises(RuntimeError, match="orders"):
        adapter.refuse_to_replace_real_tables(_connection(cursor), ["orders"])
    assert not _destructive(cursor.statements)


def _snowflake_setup(
    existing, tmp_path, comment="BenchBox external table benchmark=SimpleNamespace definition=0123456789abcdef"
):
    staged = ("ORDERS", comment)
    cursor = RecordingCursor(
        [("information_schema.tables", existing), ("information_schema.external_tables", [staged])]
    )
    adapter = _bare_adapter(
        SnowflakeAdapter, database="DB", schema="PUBLIC", staging_root="s3://b/root", delta_table_format="DELTA"
    )
    adapter.log_operation_start = adapter.log_operation_complete = MagicMock()
    adapter._resolve_data_files = lambda *_: SimpleNamespace(tables={"orders": [tmp_path / "orders.parquet"]})
    schema = {"orders": {"columns": [{"name": "o_orderkey", "type": "INTEGER"}]}}
    adapter.create_external_tables(SimpleNamespace(get_schema=lambda: schema), _connection(cursor), tmp_path)
    return cursor.statements


def test_snowflake_setup_replaces_its_marked_table_but_not_a_real_one(tmp_path):
    with pytest.raises(RuntimeError, match="orders"):
        _snowflake_setup([("ORDERS", "BASE TABLE", "NO", None)], tmp_path)

    statements = _snowflake_setup([("ORDERS", "EXTERNAL TABLE", "NO", None)], tmp_path)
    assert any(sql.startswith("CREATE OR REPLACE EXTERNAL TABLE ORDERS") for sql in statements)


def test_snowflake_setup_refuses_an_unmarked_table_on_a_benchbox_stage(tmp_path):
    with pytest.raises(RuntimeError, match="external table.*orders.*Drop them once"):
        _snowflake_setup([("ORDERS", "EXTERNAL TABLE", "NO", None)], tmp_path, comment=None)


def _bigquery_setup(table_type, tmp_path, source_format="PARQUET", requested=None, adapters=None):
    connection = MagicMock()
    connection.list_tables.return_value = [SimpleNamespace(table_id="ORDERS", table_type=table_type, reference="o")]
    connection.get_table.return_value = SimpleNamespace(
        external_data_configuration=SimpleNamespace(
            source_uris=["gs://b/orders.parquet"],
            source_format=source_format,
            connection_id=None,
            decimal_target_types=None,
        ),
        schema=[],
    )
    adapter = _bare_adapter(
        BigQueryAdapter,
        dataset_id="d",
        project_id="p",
        biglake_connection=None,
        storage_bucket="b",
        storage_prefix="x",
        requested_table_format=requested,
    )
    if adapters is not None:
        adapters.append(adapter)
    adapter._resolve_data_files = lambda *_: {"orders": []}
    adapter._external_table_sources = lambda *_: (source_format, ["gs://b/orders.parquet"], [], None)
    adapter._get_table_row_count = lambda *_: 1
    adapter.validate_external_table_requirements = lambda: None
    adapter.create_external_tables(None, connection, tmp_path)
    return connection


@pytest.mark.parametrize(("source_format", "found"), [("PARQUET", "parquet"), ("DELTA_LAKE", "delta")])
def test_bigquery_records_the_found_format_and_refuses_another(tmp_path, source_format, found):
    adapters = []
    _bigquery_setup("EXTERNAL", tmp_path, source_format, adapters=adapters)
    assert adapters[0].external_format == found

    with pytest.raises(ValueError, match=f"source files are {found}"):
        _bigquery_setup("EXTERNAL", tmp_path, source_format, requested="iceberg", adapters=adapters)
    assert adapters[1].external_format is None


def _clickhouse_setup(requested, tmp_path):
    connection = MagicMock()
    connection.execute.return_value = [(1,)]
    adapter = ClickHouseCloudAdapter(host="h", password="p", gcs_staging_url="gs://bucket/bench/")
    adapter.table_mode, adapter.requested_table_format = "external", requested
    adapter._existing_file_views = MagicMock(return_value={})
    benchmark = SimpleNamespace(tables={"orders": ["gs://bucket/data/orders.parquet"]})
    with patch.dict("sys.modules", {"google.cloud": MagicMock(), "google.cloud.storage": MagicMock()}):
        adapter._create_external_views(benchmark, connection, tmp_path)
    return adapter, connection


def test_clickhouse_cloud_records_the_found_format_and_refuses_another(tmp_path):
    adapter, _ = _clickhouse_setup(None, tmp_path)
    assert adapter.external_format == "parquet"

    with pytest.raises(ValueError, match="source files are parquet"):
        _clickhouse_setup("iceberg", tmp_path)


def test_bigquery_setup_keeps_an_identical_external_table_and_refuses_a_real_one(tmp_path):
    with pytest.raises(RuntimeError, match="orders"):
        _bigquery_setup("TABLE", tmp_path)

    _bigquery_setup("EXTERNAL", tmp_path).query.assert_not_called()


@pytest.mark.parametrize(("engine", "refused"), [("MergeTree", True), ("MaterializedView", True), ("View", False)])
def test_clickhouse_cloud_only_replaces_plain_views(engine, refused):
    connection = MagicMock()
    query = "SELECT * FROM s3('s3://b/o.parquet', '', '', 'Parquet')"
    connection.execute.side_effect = lambda sql: [("orders", query if "as_select" in sql else engine)]
    adapter = _bare_adapter(ClickHouseCloudAdapter)
    adapter.table_mode = "external"

    if refused:
        with pytest.raises(RuntimeError, match="orders"):
            adapter.refuse_to_replace_real_tables(connection, ["orders"])
    else:
        adapter.refuse_to_replace_real_tables(connection, ["orders"])


def test_native_and_external_runs_need_an_explicit_request_to_compare():
    from benchbox.core.results.execution_variant import bundle_variant_differences

    def bundle(config):
        return {"platform": {"name": "DuckDB"}, "config": config}

    external = bundle({"table_mode": "external"})
    assert bundle_variant_differences(bundle({}), external) == ["table mode differs (native vs external)"]
    assert bundle_variant_differences(external, external) == []
    assert bundle_variant_differences(bundle({}), bundle({"table_mode": "native"})) == []


@pytest.mark.parametrize(("found", "recorded"), [(["parquet"] * 2, "parquet"), (["parquet", "delta"] * 2, "mixed")])
def test_a_run_over_several_formats_records_mixed(found, recorded):
    guard = ExternalObjectGuardMixin()
    for table_format in found:
        guard.record_external_format(table_format)

    assert guard.external_format == recorded


@pytest.mark.parametrize(
    ("previews", "table_format", "previewed"), [(True, "parquet", True), (True, None, False), (False, "parquet", False)]
)
def test_dry_run_previews_view_sql_only_where_it_is_what_runs(previews, table_format, previewed):
    adapter = SimpleNamespace(previews_external_views=previews)
    benchmark = SimpleNamespace(get_schema=lambda: {"orders": {}})
    config = SimpleNamespace(options={"table_mode": "external"}, table_format=table_format)

    sql = DryRunExecutor()._generate_schema_sql(benchmark, config, adapter)

    assert ("read_parquet" in sql) is previewed
