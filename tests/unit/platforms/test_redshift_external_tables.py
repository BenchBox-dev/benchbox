import io
import json
import re
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import duckdb
import pytest

from benchbox.core.benchmark_result_validation import BenchmarkResultValidationMixin
from benchbox.core.exceptions import ConfigurationError
from benchbox.core.results.fetch_mode import ConversionClock
from benchbox.core.runner.runner import LifecyclePhases, ValidationOptions, run_benchmark_lifecycle
from benchbox.core.schemas import BenchmarkConfig
from benchbox.platforms.redshift import RedshiftAdapter
from tests.unit.platforms.test_redshift_adapter import _make_real_iceberg_table

pytestmark = [pytest.mark.unit, pytest.mark.medium]

ClientError = pytest.importorskip("botocore.exceptions").ClientError
PARQUET_INPUT = "org.apache.hadoop.hive.ql.io.parquet.MapredParquetInputFormat"


class FakeS3:
    exceptions = SimpleNamespace(ClientError=ClientError)

    def __init__(self, root: Path):
        self.root = root
        self.uploaded: list[str] = []

    def path(self, uri: str) -> Path:
        return self.root / uri.removeprefix("s3://")

    def upload_file(self, filename, bucket, key, ExtraArgs=None):
        target = self.root / bucket / key
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(filename, target)
        self.uploaded.append(key)

    def head_object(self, Bucket, Key):
        if not (self.root / Bucket / Key).is_file():
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return {}

    def get_paginator(self, name):
        return self

    def paginate(self, Bucket, Prefix):
        bucket = self.root / Bucket
        files = [path for path in bucket.rglob("*") if path.is_file()]
        keys = {path.relative_to(bucket).as_posix(): path.stat().st_size for path in files}
        yield {"Contents": [{"Key": key, "Size": size} for key, size in keys.items() if key.startswith(Prefix)]}

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO((self.root / Bucket / Key).read_bytes())}


class FakeRedshift:
    autocommit = True

    def __init__(self, s3: FakeS3 | None = None):
        self.columns: dict = {}
        self.part_keys = 0
        self.s3 = s3
        self.db = duckdb.connect()
        self.schemas: dict[str, str] = {}
        self.catalog: dict[tuple[str, str], tuple[str, str, str]] = {}
        self.executed: list[str] = []
        self.rows: list[tuple] = []

    def register(self, schema: str, table: str, location: str, input_format: str, parameters: dict, sql: str) -> None:
        self.db.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
        self.db.execute(f'CREATE OR REPLACE VIEW "{schema}"."{table}" AS {sql}')
        self.catalog[schema, table] = (location, input_format, json.dumps(parameters))

    def cursor(self):
        return self

    def close(self):
        pass

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    @property
    def writes(self) -> list[str]:
        return [
            sql for sql in self.executed if not sql.lstrip().upper().startswith(("SELECT", "SET", "WITH", "EXPLAIN"))
        ]

    def execute(self, sql, args: tuple = ()):
        self.executed.append(sql)
        self.rows = []
        if "svv_external_tables" in sql:
            self.rows = [(table, *entry) for (schema, table), entry in self.catalog.items() if (schema,) == args]
        elif "svv_external_schemas" in sql:
            self.rows = [(self.schemas[args[0]],)] if args[0] in self.schemas else []
        elif sql.startswith("CREATE EXTERNAL SCHEMA"):
            schema, database = re.search(r"NOT EXISTS (\w+) FROM .* DATABASE '(\w+)'", sql).groups()
            self.schemas.setdefault(schema, database)
        elif sql.startswith("CREATE EXTERNAL TABLE"):
            schema, table, location = re.search(r'TABLE "(\w+)"\."(\w+)" .* LOCATION \'([^\']+)\'', sql).groups()
            assert (schema, table) not in self.catalog
            files = f"{self.s3.path(location)}/*.parquet"
            delta = {"table_type": "DELTA"} if "'table_type'='DELTA'" in sql else {}
            self.register(schema, table, location, PARQUET_INPUT, delta, f"SELECT * FROM read_parquet('{files}')")
            definitions = sql[sql.index("(") + 1 : sql.rindex(") STORED AS")]
            self.columns[schema, table] = re.findall(r'"?(\w+)"? ([A-Z ]+(?:\([\d, ]+\))?)', definitions)
        elif "svv_external_columns" in sql:
            self.rows = [
                (table, column, column_type.lower(), self.part_keys)
                for (schema, table), columns in self.columns.items()
                if (schema,) == args and (schema, table) in self.catalog
                for column, column_type in columns
            ]
        elif match := re.fullmatch(r'DROP TABLE "(\w+)"\."(\w+)"', sql):
            del self.catalog[match.groups()]
        elif sql.startswith("SET ") or "current_setting" in sql or "version()" in sql:
            self.rows = [("off",)]
        elif sql.startswith("EXPLAIN"):
            self.rows = [("XN Seq Scan",)]
        else:
            self.rows = self.db.execute(sql).fetchall()


