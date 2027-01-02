from __future__ import annotations

import sqlite3
from contextlib import ExitStack, closing, contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from benchbox.core.platform_config import get_platform_config
from benchbox.core.platform_registry import PlatformRegistry
from benchbox.platforms.base.models import DatabaseValidationResult
from benchbox.platforms.base.validation import SchemaValidator, unrelated_unlisted_objects

pytestmark = [pytest.mark.medium, pytest.mark.unit]

DROPPING = ("trino", "presto", "starrocks", "redshift")
PLATFORMS = (*DROPPING, "databricks", "firebolt")
_DESTRUCTIVE = ("DROP", "TRUNCATE")


class _Server:
    autocommit = True

    def __init__(self, tables=("lineitem",), *, deny=False, deny_existence=False):
        self.tables = list(tables)
        self.deny = deny
        self.deny_existence = deny_existence
        self.sql: list[str] = []

    def connect(self, *args, **kwargs):
        if self.deny_existence and "account_name" in kwargs:
            raise PermissionError("existence check denied")
        return self

    def cursor(self, *args, **kwargs):
        return _Cursor(self)

    def close(self):
        pass

    def commit(self):
        pass

    def rollback(self):
        pass

    def set_isolation_level(self, level):
        pass

    def destructive(self):
        return [query for query in self.sql if query.startswith(_DESTRUCTIVE)]


class _Cursor:
    def __init__(self, server):
        self.server = server
        self.query = ""

    def execute(self, query, *args):
        self.query = " ".join(str(query).split())
        self.server.sql.append(self.query)
        upper = self.query.upper()
        listing = upper.startswith("SHOW TABLES") or "INFORMATION_SCHEMA.TABLES" in upper
        if self.server.deny and listing:
            raise PermissionError("metadata inspection denied")
        existence = ("SHOW SCHEMAS", "SHOW DATABASES", "SCHEMA_NAME", "DATABASE_NAME", "PG_DATABASE")
        if self.server.deny_existence and any(marker in upper for marker in existence):
            raise PermissionError("existence check denied")

    def fetchone(self):
        return ("shared",)

    def fetchall(self):
        upper = self.query.upper()
        if "PG_CLASS" in upper:
            return []
        if "SHOW CATALOGS" in upper:
            return [("hive",), ("main",)]
        if "SHOW DATABASES" in upper or "SHOW SCHEMAS" in upper:
            return [("shared",)]
        if upper.startswith("SHOW TABLES IN MAIN."):
            return [("shared", table, False) for table in self.server.tables]
        if "MAIN.INFORMATION_SCHEMA.TABLES" in upper:
            return [(table, "MANAGED") for table in self.server.tables]
        if upper.startswith("SHOW TABLES") or "INFORMATION_SCHEMA.TABLES" in upper:
            return [(table,) for table in self.server.tables]
        return []

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _fields(name):
    if name == "firebolt":
        return {"client_id": "i", "client_secret": "s", "account_name": "a", "compute_resource": "e", "url": None}
    if name == "databricks":
        return {"server_hostname": "h", "http_path": "/x", "access_token": "t", "catalog": "main", "schema": "shared"}
    return {"host": "h", "username": "u", "password": "p", "catalog": "hive", "schema": "shared"}


def _drivers(server):
    import benchbox.platforms.firebolt as firebolt
    import benchbox.platforms.presto as presto
    import benchbox.platforms.redshift as redshift
    import benchbox.platforms.starrocks.setup as starrocks
    import benchbox.platforms.trino as trino

    driver = MagicMock()
    driver.connect = driver.dbapi.connect = server.connect
    stack = ExitStack()
    for module, attr in ((trino, "trino"), (presto, "prestodb"), (starrocks, "pymysql")):
        stack.enter_context(patch.object(module, attr, driver))
    stack.enter_context(patch.object(firebolt, "firebolt_connect", server.connect))
    stack.enter_context(patch.object(redshift, "redshift_connector", MagicMock()))
    stack.enter_context(patch.object(redshift, "get_dependency_group_packages", lambda platform: []))
    return stack


def _adapter(name, server, **options):
    config = {"benchmark": "tpch", "scale_factor": 0.01, "database": "shared", **_fields(name), **options}
    adapter = PlatformRegistry.get_adapter_class(name).from_config(config)
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"lineitem": {}})
    if name == "databricks":
        adapter.disable_result_cache = False
    if name == "redshift":
        adapter._resolve_connect_timeout = lambda: 10
        adapter._connect_with_driver = server.connect
    if name in ("databricks", "redshift"):
        adapter._create_admin_connection = server.connect
    return adapter


