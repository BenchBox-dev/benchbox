from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from benchbox.core.write_primitives.benchmark import WritePrimitivesBenchmark
from benchbox.platforms.clickhouse.client import ClickHouseLocalClient

duckdb = pytest.importorskip("duckdb")
benchbox_datagen = pytest.importorskip("benchbox_datagen")
pytest.importorskip("chdb")

pytestmark = [pytest.mark.unit, pytest.mark.medium]

RESTORE_INSERT = "INSERT INTO update_ops_orders SELECT"
OPERATIONS = (
    "update_single_row_pk",
    "update_set_multiple_columns",
    "update_computed_column",
    "update_conditional_multi_column",
    "update_with_subquery",
    "update_with_case_expression",
    "update_with_aggregate",
    "update_returning",
)
SKIPPED = {
    "clickhouse": {"update_with_subquery", "update_with_aggregate", "update_returning"},
    "questdb": {"update_with_subquery", "update_with_aggregate", "update_returning"},
    "starrocks": {"update_returning"},
}
TABLES = ("region", "nation", "customer", "supplier", "part", "partsupp", "orders", "lineitem")
ROWS = "SELECT o_orderkey, o_totalprice, o_orderpriority FROM {} ORDER BY o_orderkey"


@pytest.fixture(scope="module")
def source(tmp_path_factory):
    directory = tmp_path_factory.mktemp("tpch")
    benchbox_datagen.write_tables("tpch", 0.01, directory, format="parquet", tables=list(TABLES))
    return directory


class _LightweightUpdateClient(ClickHouseLocalClient):
    def prepare_write(self, query):
        self.execute(
            "ALTER TABLE update_ops_orders MODIFY SETTING enable_block_number_column = 1, enable_block_offset_column = 1"
        )


def _duckdb(source, _client):
    connection = duckdb.connect()
    for table in TABLES:
        connection.execute(f"CREATE TABLE {table} AS SELECT * FROM '{source / (table + '.parquet')}'")
    return connection


def _clickhouse(source, client):
    for (table,) in client.execute("SHOW TABLES").fetchall():
        client.execute(f"DROP TABLE {table} SYNC")
    for table in TABLES:
        client.execute(
            f"CREATE TABLE {table} ENGINE = MergeTree ORDER BY tuple() "
            f"AS SELECT * FROM file('{source / (table + '.parquet')}', Parquet)"
        )
    return client


def _rows(connection, table):
    return [tuple(row) for row in connection.execute(ROWS.format(table)).fetchall()]


ENGINES = {"duckdb": _duckdb, "clickhouse": _clickhouse}


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    local = _LightweightUpdateClient(str(tmp_path_factory.mktemp("chdb")))
    yield local
    local.close()


def _all_rows(connection):
    query = "SELECT * FROM update_ops_orders ORDER BY o_orderkey"
    return [tuple(row) for row in connection.execute(query).fetchall()]


def _saved_rows(connection):
    return [tuple(row) for row in connection.execute("SELECT * FROM update_ops_orders_pre_write").fetchall()]


def _stage_awkward_rows(connection, engine, benchmark):
    benchmark.setup(connection, force=True, dialect=engine)
    for column, clickhouse_type in (
        ("o_comment", "String"),
        ("o_clerk", "String"),
        ("o_totalprice", "Decimal(15, 2)"),
    ):
        if engine == "clickhouse":
            connection.execute(f"ALTER TABLE update_ops_orders MODIFY COLUMN {column} Nullable({clickhouse_type})")
        else:
            connection.execute(f"ALTER TABLE update_ops_orders ALTER COLUMN {column} DROP NOT NULL")
    settings = " SETTINGS mutations_sync = 2" if engine == "clickhouse" else ""
    first, second, third = [row[0] for row in _all_rows(connection)[:3]]
    for assignment, key in (
        ("o_totalprice = 300000.07, o_orderpriority = '2-HIGH', o_comment = NULL, o_clerk = NULL", first),
        ("o_totalprice = NULL, o_shippriority = 7", second),
        ("o_totalprice = 0.03, o_orderpriority = '1-URGENT'", third),
    ):
        if engine == "clickhouse":
            connection.execute(f"ALTER TABLE update_ops_orders UPDATE {assignment} WHERE o_orderkey = {key}{settings}")
        else:
            connection.execute(f"UPDATE update_ops_orders SET {assignment} WHERE o_orderkey = {key}")