class FakeGlue:
    def __init__(self, session: FakeRedshift, schema: str):
        self.session = session
        self.schema = schema
        self.tables: dict[str, dict] = {}
        self.updates: list[str] = []

    def get_table(self, DatabaseName, Name):
        assert DatabaseName == self.session.schemas[self.schema]
        if Name not in self.tables:
            raise ClientError({"Error": {"Code": "EntityNotFoundException"}}, "GetTable")
        return {"Table": self.tables[Name]}

    def create_table(self, DatabaseName, TableInput):
        assert TableInput["Name"] not in self.tables
        self._store(TableInput)

    def update_table(self, DatabaseName, TableInput):
        assert TableInput["Name"] in self.tables
        self.updates.append(TableInput["Name"])
        self._store(TableInput)

    def _store(self, table):
        self.tables[table["Name"]] = table
        location = table["StorageDescriptor"]["Location"]
        files = f"{self.session.s3.path(location)}/data/**/*.parquet"
        self.session.register(
            self.schema, table["Name"], location, "", table["Parameters"], f"SELECT * FROM read_parquet('{files}')"
        )


class Orders(BenchmarkResultValidationMixin):
    name = _name = "orders-benchmark"
    scale_factor = 1.0
    tables: dict

    def __init__(self, tables=None):
        self.tables = tables or {}

    def get_schema(self):
        return {"orders": {"columns": [{"name": "o_orderkey", "type": "BIGINT"}]}}


@pytest.fixture
def make_adapter(monkeypatch):
    monkeypatch.setattr("benchbox.platforms.redshift.redshift_connector", Mock())
    monkeypatch.setattr("benchbox.platforms.redshift.get_dependency_group_packages", lambda platform: [])

    def make(**config):
        defaults = {
            "host": "test.redshift.amazonaws.com",
            "username": "reader",
            "password": "test",
            "table_mode": "external",
            "external_schema": "lake",
        }
        return RedshiftAdapter(**{**defaults, **config})

    return make


@pytest.fixture
def creating(make_adapter, tmp_path):
    adapter = make_adapter(external_table_action="create", s3_bucket="stage", s3_prefix="bench", iam_role="arn:role")
    s3 = FakeS3(tmp_path / "s3")
    session = FakeRedshift(s3)
    glue = FakeGlue(session, "lake")
    with (
        patch.object(adapter, "_create_s3_client", return_value=s3),
        patch.object(adapter, "_create_glue_client", return_value=glue),
    ):
        yield SimpleNamespace(adapter=adapter, s3=s3, session=session, glue=glue)


def _parquet(directory: Path, value: int) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "orders.parquet"
    with duckdb.connect() as db:
        db.execute(f"COPY (SELECT {value}::BIGINT AS o_orderkey) TO '{path}' (FORMAT PARQUET)")
    return path


def _attached(*tables: str, session: FakeRedshift | None = None) -> FakeRedshift:
    session = session or FakeRedshift()
    session.db.execute("CREATE TABLE orders AS SELECT 99 AS o_orderkey")
    for table in tables:
        session.register("lake", table, f"s3://owner/{table}", PARQUET_INPUT, {}, "SELECT 17 AS o_orderkey")
    return session


def _run(adapter, session, sql):
    with patch.object(adapter, "timing_fields_for", return_value={}):
        return adapter.execute_query(session, sql, "Q")


def test_attached_queries_read_the_external_table_not_its_native_namesake(make_adapter, tmp_path):
    adapter, session = make_adapter(), _attached("orders")

    counts, _, timings = adapter.create_external_tables(Orders(), session, tmp_path / "absent")
    result = _run(adapter, session, "WITH o AS (SELECT o_orderkey FROM orders) SELECT max(o_orderkey) FROM o")

    assert counts == {"orders": 1}
    assert timings == {"orders": {"reused": True}}
    assert result["status"] == "SUCCESS", result
    assert result["first_row"] == (17,)
    assert adapter._validate_data_integrity(Orders(), session, counts)[0] == "PASSED"
    assert adapter._validate_schema_integrity(Orders(), session)[0] == "PASSED"
    assert adapter.external_format == "parquet"
    assert session.writes == []


@pytest.mark.parametrize("sql", ["SELECT * FROM public.orders", "SELECT * FROM other.lake.orders"])
def test_external_queries_cannot_name_another_schema(make_adapter, sql):
    session = _attached("orders")
    result = _run(make_adapter(), session, sql)
    assert result["status"] == "FAILED"
    assert "outside the external schema" in str(result["error"])
    assert session.executed == []


@pytest.mark.parametrize("sql", ["DELETE FROM orders", "SELECT 1; DROP TABLE orders", "SELECT 1 INTO copied"])
def test_external_mode_sends_no_write(make_adapter, sql):
    session = _attached("orders")
    assert _run(make_adapter(), session, sql)["status"] == "FAILED"
    assert session.executed == []


