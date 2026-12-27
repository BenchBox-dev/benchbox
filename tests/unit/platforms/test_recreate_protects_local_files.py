from __future__ import annotations

import importlib.util
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from benchbox.core.platform_registry import PlatformRegistry

pytestmark = [pytest.mark.medium, pytest.mark.unit]

_SCHEMA = {
    "nation": {"name": "nation", "columns": [{"name": "n_key", "type": "INTEGER"}]},
    "region": {"name": "region", "columns": [{"name": "r_key", "type": "INTEGER"}]},
}


class _Benchmark:
    def __init__(self, data_dir):
        self.tables = {name: data_dir / f"{name}.tbl" for name in _SCHEMA}
        for path in self.tables.values():
            path.write_text("1|\n2|\n")

    def get_schema(self):
        return _SCHEMA

    def get_create_tables_sql(self, **_options):
        return "".join(
            f"CREATE TABLE {name} ({table['columns'][0]['name']} INTEGER);\n" for name, table in _SCHEMA.items()
        )


@pytest.fixture
def runs_dir(tmp_path, monkeypatch):
    path = tmp_path / "runs"
    path.mkdir()
    monkeypatch.setattr("benchbox.utils.path_utils.resolve_benchmark_runs_dir", lambda: path)
    return path


def _forced_load(platform, tmp_path, options):
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    adapter = PlatformRegistry.get_adapter_class(platform).from_config(
        {"benchmark": "tpch", "scale_factor": 0.01, "force_recreate": True, **options}
    )
    benchmark = _Benchmark(data)
    adapter.benchmark_instance = benchmark
    connection = adapter.create_connection()
    try:
        adapter.create_schema(benchmark, connection)
        adapter.load_data(benchmark, connection, data)
        if platform == "sqlite":
            connection.execute("ANALYZE")
            connection.commit()
    finally:
        adapter.close_connection(connection)
    return adapter


def _sql(connect, *statements):
    with closing(connect()) as connection:
        for statement in statements[:-1]:
            connection.execute(statement)
        rows = connection.execute(statements[-1]).fetchall()
        getattr(connection, "commit", lambda: None)()
    return rows


def _twice_then_refused(platform, tmp_path, options, add_unrelated, survives, named):
    _forced_load(platform, tmp_path, options)
    _forced_load(platform, tmp_path, options)
    add_unrelated()
    with pytest.raises(RuntimeError, match=named):
        _forced_load(platform, tmp_path, options)
    assert survives()


@pytest.mark.parametrize(
    ("statements", "named"),
    [
        (("CREATE TABLE payroll (id INTEGER)",), "payroll"),
        (("CREATE VIEW payroll_report AS SELECT 1",), "view payroll_report"),
        (("CREATE TRIGGER audit AFTER INSERT ON nation BEGIN SELECT 1; END",), "trigger audit"),
    ],
)
def test_sqlite_forced_reruns(tmp_path, runs_dir, statements, named):
    path = runs_dir / "bench.db"
    kind = statements[0].split()[1].lower()

    def survives():
        return _sql(lambda: sqlite3.connect(path), f"SELECT count(*) FROM sqlite_master WHERE type = '{kind}'")[0][0]

    _twice_then_refused(
        "sqlite",
        tmp_path,
        {"database_path": str(path)},
        lambda: _sql(lambda: sqlite3.connect(path), *statements, "SELECT 1"),
        survives,
        named,
    )


@pytest.mark.parametrize(
    ("statement", "catalog_query", "named"),
    [
        ("CREATE TABLE payroll (id INTEGER)", "FROM duckdb_tables() WHERE table_name = 'payroll'", "payroll"),
        ("CREATE MACRO raise_pay(x) AS x * 2", "FROM duckdb_functions() WHERE function_name = 'raise_pay'", "macro"),
        ("CREATE SEQUENCE payroll_ids", "FROM duckdb_sequences() WHERE sequence_name = 'payroll_ids'", "sequence"),
    ],
)
def test_duckdb_forced_reruns(tmp_path, runs_dir, statement, catalog_query, named):
    duckdb = pytest.importorskip("duckdb")
    path = runs_dir / "bench.duckdb"

    _twice_then_refused(
        "duckdb",
        tmp_path,
        {"database_path": str(path)},
        lambda: _sql(lambda: duckdb.connect(str(path)), statement, "SELECT 1"),
        lambda: _sql(lambda: duckdb.connect(str(path)), f"SELECT count(*) {catalog_query}")[0][0],
        named,
    )


def _ducklake_options(directory, **options):
    return {
        "catalog": "duckdb",
        "metadata_path": str(directory / "cat.ducklake"),
        "data_path": str(directory / "lake"),
        **options,
    }