@pytest.mark.parametrize(
    ("engine", "operation_id"),
    [
        (engine, operation_id)
        for engine in ENGINES
        for operation_id in OPERATIONS
        if operation_id not in SKIPPED.get(engine, ())
    ],
)
def test_update_cleanup_restores_every_column_on_every_run(source, client, tmp_path, engine, operation_id):
    connection = ENGINES[engine](source, client)
    benchmark = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)
    _stage_awkward_rows(connection, engine, benchmark)
    original = _all_rows(connection)

    for _ in range(2):
        result = benchmark.execute_operation(operation_id, connection, platform_key=engine)

        assert (result.status, result.success, result.cleanup_success) == ("SUCCESS", True, True), result.error
        assert _all_rows(connection) == original
        assert _saved_rows(connection) == []


@pytest.mark.parametrize("recover", ["next_operation", "next_run", "setup", "reset"])
@pytest.mark.parametrize(
    ("after", "damage"),
    [
        (RESTORE_INSERT, "UPDATE update_ops_orders SET o_totalprice = o_totalprice + 0.01"),
        (RESTORE_INSERT, "DELETE FROM update_ops_orders WHERE o_orderkey = 1"),
        ("UPDATE update_ops_orders", "DELETE FROM update_ops_orders_pre_write"),
    ],
    ids=["altered", "lost", "saved_copy_lost"],
)
def test_staging_is_rebuilt_before_it_is_used_after_a_failed_restore(source, tmp_path, after, damage, recover):
    connection = _duckdb(source, None)
    benchmark = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)
    benchmark.setup(connection, dialect="duckdb")
    original = _all_rows(connection)
    interfering = _Interfering(connection, after, lambda raw: raw.execute(damage))
    failed = benchmark.execute_operation("update_set_multiple_columns", interfering, platform_key="duckdb")
    assert failed.status == "FAILED"
    assert _all_rows(connection) != original
    assert not benchmark.is_setup(connection)

    if recover == "setup":
        benchmark.setup(connection, dialect="duckdb")
        assert benchmark.is_setup(connection)
        assert sorted(_all_rows(connection)) == sorted(original)
    elif recover == "reset":
        benchmark.reset(connection)
    elif recover == "next_run":
        benchmark = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)
        benchmark._adopt_dialect(connection, "duckdb")
        assert not benchmark.is_setup(connection)
    result = benchmark.execute_operation("update_single_row_pk", connection, platform_key="duckdb")

    assert (result.status, result.cleanup_success) == ("SUCCESS", True), result.error
    assert benchmark.is_setup(connection)
    assert _saved_rows(connection) == []
    assert sorted(_all_rows(connection)) == sorted(original)


class _PreviousRelease(WritePrimitivesBenchmark):
    _STAGING_TABLE_NAMES = WritePrimitivesBenchmark._PRIOR_STAGING_TABLE_NAMES[0]
    _PRIOR_STAGING_TABLE_NAMES = ()


def test_staging_created_but_not_filled_by_the_previous_release_is_rebuilt(source, tmp_path):
    connection = _duckdb(source, None)
    benchmark = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)
    benchmark.setup(connection, dialect="duckdb")
    original = _all_rows(connection)
    connection.execute("DROP TABLE update_ops_orders_pre_write")
    connection.execute("DROP TABLE benchbox_staging_manifest_v3")
    connection.execute("DELETE FROM update_ops_orders WHERE o_orderkey > 100")
    previous = _PreviousRelease(scale_factor=0.01, output_dir=tmp_path)
    previous._version = "2.1"
    previous._adopt_dialect(connection, "duckdb")
    for table in previous._STAGING_TABLE_NAMES:
        previous.record_created_staging_table(connection, table)

    benchmark.setup(connection, dialect="duckdb")

    assert benchmark.is_setup(connection)
    assert sorted(_all_rows(connection)) == sorted(original)
    assert _saved_rows(connection) == []


def test_a_missing_saved_rows_table_is_created_before_the_next_update(source, tmp_path):
    connection = _duckdb(source, None)
    benchmark = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)
    benchmark.setup(connection, dialect="duckdb")
    original = _all_rows(connection)
    connection.execute("DROP TABLE update_ops_orders_pre_write")
    assert not benchmark.is_setup(connection)

    result = benchmark.execute_operation("update_single_row_pk", connection, platform_key="duckdb")

    assert (result.status, result.cleanup_success) == ("SUCCESS", True), result.error
    assert sorted(_all_rows(connection)) == sorted(original)