def test_attach_names_missing_tables_and_does_not_need_dbgen_version(make_adapter, tmp_path):
    benchmark = Orders()
    benchmark.get_schema = lambda: {"orders": {}, "lineitem": {}, "dbgen_version": {}}
    with pytest.raises(ValueError, match=r"no table\(s\) lineitem\."):
        make_adapter().create_external_tables(benchmark, _attached("orders"), tmp_path)
    counts, _, _ = make_adapter().create_external_tables(benchmark, _attached("orders", "lineitem"), tmp_path)
    assert set(counts) == {"orders", "lineitem"}


def test_attach_checks_the_requested_format_and_records_iceberg_metadata(make_adapter, tmp_path):
    session = _attached()
    metadata = "s3://owner/orders/metadata/3.metadata.json"
    session.register(
        "lake", "orders", "s3://owner/orders", "", {"table_type": "ICEBERG", "metadata_location": metadata}, "SELECT 1"
    )
    adapter = make_adapter()
    adapter.requested_table_format = "parquet"
    with pytest.raises(ValueError, match="source files are iceberg"):
        adapter.create_external_tables(Orders(), session, tmp_path)

    adapter = make_adapter()
    adapter.create_external_tables(Orders(), session, tmp_path)
    storage = adapter.get_normalized_result_metadata()["platform_storage"]
    assert adapter.external_format == "iceberg"
    assert storage["external_schema"] == "lake"
    assert storage["iceberg_metadata_locations"] == {"orders": metadata}


@pytest.mark.parametrize("action", ["attach", "create"])
def test_connecting_never_checks_creates_or_drops_a_database(make_adapter, action):
    adapter = make_adapter(external_table_action=action, s3_bucket="stage", iam_role="arn:role")
    session = _attached("orders")
    with (
        patch.object(adapter, "_connect_with_driver", return_value=session),
        patch.object(adapter, "_resolve_connect_timeout", return_value=5),
        patch.object(adapter, "_create_admin_connection", side_effect=AssertionError),
        patch.object(adapter, "drop_database", side_effect=AssertionError),
        patch.object(adapter, "_run_vacuum_analyze_isolated", side_effect=AssertionError),
    ):
        connection = adapter.create_connection()
        adapter.configure_for_benchmark(connection, "tpch")
    assert session.writes == []


@pytest.mark.parametrize(
    "config",
    [
        {"force_recreate": True},
        {"tuning_enabled": True},
        {"external_schema": "Lake"},
        {"external_schema": 'lake"; DROP'},
        {"external_table_action": "replace"},
    ],
)
def test_unsafe_settings_are_refused_before_connecting(make_adapter, config):
    adapter = make_adapter(**config)
    with patch.object(adapter, "_connect_with_driver", side_effect=AssertionError), pytest.raises(ConfigurationError):
        adapter.create_connection()


@pytest.mark.parametrize(
    "run_config",
    [
        {"test_execution_type": "maintenance"},
        {"options": {"requested_phases": ["power", "maintenance"]}},
        {"tpch_refresh_functions": True},
    ],
)
def test_runs_that_change_data_are_refused(make_adapter, run_config):
    with pytest.raises(ConfigurationError, match="read-only"):
        make_adapter().run_enhanced_benchmark(Orders(), **run_config)


def test_from_config_uses_the_saved_database_only_in_external_mode(make_adapter):
    config = {
        "host": "h.redshift.amazonaws.com",
        "username": "u",
        "password": "p",
        "benchmark": "tpch",
        "scale_factor": 1,
        "options": {"database": "warehouse"},
    }
    assert RedshiftAdapter.from_config({**config, "table_mode": "external"}).database == "warehouse"
    assert RedshiftAdapter.from_config(config).database != "warehouse"


def test_create_uploads_once_and_repoints_when_the_data_changes(creating, tmp_path):
    adapter, session, s3 = creating.adapter, creating.session, creating.s3
    benchmark = Orders({"orders": [_parquet(tmp_path / "a", 17)]})

    counts, _, timings = adapter.create_external_tables(benchmark, session, tmp_path)
    assert (counts, timings) == ({"orders": 1}, None)
    assert _run(adapter, session, "SELECT o_orderkey FROM orders")["first_row"] == (17,)
    first_location = session.catalog["lake", "orders"][0]
    assert re.fullmatch(r"s3://stage/bench/datasets/[0-9a-f]{16}/orders/", first_location)

    session.executed.clear()
    uploads = len(s3.uploaded)
    repeated = adapter.create_external_tables(benchmark, session, tmp_path)
    assert (repeated[0], repeated[2]) == ({"orders": 1}, {"orders": {"reused": True}})
    assert len(s3.uploaded) == uploads
    assert not any("EXTERNAL TABLE" in sql or "DROP" in sql for sql in session.writes)

    changed = Orders({"orders": [_parquet(tmp_path / "b", 23)]})
    adapter.create_external_tables(changed, session, tmp_path)
    assert _run(adapter, session, "SELECT o_orderkey FROM orders")["first_row"] == (23,)
    assert s3.path(first_location).is_dir()