@pytest.mark.parametrize("name", [*DROPPING, "firebolt"])
def test_forced_recreate_refuses_and_names_unrelated_tables(name):
    server = _Server(tables=("lineitem", "payroll"))
    with _drivers(server):
        adapter = _adapter(name, server, force_recreate=True)
        with pytest.raises(RuntimeError, match="do not belong to this benchmark \\(payroll\\)"):
            adapter.handle_existing_database()
    assert server.destructive() == []


@pytest.mark.parametrize("name", DROPPING)
def test_the_explicit_option_permits_deleting_unrelated_tables(name):
    server = _Server(tables=("lineitem", "payroll"))
    with _drivers(server):
        adapter = _adapter(name, server, force_recreate=True, drop_unrelated_tables=True)
        adapter.handle_existing_database()
    assert server.destructive()


@pytest.mark.parametrize("options", [{}, {"drop_unrelated_tables": True}])
def test_databricks_resets_only_the_benchmarks_tables(options):
    server = _Server(tables=("lineitem", "payroll"))
    with _drivers(server):
        _adapter("databricks", server, force_recreate=True, **options).handle_existing_database()
    assert server.destructive() == ["TRUNCATE TABLE main.shared.`lineitem`"]


@pytest.mark.parametrize("options", [{}, {"drop_unrelated_tables": True}])
def test_firebolt_cloud_never_drops_a_database_it_cannot_create(options):
    server = _Server()
    with _drivers(server):
        adapter = _adapter("firebolt", server, force_recreate=True, **options)
        with pytest.raises(RuntimeError, match="create it again"):
            adapter.handle_existing_database()
    assert server.destructive() == []


@pytest.mark.parametrize("name", DROPPING)
def test_forced_recreate_of_a_benchmark_only_database_still_replaces_it(name):
    server = _Server(tables=("lineitem", "benchbox_database_marker", "benchbox_tuning_metadata"))
    with _drivers(server):
        adapter = _adapter(name, server, force_recreate=True)
        adapter.handle_existing_database()
        once = server.destructive()
        adapter.handle_existing_database()
    assert once
    assert server.destructive() == once


@pytest.mark.parametrize("name", [*DROPPING, "firebolt"])
def test_forced_recreate_stops_when_the_tables_cannot_be_listed(name):
    server = _Server(deny=True)
    with _drivers(server):
        adapter = _adapter(name, server, force_recreate=True)
        with pytest.raises(RuntimeError, match="Could not check which tables.*denied"):
            adapter.handle_existing_database()
    assert server.destructive() == []


@pytest.mark.parametrize("name", PLATFORMS)
def test_forced_recreate_stops_when_existence_cannot_be_checked(name):
    server = _Server(deny_existence=True)
    with _drivers(server):
        adapter = _adapter(name, server, force_recreate=True)
        with pytest.raises(RuntimeError, match="Could not check whether database.*denied"):
            adapter.handle_existing_database()
    assert server.destructive() == []


def test_a_denied_bigquery_existence_check_stops_every_run():
    adapter = PlatformRegistry.get_adapter_class("bigquery").from_config(
        {"benchmark": "tpch", "scale_factor": 0.01, "project_id": "p", "dataset_id": "shared"}
    )
    adapter._create_admin_client = MagicMock(side_effect=PermissionError("denied"))
    for force_recreate in (False, True):
        adapter.force_recreate = force_recreate
        with pytest.raises(RuntimeError, match="Could not check whether database.*denied"):
            adapter.check_server_database_exists()


_NO_DROP = (
    "athena-spark",
    "emr-serverless",
    "glue",
    "dataproc",
    "dataproc-serverless",
    "fabric-spark",
    "fabric-lakehouse",
    "fabric_dw",
    "quanton",
    "synapse-spark",
)


@pytest.mark.parametrize("name", _NO_DROP)
def test_platforms_that_cannot_drop_refuse_a_forced_run(name):
    cls = PlatformRegistry.get_adapter_class(name)
    adapter = cls.__new__(cls)
    adapter.force_recreate = True
    adapter.database = "shared"
    with pytest.raises(RuntimeError, match="does not support --force datagen"):
        adapter.create_connection()


def test_forced_dry_run_neither_inspects_nor_drops():
    server = _Server(deny=True)
    with _drivers(server):
        adapter = _adapter("trino", server, force_recreate=True)
        adapter.dry_run_mode = True
        adapter.handle_existing_database()
    assert server.sql == []