def _interrupt(_raw):
    raise KeyboardInterrupt


@pytest.mark.parametrize("repair", ["setup", "next_update"])
@pytest.mark.parametrize("engine", ENGINES)
def test_the_next_run_rebuilds_staging_after_an_interrupted_update(source, client, tmp_path, engine, repair):
    connection = ENGINES[engine](source, client)
    interrupted = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)
    interrupted.setup(connection, force=True, dialect=engine)
    with pytest.raises(KeyboardInterrupt):
        interrupted.execute_operation(
            "update_set_multiple_columns",
            _Interfering(connection, "UPDATE update_ops_orders", _interrupt),
            platform_key=engine,
        )
    query = "SELECT * FROM orders ORDER BY o_orderkey"
    original = [tuple(row) for row in connection.execute(query).fetchall()]
    assert _all_rows(connection) != original
    assert _saved_rows(connection)
    next_run = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)
    next_run._adopt_dialect(connection, engine)

    assert not next_run.is_setup(connection)
    if repair == "setup":
        next_run.setup(connection, dialect=engine)
    else:
        result = next_run.execute_operation("update_single_row_pk", connection, platform_key=engine)
        assert (result.status, result.cleanup_success) == ("SUCCESS", True), result.error

    assert sorted(_all_rows(connection)) == original
    assert _saved_rows(connection) == []
    assert next_run.is_setup(connection)


@pytest.mark.parametrize("engine", ENGINES)
def test_setup_leaves_clean_staging_alone(source, client, tmp_path, engine):
    connection = ENGINES[engine](source, client)
    benchmark = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)
    benchmark.setup(connection, force=True, dialect=engine)
    settings = " SETTINGS mutations_sync = 2" if engine == "clickhouse" else ""
    prefix = "ALTER TABLE update_ops_orders UPDATE" if engine == "clickhouse" else "UPDATE update_ops_orders SET"
    connection.execute(f"{prefix} o_comment = 'kept' WHERE o_orderkey = 1{settings}")
    marked = _all_rows(connection)
    next_run = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)
    next_run._adopt_dialect(connection, engine)

    assert next_run.is_setup(connection)
    next_run.setup(connection, dialect=engine)

    assert _all_rows(connection) == marked


class _Interfering:
    def __init__(self, connection, after, statement):
        self.connection, self.after, self.statement = connection, after, statement

    def __getattr__(self, name):
        return getattr(self.connection, name)

    def execute(self, query):
        result = self.connection.execute(query)
        if query.lstrip().startswith(self.after):
            self.statement(self.connection)
        return result


@pytest.mark.parametrize("operation_id", OPERATIONS)
@pytest.mark.parametrize(
    ("after", "damage"),
    [
        (RESTORE_INSERT, "UPDATE update_ops_orders SET o_totalprice = o_totalprice + 0.01"),
        (RESTORE_INSERT, "DELETE FROM update_ops_orders"),
        ("UPDATE update_ops_orders", "DELETE FROM update_ops_orders_pre_write"),
    ],
    ids=["altered_after_restore", "lost_after_restore", "saved_copy_lost"],
)
def test_a_restore_that_loses_a_value_fails_the_operation(source, tmp_path, operation_id, after, damage):
    connection = _duckdb(source, None)
    benchmark = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)
    benchmark.setup(connection, dialect="duckdb")
    interfering = _Interfering(connection, after, lambda raw: raw.execute(damage))

    result = benchmark.execute_operation(operation_id, interfering, platform_key="duckdb")

    assert (result.success, result.status, result.cleanup_success) == (False, "FAILED", False)
    assert "cleanup failed" in result.cleanup_warning
    assert result.error == result.cleanup_warning


@pytest.mark.parametrize("clearing_fails", [False, True])
def test_a_failed_save_in_an_open_transaction_reports_its_own_error(source, tmp_path, monkeypatch, clearing_fails):
    connection = _duckdb(source, None)
    benchmark = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)
    benchmark.setup(connection, dialect="duckdb")
    original = _all_rows(connection)
    connection.execute("CREATE TABLE once (k INTEGER PRIMARY KEY)")
    connection.execute("INSERT INTO once VALUES (1)")
    interfering = _Interfering(
        connection, "INSERT INTO update_ops_orders_pre_write", lambda raw: raw.execute("INSERT INTO once VALUES (1)")
    )
    if clearing_fails:

        def fail(_connection, _table):
            raise RuntimeError("clearing failed")

        monkeypatch.setattr(benchmark, "_clear_owned_staging_table", fail)
    connection.execute("BEGIN")

    result = benchmark.execute_operation("update_set_multiple_columns", interfering, platform_key="duckdb")

    assert (result.success, result.status) == (False, "FAILED")
    assert "Duplicate key" in result.error
    assert _all_rows(connection) == original
    assert _saved_rows(connection) == []
    assert benchmark.is_setup(connection) is not clearing_fails