@pytest.mark.parametrize("reason", ["forced", "repaired", "cleaned up"])
def test_a_repeated_upload_counts_as_a_load(creating, tmp_path, reason):
    adapter, session, s3 = creating.adapter, creating.session, creating.s3
    benchmark = Orders({"orders": [_parquet(tmp_path / "a", 17)]})
    adapter.create_external_tables(benchmark, session, tmp_path)
    location = session.catalog["lake", "orders"][0]
    if reason == "forced":
        adapter.force_upload = True
    elif reason == "repaired":
        next(s3.path(location).rglob("*.parquet")).write_bytes(b"")
    else:
        shutil.rmtree(s3.path(location).parent)

    counts, _, timings = adapter.create_external_tables(benchmark, session, tmp_path)

    assert (counts, timings) == ({"orders": 1}, None)
    assert _run(adapter, session, "SELECT o_orderkey FROM orders")["first_row"] == (17,)


def test_create_refuses_a_table_it_did_not_upload(creating, tmp_path):
    creating.session.schemas["lake"] = "dev_external"
    creating.session.register("lake", "orders", "s3://owner/orders", PARQUET_INPUT, {}, "SELECT 1")
    benchmark = Orders({"orders": [_parquet(tmp_path / "a", 17)]})
    with pytest.raises(ValueError, match="orders.*They are in lake"):
        creating.adapter.create_external_tables(benchmark, creating.session, tmp_path)
    assert creating.s3.uploaded == []
    assert creating.session.catalog["lake", "orders"][0] == "s3://owner/orders"


def test_a_failed_table_lookup_names_the_tables_and_changes_nothing(creating, tmp_path):
    error = RuntimeError("catalog unavailable")
    benchmark = Orders({"orders": [_parquet(tmp_path / "a", 17)]})

    with (
        patch.object(creating.adapter, "_external_tables", side_effect=error),
        pytest.raises(ValueError, match="orders, so no table was changed: catalog unavailable") as refused,
    ):
        creating.adapter.create_external_tables(benchmark, creating.session, tmp_path)

    assert refused.value.__cause__ is error
    assert creating.s3.uploaded == []
    assert not [sql for sql in creating.session.writes if "TABLE" in sql]


@pytest.mark.parametrize("iceberg", [False, True], ids=["parquet", "iceberg"])
def test_create_never_takes_a_table_from_another_benchmark(creating, tmp_path, iceberg):
    adapter, session = creating.adapter, creating.session

    def source(directory, value):
        if not iceberg:
            return _parquet(directory, value)
        directory.mkdir()
        _make_real_iceberg_table(directory / "orders")
        return directory / "orders"

    adapter.create_external_tables(Orders({"orders": [source(tmp_path / "a", 17)]}), session, tmp_path)
    catalog, uploads = dict(session.catalog), len(creating.s3.uploaded)
    different = Orders({"orders": [source(tmp_path / "b", 23)]})
    different.name = "ssb"

    with pytest.raises(ValueError, match="will not replace the external table.*orders"):
        adapter.create_external_tables(different, session, tmp_path)
    assert (session.catalog, len(creating.s3.uploaded)) == (catalog, uploads)

    adapter.external_schema = creating.glue.schema = "lake_other"
    creating.glue.tables = {}
    adapter.create_external_tables(different, session, tmp_path)
    assert session.schemas == {"lake": "dev_lake", "lake_other": "dev_lake_other"}
    assert session.catalog["lake", "orders"] == catalog["lake", "orders"]


def test_registration_in_another_catalog_is_not_reported_as_success(creating, tmp_path):
    _make_real_iceberg_table(tmp_path / "orders")
    with (
        patch.object(creating.glue, "create_table"),
        pytest.raises(ValueError, match="same Glue Data Catalog"),
    ):
        creating.adapter.create_external_tables(Orders({"orders": [tmp_path / "orders"]}), creating.session, tmp_path)


@pytest.mark.parametrize(
    ("config", "region"),
    [
        ({"host": "warehouse.abc123xyz789.us-west-2.redshift.amazonaws.com"}, "us-west-2"),
        ({"host": "group.123456789012.eu-west-1.redshift-serverless.amazonaws.com"}, "eu-west-1"),
        (
            {"host": "group.123456789012.eu-west-1.redshift-serverless.amazonaws.com", "aws_region": "eu-west-3"},
            "eu-west-3",
        ),
        ({"host": "localhost"}, "us-east-1"),
    ],
)
def test_catalog_region_follows_the_cluster_unless_set(make_adapter, config, region):
    assert make_adapter(**config).aws_region == region