def _ducklake_sql(options, *statements):
    import duckdb

    with closing(duckdb.connect()) as connection:
        connection.execute("LOAD ducklake")
        connection.execute(f"ATTACH 'ducklake:{options['metadata_path']}' AS lake (DATA_PATH '{options['data_path']}')")
        for statement in statements:
            rows = connection.execute(statement).fetchall()
    return rows


def _require_ducklake(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    try:
        with closing(duckdb.connect()) as connection:
            connection.execute("INSTALL ducklake")
            connection.execute("LOAD ducklake")
    except duckdb.Error as error:
        pytest.skip(f"ducklake extension unavailable: {error}")


@pytest.mark.parametrize(
    ("statements", "query", "named"),
    [
        (
            ("CREATE SCHEMA lake.hr", "CREATE TABLE lake.hr.nation (id INTEGER)"),
            "SELECT count(*) FROM lake.hr.nation",
            r"hr\.nation",
        ),
        (
            ("CREATE VIEW lake.main.payroll_view AS SELECT 1",),
            "SELECT count(*) FROM lake.main.payroll_view",
            "view main.payroll_view",
        ),
    ],
)
def test_ducklake_forced_reruns(tmp_path, runs_dir, statements, query, named):
    _require_ducklake(tmp_path)
    options = _ducklake_options(runs_dir)

    _twice_then_refused(
        "ducklake",
        tmp_path,
        options,
        lambda: _ducklake_sql(options, *statements),
        lambda: _ducklake_sql(options, query),
        named,
    )


def test_ducklake_keeps_files_its_catalog_does_not_own(tmp_path, runs_dir):
    _require_ducklake(tmp_path)
    options = _ducklake_options(runs_dir)
    mine = runs_dir / "lake" / "mine.parquet"
    backup = runs_dir / "cat.ducklake-my-backup"

    def add_unrelated():
        mine.write_text("mine")
        backup.write_text("mine")

    _twice_then_refused("ducklake", tmp_path, options, add_unrelated, mine.exists, "file mine.parquet")
    mine.unlink()
    _forced_load("ducklake", tmp_path, options)
    assert backup.exists()


@pytest.mark.parametrize(
    ("family", "leftovers"),
    [
        (
            "tpch",
            (
                "CREATE TABLE test_simple (id INTEGER)",
                "CREATE TABLE sketch_ops_topk (id INTEGER)",
                "CREATE TABLE bulk_load_upsert_stage (id INTEGER)",
                "CREATE VIEW orders_view AS SELECT 1",
            ),
        ),
        ("tpcds", ("CREATE TABLE s_purchase (id INTEGER)", "CREATE TABLE s_inventory (id INTEGER)")),
        ("metadata_primitives", ("CREATE TABLE benchbox_acl_mutation_test (id INTEGER)",)),
    ],
)
def test_a_forced_run_replaces_what_an_interrupted_run_left(tmp_path, runs_dir, monkeypatch, family, leftovers):
    monkeypatch.setattr(_Benchmark, "get_data_source_benchmark", lambda _self: family, raising=False)
    path = runs_dir / "bench.db"
    options = {"database_path": str(path)}
    _forced_load("sqlite", tmp_path, options)
    _sql(lambda: sqlite3.connect(path), *leftovers, "SELECT 1")

    _forced_load("sqlite", tmp_path, options)

    names = {row[0] for row in _sql(lambda: sqlite3.connect(path), "SELECT name FROM sqlite_master")}
    assert set(_SCHEMA) <= names
    assert not names & {statement.split()[2] for statement in leftovers}


def test_uncommitted_ducklake_files_block_a_forced_run_only_outside_the_output_directory(tmp_path, runs_dir):
    _require_ducklake(tmp_path)
    inside, outside = runs_dir / "inside", tmp_path / "outside"
    for directory in (inside, outside):
        directory.mkdir()
        options = _ducklake_options(directory, data_path=str(directory / "lake"))
        _forced_load("ducklake", tmp_path, options)
        leftover = directory / "lake" / "main" / "nation" / "ducklake-01a2b3c4.parquet"
        leftover.parent.mkdir(parents=True, exist_ok=True)
        leftover.write_text("uncommitted")

    _forced_load("ducklake", tmp_path, _ducklake_options(inside, data_path=str(inside / "lake")))
    with pytest.raises(RuntimeError, match="ducklake-01a2b3c4.parquet"):
        _forced_load("ducklake", tmp_path, _ducklake_options(outside, data_path=str(outside / "lake")))
    assert (outside / "lake" / "main" / "nation" / "ducklake-01a2b3c4.parquet").exists()


def test_an_unreadable_ducklake_catalog_keeps_a_data_folder_outside_the_output_directory(tmp_path, runs_dir):
    pytest.importorskip("duckdb")
    mine = tmp_path / "lake" / "mine.parquet"
    mine.parent.mkdir()
    mine.write_text("mine")
    (runs_dir / "cat.ducklake").write_bytes(b"not a catalog" * 100)

    with pytest.raises(RuntimeError, match="outside the BenchBox output directory"):
        _forced_load("ducklake", tmp_path, _ducklake_options(runs_dir, data_path=str(tmp_path / "lake")))

    assert mine.exists()


def test_the_postgres_ducklake_catalog_refuses_other_schemas_and_views(tmp_path):
    adapter = PlatformRegistry.get_adapter_class("ducklake").from_config(
        {
            "benchmark": "tpch",
            "scale_factor": 0.01,
            "catalog": "postgres",
            "pg_database": "bench",
            "data_path": str(tmp_path / "lake"),
            "force_recreate": True,
        }
    )
    adapter.benchmark_instance = _Benchmark(tmp_path)
    executed = []

    def execute(statement):
        executed.append(statement)
        if "duckdb_views" in statement:
            rows = [("main", "payroll_view")]
        else:
            rows = [("main", "nation"), ("hr", "region")]
        return SimpleNamespace(fetchall=lambda: rows)

    with pytest.raises(RuntimeError, match=r"hr\.region, view main\.payroll_view"):
        adapter._resolve_postgres_catalog_reuse(SimpleNamespace(execute=execute))

    assert not [statement for statement in executed if statement.startswith("DROP")]


@pytest.mark.parametrize("platform", ["datafusion", "polars"])
def test_dataframe_engine_working_directory_forced_reruns(tmp_path, runs_dir, platform):
    pytest.importorskip(platform)
    directory = runs_dir / "working"
    notes = directory / "notes.txt"
    theirs = directory / "payroll.parquet"

    def add_unrelated():
        notes.write_text("mine")
        theirs.write_text("mine")

    _twice_then_refused(
        platform,
        tmp_path,
        {"working_dir": str(directory)},
        add_unrelated,
        lambda: notes.exists() and theirs.exists(),
        r"notes\.txt, payroll\.parquet",
    )


def test_a_working_directory_override_never_redirects_the_removal(tmp_path, runs_dir):
    pytest.importorskip("datafusion")
    theirs = tmp_path / "theirs"
    theirs.mkdir()
    (theirs / "payroll.parquet").write_text("mine")
    adapter = PlatformRegistry.get_adapter_class("datafusion").from_config(
        {"benchmark": "tpch", "scale_factor": 0.01, "working_dir": str(runs_dir / "own")}
    )

    adapter.drop_database(working_dir=str(theirs))

    assert (theirs / "payroll.parquet").exists()


@pytest.mark.skipif(importlib.util.find_spec("chdb") is None, reason="chdb is not installed")
def test_clickhouse_local_forced_reruns(tmp_path, runs_dir):
    from benchbox.platforms.clickhouse.client import ClickHouseLocalClient

    path = runs_dir / "bench.chdb"
    options = {"database_path": str(path)}

    def sql(*statements):
        client = ClickHouseLocalClient(db_path=str(path))
        try:
            for statement in statements:
                rows = client.execute(statement)
        finally:
            client.disconnect()
        return rows

    _twice_then_refused(
        "clickhouse-local",
        tmp_path,
        options,
        lambda: sql("CREATE DATABASE hr", "CREATE TABLE hr.payroll (id Int32) ENGINE = Log"),
        lambda: sql("SELECT count() FROM system.tables WHERE database = 'hr'")[0][0],
        r"hr\.payroll",
    )

    sql("DROP DATABASE hr")
    notes = path / "notes.txt"
    notes.write_text("mine")
    with pytest.raises(RuntimeError, match=r"notes\.txt"):
        _forced_load("clickhouse-local", tmp_path, options)
    assert notes.exists()


@pytest.mark.skipif(importlib.util.find_spec("chdb") is None, reason="chdb is not installed")
def test_a_clickhouse_local_listing_error_is_not_read_as_empty():
    adapter = PlatformRegistry.get_adapter_class("clickhouse-local").from_config(
        {"benchmark": "tpch", "scale_factor": 0.01}
    )

    def fail(_statement):
        raise RuntimeError("listing denied")

    with pytest.raises(RuntimeError, match="listing denied"):
        adapter._get_existing_tables(SimpleNamespace(execute=fail))