@pytest.mark.parametrize("name", [*DROPPING, "firebolt"])
def test_unforced_replacement_with_an_unrelated_table_issues_no_destructive_sql(name):
    server = _Server(tables=("lineitem", "payroll"))
    with _drivers(server):
        adapter = _adapter(name, server)
        adapter._validate_database_compatibility = lambda **_: DatabaseValidationResult(
            is_valid=False, can_reuse=False, issues=["stale"], warnings=[], foreign_tables=("payroll",)
        )
        with pytest.raises(RuntimeError, match="payroll"):
            adapter.handle_existing_database()
    assert server.destructive() == []


def test_the_option_reaches_the_adapter_through_the_platform_config():
    database_config = SimpleNamespace(
        type="trino",
        name="Trino",
        connection_string=None,
        options={"force_recreate": True, "drop_unrelated_tables": True},
        model_dump=lambda **_: {"type": "trino", "name": "Trino"},
    )
    platform_config = get_platform_config(database_config, None, benchmark_name="tpch", scale_factor=0.01)
    adapter = PlatformRegistry.get_adapter_class("trino").from_config({**_fields("trino"), **platform_config})
    assert adapter.force_recreate and adapter.drop_unrelated_tables


@pytest.fixture
def runs_dir(tmp_path, monkeypatch):
    path = tmp_path / "runs"
    path.mkdir()
    monkeypatch.setattr("benchbox.utils.path_utils.resolve_benchmark_runs_dir", lambda: path)
    return path


def _validator(family="tpch", tables=("lineitem", "orders"), **adapter):
    benchmark = SimpleNamespace(
        get_schema=lambda: {name: {} for name in tables}, get_data_source_benchmark=lambda: family
    )
    return SchemaValidator(SimpleNamespace(benchmark_instance=benchmark, **adapter), {})


@pytest.mark.parametrize(
    ("validator", "own"),
    [
        (_validator(load_staging_suffix="_staging"), {"lineitem_staging", "orders_staging"}),
        (
            _validator("tpcdi", ("dimtrade",)),
            {
                "tpcdi_src_trade",
                "dimtrade__shadow",
                "dimtrade__shadow__declared",
                "dimtrade__shadow__typed",
                "dimtrade__previous",
            },
        ),
        (
            _validator("metadata_primitives"),
            {"benchbox_wide_200", "benchbox_catalog_0001", "benchbox_view_d3", "benchbox_acl_test_0002"},
        ),
    ],
    ids=["athena-staging", "tpcdi-working", "metadata-generated"],
)
def test_leftovers_of_an_interrupted_load_are_not_unrelated(validator, own):
    theirs = {"payroll", "payroll_staging", "payroll__shadow", "benchbox_catalog_notes"}
    assert validator.unrelated_tables(own | theirs) == theirs


def test_athena_declares_the_suffix_of_its_staging_tables():
    assert _validator(load_staging_suffix="").unrelated_tables({"lineitem_staging"}) == {"lineitem_staging"}
    adapter = PlatformRegistry.get_adapter_class("athena")
    assert _validator(load_staging_suffix=adapter.load_staging_suffix).unrelated_tables({"lineitem_staging"}) == set()


def test_only_leftover_benchbox_views_in_the_configured_schema_are_accepted():
    listed = ["public.orders_view", "hr.orders_view", "public.payroll_view", "public.lineitem"]
    adapter = _validator(schema="public", unlisted_objects_in_database=lambda _connection: listed).adapter
    assert unrelated_unlisted_objects(adapter, None) == {"hr.orders_view", "public.payroll_view", "public.lineitem"}


def _sqlite_adapter(path, **options):
    adapter = PlatformRegistry.get_adapter_class("sqlite").from_config(
        {
            "benchmark": "tpch",
            "scale_factor": 0.01,
            "database_path": str(path),
            "force_recreate": True,
            "timeout": 0.05,
            **options,
        }
    )
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"lineitem": {}})
    return adapter


def test_a_local_file_holding_unrelated_tables_is_kept(tmp_path, runs_dir):
    path = runs_dir / "shared.db"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE payroll (id INTEGER)")
    with pytest.raises(RuntimeError, match="payroll"):
        _sqlite_adapter(path).handle_existing_database(database_path=str(path))
    assert path.exists()