@pytest.mark.parametrize(("rows", "accepted"), [(1_500_000, True), (150_000, False)])
def test_attach_refuses_tables_of_another_scale(make_adapter, tmp_path, rows, accepted):
    class TPCHBenchmark(Orders):
        name = "tpch"

    adapter, session = make_adapter(), FakeRedshift()
    source = f"SELECT range AS o_orderkey FROM range({rows})"
    session.register("lake", "orders", "s3://owner/orders", PARQUET_INPUT, {}, source)
    validated = adapter.validate_external_data(TPCHBenchmark(), session)
    assert validated.is_valid is accepted
    if accepted:
        assert adapter.create_external_tables(TPCHBenchmark(), session, tmp_path)[0] == {"orders": rows}
        return
    with pytest.raises(ValueError, match="orders has 150,000 rows, but scale 1 needs 1,500,000"):
        adapter.create_external_tables(TPCHBenchmark(), session, tmp_path)


def test_attach_says_when_a_scale_cannot_be_checked(make_adapter):
    validated = make_adapter().validate_external_data(Orders(), _attached("orders"))
    assert validated.is_valid
    assert "not checked against the scale for: orders" in validated.warnings[0]


def test_create_requires_every_table_and_a_glue_schema(creating, tmp_path):
    benchmark = Orders({"orders": [_parquet(tmp_path / "a", 17)]})
    benchmark.get_schema = lambda: {"orders": {}, "lineitem": {}}
    with pytest.raises(ValueError, match="lineitem"):
        creating.adapter.create_external_tables(benchmark, creating.session, tmp_path)
    assert creating.session.writes == []

    with (
        patch.object(creating.session, "schemas", Mock(__contains__=Mock(return_value=False))),
        pytest.raises(ValueError, match="not backed by the AWS Glue Data Catalog"),
    ):
        creating.adapter.create_external_tables(
            Orders({"orders": [_parquet(tmp_path / "a", 17)]}), creating.session, tmp_path
        )
    assert creating.s3.uploaded == []


def test_iceberg_is_updated_in_place_and_repeats_are_free(creating, tmp_path):
    adapter, session, glue, s3 = creating.adapter, creating.session, creating.glue, creating.s3
    for name in ("first", "second"):
        (tmp_path / name).mkdir()
    _make_real_iceberg_table(tmp_path / "first" / "orders")
    benchmark = Orders({"orders": [tmp_path / "first" / "orders"]})

    adapter.create_external_tables(benchmark, session, tmp_path)
    metadata = glue.tables["orders"]["Parameters"]["metadata_location"]
    assert s3.path(metadata).is_file()
    assert adapter.get_normalized_result_metadata()["platform_storage"]["iceberg_metadata_locations"] == {
        "orders": metadata
    }
    marker = json.loads(next(s3.root.rglob("_benchbox.json")).read_text(encoding="utf-8"))
    assert marker["tables"]["orders"]["metadata_location"] == metadata

    uploads = len(s3.uploaded)
    adapter.create_external_tables(benchmark, session, tmp_path)
    assert (glue.updates, len(s3.uploaded)) == ([], uploads)

    _make_real_iceberg_table(tmp_path / "second" / "orders")
    adapter.create_external_tables(Orders({"orders": [tmp_path / "second" / "orders"]}), session, tmp_path)
    assert glue.updates == ["orders"]
    assert glue.tables["orders"]["Parameters"]["metadata_location"] != metadata


def test_iceberg_with_a_missing_data_file_is_not_uploaded(creating, tmp_path):
    table = tmp_path / "orders"
    _make_real_iceberg_table(table)
    for path in (table / "data").rglob("*.parquet"):
        path.unlink()
    with pytest.raises(ValueError, match="refers to a data file it does not contain"):
        creating.adapter.create_external_tables(Orders({"orders": [table]}), creating.session, tmp_path)
    assert creating.glue.tables == {} and creating.s3.uploaded == []


@pytest.mark.parametrize("tables", [("orders",), ()])
def test_load_only_attach_generates_nothing_and_validates_the_external_schema(make_adapter, tmp_path, tables):
    adapter, session = make_adapter(), _attached(*tables)
    benchmark = Orders()
    benchmark.output_dir = tmp_path / "absent"
    benchmark.generate_data = Mock(side_effect=AssertionError("attach must not generate data"))
    benchmark.validate_loaded_data = Mock(side_effect=AssertionError("validated the native schema"))

    def run():
        with patch.object(adapter, "create_connection", return_value=session):
            return run_benchmark_lifecycle(
                BenchmarkConfig(
                    name="custom",
                    display_name="Custom",
                    test_execution_type="load_only",
                    options={"table_mode": "external"},
                ),
                None,
                None,
                platform_adapter=adapter,
                benchmark_instance=benchmark,
                phases=LifecyclePhases(generate=True, load=True, execute=False),
                validation_opts=ValidationOptions(enable_postload_validation=True),
                enable_resource_monitoring=False,
            )

    if not tables:
        with pytest.raises(ValueError, match="no table"):
            run()
        return
    result = run()
    assert result.total_rows_loaded == 0
    assert result.table_statistics["orders"]["rows"] == 1
    assert session.writes == []