def test_a_failed_write_still_reports_the_time_spent_saving_rows(source, tmp_path, monkeypatch):
    connection = _duckdb(source, None)
    benchmark = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)
    benchmark.setup(connection, dialect="duckdb")

    def fail(_raw):
        raise RuntimeError("connection lost")

    monkeypatch.setattr(benchmark, "_run_operation_cleanup", lambda *_, **__: (True, None, 0.0))
    interfering = _Interfering(connection, "UPDATE update_ops_orders", fail)

    result = benchmark.execute_operation("update_set_multiple_columns", interfering, platform_key="duckdb")

    assert result.status == "FAILED"
    assert result.cleanup_duration_ms > 0


def test_rows_are_restored_when_the_write_fails_part_way(source, tmp_path):
    connection = _duckdb(source, None)
    benchmark = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)
    benchmark.setup(connection, dialect="duckdb")
    original = _all_rows(connection)

    def fail(_raw):
        raise RuntimeError("connection lost")

    interfering = _Interfering(connection, "UPDATE update_ops_orders", fail)

    result = benchmark.execute_operation("update_set_multiple_columns", interfering, platform_key="duckdb")

    assert (result.success, result.status, result.cleanup_success) == (False, "FAILED", True)
    assert _all_rows(connection) == original


class _Recorder:
    def __init__(self):
        self.statements = []
        self.changed = False

    def execute(self, query):
        self.statements.append(query)
        if query.startswith("UPDATE"):
            self.changed = True
        if query.startswith("INSERT INTO update_ops_orders SELECT"):
            self.changed = False
        if query.startswith("SELECT MIN") or "COUNT(" in query:
            rows = [(1,)]
        elif query.startswith("SELECT"):
            rows = [(1, "changed" if self.changed and "_pre_write" not in query else "original")]
        else:
            rows = []
        return SimpleNamespace(rowcount=1, fetchall=lambda: rows, fetchone=lambda: rows[0] if rows else None)


@pytest.mark.parametrize(
    ("platform", "removal", "operation_id"),
    [
        (platform, removal, operation_id)
        for platform, removal in (
            ("questdb", 'RENAME TABLE "update_ops_orders__keep" TO "update_ops_orders"'),
            ("starrocks", "DELETE FROM update_ops_orders WHERE o_orderkey >= 1 AND o_orderkey <= "),
        )
        for operation_id in OPERATIONS
        if operation_id not in SKIPPED[platform]
    ],
)
def test_restore_statements_fit_engines_with_limited_syntax(tmp_path, platform, removal, operation_id):
    connection = _Recorder()
    benchmark = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)

    with patch.object(benchmark, "is_setup", return_value=True):
        result = benchmark.execute_operation(operation_id, connection, platform_key=platform)

    assert result.cleanup_success, result.cleanup_warning
    write = connection.statements.index(result.executed_sql)
    restore = connection.statements[write + 1 :]
    assert any(statement.startswith(removal) for statement in restore), restore
    assert not any("UPDATE " in statement for statement in restore)
    if platform == "questdb":
        assert not any(statement.startswith("DELETE") for statement in connection.statements)
    else:
        lifecycle = [statement for statement in connection.statements if statement != result.executed_sql]
        assert not any("BETWEEN" in statement for statement in lifecycle if statement.startswith("DELETE"))


def test_staging_prices_left_by_the_earlier_catalog_are_rebuilt_by_the_next_setup(source, tmp_path):
    connection = _duckdb(source, None)
    earlier = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)
    earlier._version = "2.0"
    earlier.setup(connection, dialect="duckdb")
    original = _rows(connection, "orders")
    connection.execute("UPDATE update_ops_orders SET o_totalprice = o_totalprice + 1")

    WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path).setup(connection, force=False, dialect="duckdb")

    assert _rows(connection, "update_ops_orders") == original