def test_a_corrupt_file_in_the_output_directory_is_rebuilt_with_force_alone(runs_dir):
    path = runs_dir / "corrupt.db"
    path.write_bytes(b"not a database" * 100)
    _sqlite_adapter(path).handle_existing_database(database_path=str(path))
    assert not path.exists()


@contextmanager
def _unreadable(path, problem):
    if problem == "corrupt":
        path.write_bytes(b"not a database" * 100)
        yield
        return
    with closing(sqlite3.connect(path, isolation_level=None)) as holder:
        holder.execute("CREATE TABLE payroll (id INTEGER)")
        holder.execute("BEGIN EXCLUSIVE")
        yield


@pytest.mark.parametrize("problem", ["corrupt", "locked"])
def test_an_uninspectable_file_outside_the_output_directory_is_left_unchanged(tmp_path, runs_dir, problem):
    path = tmp_path / "mine.db"
    with _unreadable(path, problem):
        before = path.read_bytes()
        with pytest.raises(RuntimeError, match="Could not inspect.*drop_unrelated_tables=true"):
            _sqlite_adapter(path).handle_existing_database(database_path=str(path))
        assert path.read_bytes() == before


def test_the_option_deletes_an_uninspectable_file_outside_the_output_directory(tmp_path, runs_dir):
    path = tmp_path / "mine.db"
    path.write_bytes(b"not a database" * 100)
    _sqlite_adapter(path, drop_unrelated_tables=True).handle_existing_database(database_path=str(path))
    assert not path.exists()


def _ducklake_adapter(directory, tables, **options):
    adapter = PlatformRegistry.get_adapter_class("ducklake").from_config(
        {
            "benchmark": "tpch",
            "scale_factor": 0.01,
            "catalog": "sqlite",
            "metadata_path": str(directory / "catalog.sqlite"),
            "data_path": str(directory / "data"),
            "force_recreate": True,
            **options,
        }
    )
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"lineitem": {}})
    if tables is None:
        adapter.metadata_path.write_bytes(b"not a database" * 100)
        return adapter
    with closing(sqlite3.connect(adapter.metadata_path)) as connection, connection:
        connection.execute("CREATE TABLE ducklake_schema (schema_id BIGINT, schema_name VARCHAR)")
        connection.execute("INSERT INTO ducklake_schema VALUES (0, 'main')")
        for kind in ("table", "view"):
            connection.execute(
                f"CREATE TABLE ducklake_{kind} (schema_id BIGINT, {kind}_name VARCHAR, end_snapshot BIGINT)"
            )
        for name in ("data_file", "delete_file", "files_scheduled_for_deletion"):
            connection.execute(f"CREATE TABLE ducklake_{name} (path VARCHAR)")
        for table in tables:
            connection.execute("INSERT INTO ducklake_table VALUES (0, ?, NULL)", [table])
    return adapter


def test_forced_ducklake_catalog_reset_refuses_unrelated_tables(tmp_path, runs_dir):
    adapter = _ducklake_adapter(runs_dir, ("lineitem", "payroll"))
    with pytest.raises(RuntimeError, match="payroll"):
        adapter.handle_existing_database()
    assert adapter.metadata_path.exists()


def test_forced_ducklake_catalog_reset_replaces_a_benchmark_only_catalog(tmp_path, runs_dir):
    adapter = _ducklake_adapter(runs_dir, ("lineitem",))
    adapter.handle_existing_database()
    assert not adapter.metadata_path.exists()


def test_a_corrupt_ducklake_catalog_in_the_output_directory_is_rebuilt(runs_dir):
    adapter = _ducklake_adapter(runs_dir, None)
    adapter.handle_existing_database()
    assert not adapter.metadata_path.exists()


@pytest.mark.parametrize("problem", ["corrupt", "locked"])
def test_an_uninspectable_ducklake_catalog_outside_the_output_directory_is_left_unchanged(tmp_path, runs_dir, problem):
    adapter = _ducklake_adapter(tmp_path, None)
    adapter.metadata_path.unlink()
    with _unreadable(adapter.metadata_path, problem):
        before = adapter.metadata_path.read_bytes()
        with pytest.raises(RuntimeError, match="Could not inspect.*drop_unrelated_tables=true"):
            adapter.handle_existing_database()
        assert adapter.metadata_path.read_bytes() == before


def test_the_option_deletes_an_uninspectable_ducklake_catalog(tmp_path, runs_dir):
    adapter = _ducklake_adapter(tmp_path, None, drop_unrelated_tables=True)
    adapter.handle_existing_database()
    assert not adapter.metadata_path.exists()