def test_every_tpch_query_reads_only_external_tables(make_adapter):
    from benchbox.core.tpch.queries import TPCHQueries
    from benchbox.utils.dialect_utils import translate_sql_query, unqualified_table_names

    adapter = make_adapter()
    queries = TPCHQueries().get_all_queries(seed=42, scale_factor=0.01)
    assert len(queries) == 22
    for number, sql in queries.items():
        native = translate_sql_query(sql, "redshift", source_dialect="netezza", identify=False, strict=True)
        bound = adapter.bind_external_query(native)
        assert '"lake".' in bound and unqualified_table_names(bound, "redshift") == [], number
        assert bound.replace('"lake".', "") == native, number
        assert adapter.bind_external_query(bound) == bound


def test_tpcds_queries_keep_cte_names_and_read_external_tables(make_adapter):
    from benchbox.core.tpcds.queries import TPCDSQueryManager
    from benchbox.utils.dialect_utils import translate_sql_query, unqualified_table_names

    adapter, manager = make_adapter(), TPCDSQueryManager()
    for number in (1, 2, 4, 14, 23, 39, 64, 75, 95):
        sql = manager.get_query(number, seed=42, scale_factor=1.0)
        native = translate_sql_query(sql, "redshift", source_dialect="netezza", identify=False, strict=True)
        for statement in filter(str.strip, native.split(";")):
            bound = adapter.bind_external_query(statement)
            assert '"lake".' in bound and unqualified_table_names(bound, "redshift") == [], number


def test_native_queries_are_sent_unchanged(make_adapter):
    sql = "select  O_ORDERKEY   from orders"
    assert make_adapter(table_mode="native").bind_external_query(sql) is sql


class ExplainingRedshift(FakeRedshift):
    def execute(self, sql, args: tuple = ()):
        if sql.startswith("EXPLAIN "):
            self.rows = [(f"reads {self.db.execute(sql.removeprefix('EXPLAIN ')).fetchone()[0]}",)]
        else:
            super().execute(sql, args)


def test_plan_capture_explains_the_external_table(make_adapter):
    session = _attached("orders", session=ExplainingRedshift())
    assert make_adapter().get_query_plan(session, "SELECT max(o_orderkey) FROM orders") == "reads 17"


def test_dry_run_previews_queries_on_the_external_schema(make_adapter, tmp_path):
    from benchbox.core.config import DatabaseConfig
    from benchbox.core.dryrun import DryRunExecutor
    from benchbox.utils.dialect_utils import unqualified_table_names

    executor = DryRunExecutor(tmp_path)
    with patch.object(executor, "_build_platform_adapter", return_value=make_adapter()):
        result = executor.execute_dry_run(
            BenchmarkConfig(
                name="tpch",
                display_name="TPC-H",
                scale_factor=0.01,
                test_execution_type="power",
                options={"enable_preflight_validation": False, "table_mode": "external"},
            ),
            SimpleNamespace(cpu_cores_physical=1, cpu_cores_logical=1, memory_total_gb=1.0),
            DatabaseConfig(type="redshift", name="redshift", options={"table_mode": "external"}),
        )

    assert result.queries
    for name, sql in result.queries.items():
        assert unqualified_table_names(sql, "redshift") == [] and '"lake".' in sql, name


def test_binding_time_is_not_counted_as_query_time(make_adapter, monkeypatch):
    now = [100.0]
    monkeypatch.setattr("benchbox.utils.clock.perf_counter", lambda: now[0])
    adapter, session = make_adapter(), _attached("orders")
    bind, execute = adapter.bind_external_query, session.execute

    def slow_bind(sql):
        now[0] += 5.0
        return bind(sql)

    def timed_execute(sql, args=()):
        now[0] += 0.25
        execute(sql, args)

    adapter.bind_external_query, session.execute = slow_bind, timed_execute
    clock = ConversionClock().start()
    try:
        result = _run(adapter, session, "SELECT o_orderkey FROM orders")
    finally:
        excluded = clock.finish()

    assert result["execution_time_seconds"] == pytest.approx(0.25)
    assert excluded == pytest.approx(5.0)


def test_external_schema_defaults_to_the_schema_with_external_suffix(make_adapter, tmp_path):
    adapter = make_adapter(external_schema=None, schema="sales")
    session = _attached()
    session.register("sales_external", "orders", "s3://owner/orders", PARQUET_INPUT, {}, "SELECT 23 AS o_orderkey")

    assert adapter.create_external_tables(Orders(), session, tmp_path)[0] == {"orders": 1}
    assert _run(adapter, session, "SELECT o_orderkey FROM orders")["first_row"] == (23,)


def test_operation_benchmarks_are_refused(make_adapter):
    from benchbox.core.write_primitives.benchmark import WritePrimitivesBenchmark

    with pytest.raises(ConfigurationError, match="read-only"):
        make_adapter().run_enhanced_benchmark(WritePrimitivesBenchmark(scale_factor=0.01))


def test_a_statistics_request_is_refused(make_adapter):
    session = _attached("orders")
    with pytest.raises(ConfigurationError, match="read-only"):
        make_adapter().gather_statistics(session, ["orders"])
    assert session.writes == []


def test_attach_records_mixed_formats(make_adapter, tmp_path):
    session = _attached("orders")
    session.register("lake", "lineitem", "s3://owner/lineitem", "", {"table_type": "DELTA"}, "SELECT 1")
    benchmark = Orders()
    benchmark.get_schema = lambda: {"orders": {}, "lineitem": {}}
    adapter = make_adapter()

    adapter.create_external_tables(benchmark, session, tmp_path)

    assert adapter.external_format == "mixed"


def test_create_refuses_sources_of_mixed_formats_before_uploading(creating, tmp_path):
    _make_real_iceberg_table(tmp_path / "lineitem")
    benchmark = Orders({"orders": [_parquet(tmp_path / "a", 17)], "lineitem": [tmp_path / "lineitem"]})
    benchmark.get_schema = lambda: {"orders": {}, "lineitem": {}}

    with pytest.raises(ValueError, match="must all use one format"):
        creating.adapter.create_external_tables(benchmark, creating.session, tmp_path)
    assert creating.s3.uploaded == [] and creating.session.catalog == {}


def test_a_cte_named_after_a_table_stays_unqualified(make_adapter):
    result = _run(
        make_adapter(),
        _attached("orders"),
        "WITH orders AS (SELECT o_orderkey + 1 AS o_orderkey FROM orders) SELECT max(o_orderkey) FROM orders",
    )
    assert result["status"] == "SUCCESS", result
    assert result["first_row"] == (18,)


def test_create_replaces_a_table_of_this_benchmark_at_another_scale(creating, tmp_path):
    adapter, session = creating.adapter, creating.session
    adapter.create_external_tables(Orders({"orders": [_parquet(tmp_path / "a", 17)]}), session, tmp_path)
    before = session.catalog["lake", "orders"][0]
    scaled = Orders({"orders": [_parquet(tmp_path / "b", 23)]})
    scaled.scale_factor = 10.0

    adapter.create_external_tables(scaled, session, tmp_path)

    assert session.catalog["lake", "orders"][0] != before


def test_create_refuses_an_upload_folder_that_has_no_manifest(creating, tmp_path):
    adapter, session = creating.adapter, creating.session
    adapter.create_external_tables(Orders({"orders": [_parquet(tmp_path / "a", 17)]}), session, tmp_path)
    for path in creating.s3.root.rglob("_benchbox.json"):
        path.unlink()
    catalog, uploads = dict(session.catalog), len(creating.s3.uploaded)

    with pytest.raises(ValueError, match="will not replace the external table.*orders"):
        adapter.create_external_tables(Orders({"orders": [_parquet(tmp_path / "b", 23)]}), session, tmp_path)

    assert (session.catalog, len(creating.s3.uploaded)) == (catalog, uploads)


def test_bare_text_gets_the_length_redshift_reports_for_it():
    assert RedshiftAdapter._map_external_column_type("VARCHAR") == "VARCHAR(256)"
    assert RedshiftAdapter._map_external_column_type("VARCHAR(25)") == "VARCHAR(25)"


def test_create_repoints_an_iceberg_table_whose_metadata_location_is_stale(creating, tmp_path):
    adapter, session = creating.adapter, creating.session
    source = tmp_path / "a"
    source.mkdir()
    _make_real_iceberg_table(source / "orders")
    benchmark = Orders({"orders": [source / "orders"]})
    adapter.create_external_tables(benchmark, session, tmp_path)
    properties = creating.glue.tables["orders"]["Parameters"]
    current = properties["metadata_location"]
    properties["metadata_location"] = current.replace(".metadata.json", "-old.metadata.json")
    session.register("lake", "orders", session.catalog["lake", "orders"][0], "", properties, "SELECT 17 AS o_orderkey")

    adapter.create_external_tables(benchmark, session, tmp_path)

    assert creating.glue.updates == ["orders"]
    assert creating.glue.tables["orders"]["Parameters"]["metadata_location"] == current


def test_create_registers_nothing_when_the_second_table_has_no_columns(creating, tmp_path):
    tables = {name: [_parquet(tmp_path / name, 17)] for name in ("lineitem", "orders")}
    benchmark = Orders(tables)
    columns = benchmark.get_schema()["orders"]
    benchmark.get_schema = lambda: {"lineitem": columns}

    with pytest.raises(ValueError, match="orders"):
        creating.adapter.create_external_tables(benchmark, creating.session, tmp_path)

    assert creating.session.catalog == {}


def _run_fresh_or_reused(creating, benchmark) -> None:
    adapter, drop = creating.adapter, Mock()
    adapter.__dict__.update(
        check_server_database_exists=lambda **_: True,
        _create_direct_connection=lambda **_: creating.session,
        close_connection=lambda *_: None,
        _get_existing_tables=lambda *_: [],
        relation_objects=lambda *_: [],
        unlisted_objects_in_database=lambda *_: [],
        _validate_database_tunings=lambda **_: SimpleNamespace(is_valid=True, errors=[], warnings=[]),
        drop_database=drop,
        reset_database_in_place=drop,
    )
    adapter.benchmark_instance = benchmark
    adapter.handle_existing_database()
    if adapter.database_was_reused:
        adapter._setup_reused_database_phases(benchmark, creating.session)
    else:
        adapter._setup_fresh_database_phases(benchmark, creating.session, None)
    drop.assert_not_called()


def test_an_external_run_keeps_a_matching_table_and_refuses_a_foreign_one(creating, tmp_path):
    session, s3 = creating.session, creating.s3
    benchmark = Orders({"orders": [_parquet(tmp_path / "a", 17)]})
    benchmark.output_dir = tmp_path / "a"

    _run_fresh_or_reused(creating, benchmark)
    created, uploads = dict(session.catalog), len(s3.uploaded)
    _run_fresh_or_reused(creating, benchmark)
    assert (session.catalog, len(s3.uploaded)) == (created, uploads)

    session.register("lake", "orders", "s3://owner/orders", PARQUET_INPUT, {}, "SELECT 1")
    foreign = dict(session.catalog)
    with pytest.raises(ValueError, match="(?i)orders"):
        _run_fresh_or_reused(creating, benchmark)
    assert (session.catalog, len(s3.uploaded)) == (foreign, uploads)


@pytest.mark.parametrize("setting", ["row handling", "partitioned"])
def test_a_redshift_table_read_another_way_is_replaced_only_with_proof(creating, tmp_path, setting):
    session, s3 = creating.session, creating.s3
    benchmark = Orders({"orders": [_parquet(tmp_path / "a", 17)]})
    creating.adapter.create_external_tables(benchmark, session, tmp_path)

    def change():
        if setting == "partitioned":
            session.part_keys = 1
            return
        location, input_format, parameters = session.catalog["lake", "orders"]
        changed = json.dumps(json.loads(parameters) | {"invalid_char_handling": "DROP_ROW"})
        session.catalog["lake", "orders"] = (location, input_format, changed)

    executed = len(session.writes)
    creating.adapter.create_external_tables(benchmark, session, tmp_path)
    assert not any("TABLE" in sql for sql in session.writes[executed:])

    change()
    executed = len(session.writes)
    creating.adapter.create_external_tables(benchmark, session, tmp_path)
    assert any(sql.startswith("DROP TABLE") for sql in session.writes[executed:])
    session.part_keys = 0

    change()
    for path in (s3.root).rglob("_benchbox.json"):
        path.unlink()
    catalog, executed = dict(session.catalog), len(session.writes)
    with pytest.raises(ValueError, match="(?i)orders"):
        creating.adapter.create_external_tables(benchmark, session, tmp_path)
    assert session.catalog == catalog
    assert not any("TABLE" in sql for sql in session.writes[executed:])


def _redshift_files(form: str, root: Path) -> list:
    folder = root / "orders"
    if form == "one file":
        return [_parquet(folder, 17)]
    if form == "shards":
        first, second = _parquet(folder, 17), folder / "orders_2.parquet"
        shutil.copyfile(first, second)
        return [first, second]
    if form == "delta folder":
        import deltalake
        import pyarrow as pa

        deltalake.write_deltalake(str(folder), pa.table({"o_orderkey": pa.array([17], pa.int64())}))
        return [folder]
    _make_real_iceberg_table(folder)
    return [folder]


@pytest.mark.parametrize("form", ["one file", "shards", "delta folder", "iceberg folder"])
def test_an_unchanged_redshift_rerun_keeps_the_table_for_every_source_form(creating, tmp_path, form):
    session = creating.session
    benchmark = Orders({"orders": _redshift_files(form, tmp_path)})
    creating.adapter.create_external_tables(benchmark, session, tmp_path)
    writes, updates = len(session.writes), len(creating.glue.updates)

    creating.adapter.create_external_tables(benchmark, session, tmp_path)

    assert not any("TABLE" in sql for sql in session.writes[writes:])
    assert len(creating.glue.updates) == updates
