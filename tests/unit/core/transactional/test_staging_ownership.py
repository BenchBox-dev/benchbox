from __future__ import annotations

import importlib
import re
import sqlite3
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import duckdb
import pytest

from benchbox.core.primitives_benchmark_utils import probe_table
from benchbox.core.transaction_primitives.benchmark import TransactionPrimitivesBenchmark
from benchbox.core.write_primitives.benchmark import WritePrimitivesBenchmark
from benchbox.platforms.base.connection_wrappers import PlatformAdapterConnection
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.platforms.sqlite import SQLiteAdapter
from tests.unit.core.transactional.test_staging_provenance import _grow_tpch_source, _minimal_tpch_conn, _rows

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.duckdb, pytest.mark.database]

_BENCHMARKS = [
    pytest.param(TransactionPrimitivesBenchmark, "txn_orders", id="transaction"),
    pytest.param(WritePrimitivesBenchmark, "update_ops_orders", id="write"),
]


@pytest.fixture
def conn() -> Any:
    connection = _minimal_tpch_conn()
    yield connection
    connection.close()


def _user_table(conn: duckdb.DuckDBPyConnection, table: str) -> None:
    conn.execute(f"CREATE TABLE {table} (note VARCHAR)")
    conn.execute(f"INSERT INTO {table} VALUES ('mine')")


def _columns(conn: duckdb.DuckDBPyConnection, table: str) -> list[str]:
    return [row[0] for row in conn.execute(f"DESCRIBE {table}").fetchall()]


def _schema(benchmark_class: type) -> Any:
    return importlib.import_module(f"{benchmark_class.__module__.rsplit('.', 1)[0]}.schema")


def _empty_table(conn: duckdb.DuckDBPyConnection, benchmark_class: type, table: str) -> None:
    conn.execute(_schema(benchmark_class).get_create_table_sql(table, dialect="duckdb"))


def _other_columns(conn: duckdb.DuckDBPyConnection, _: type, table: str) -> None:
    conn.execute(f"CREATE TABLE {table} (note VARCHAR)")


def _filled_table(conn: duckdb.DuckDBPyConnection, _: type, table: str) -> None:
    _user_table(conn, table)


def _snapshot(conn: duckdb.DuckDBPyConnection, table: str) -> tuple[list[str], list[Any]]:
    return _columns(conn, table), conn.execute(f"SELECT * FROM {table}").fetchall()


_USER_TABLES = [
    pytest.param(_empty_table, id="empty"),
    pytest.param(_filled_table, id="filled"),
    pytest.param(_other_columns, id="other-columns"),
]


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
@pytest.mark.parametrize("make", _USER_TABLES)
@pytest.mark.parametrize("call", ["setup", "load_data", "reset"])
def test_a_users_table_is_named_and_left_intact(
    conn: Any, benchmark_class: type, table: str, make: Any, call: str
) -> None:
    make(conn, benchmark_class, table)
    before = _snapshot(conn, table)

    with pytest.raises(RuntimeError, match=rf"refusing to replace.*{table}"):
        getattr(benchmark_class(scale_factor=0.01), call)(conn)

    assert _snapshot(conn, table) == before


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
@pytest.mark.parametrize("make", _USER_TABLES)
def test_teardown_without_a_record_removes_nothing_and_says_so(
    conn: Any, caplog: pytest.LogCaptureFixture, benchmark_class: type, table: str, make: Any
) -> None:
    make(conn, benchmark_class, table)
    before = _snapshot(conn, table)

    benchmark_class(scale_factor=0.01).teardown(conn)

    assert _snapshot(conn, table) == before
    assert "removed nothing" in caplog.text
    assert table in caplog.text


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
def test_another_benchmarks_manifest_row_proves_nothing(conn: Any, benchmark_class: type, table: str) -> None:
    other = (
        WritePrimitivesBenchmark
        if benchmark_class is TransactionPrimitivesBenchmark
        else TransactionPrimitivesBenchmark
    )
    other(scale_factor=0.01).load_data(conn)
    _user_table(conn, table)

    with pytest.raises(RuntimeError, match=table):
        benchmark_class(scale_factor=0.01).load_data(conn)

    assert conn.execute(f"SELECT * FROM {table}").fetchall() == [("mine",)]


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
def test_force_replaces_an_unproven_table(conn: Any, benchmark_class: type, table: str) -> None:
    _user_table(conn, table)

    benchmark_class(scale_factor=0.01).setup(conn, force=True)

    assert "note" not in _columns(conn, table)


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
def test_an_interrupted_setup_rebuilds(
    conn: Any, monkeypatch: pytest.MonkeyPatch, benchmark_class: type, table: str
) -> None:
    benchmark = benchmark_class(scale_factor=0.01)

    def interrupt(*_: Any, **__: Any) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patched:
        patched.setattr(benchmark, "_write_staging_manifest", interrupt)
        with pytest.raises(KeyboardInterrupt):
            benchmark.load_data(conn)
    conn.execute(f"DELETE FROM {table} WHERE o_orderkey > 1")

    benchmark_class(scale_factor=0.01).load_data(conn)

    assert _rows(conn, table) == 3


class _InterruptedConnection:
    def __init__(self, conn: duckdb.DuckDBPyConnection, table: str) -> None:
        self.conn = conn
        self.pattern = re.compile(rf'INSERT INTO ["`]?{table}\b', re.IGNORECASE)

    def execute(self, sql: str, *args: Any) -> Any:
        if self.pattern.search(sql):
            raise KeyboardInterrupt
        return self.conn.execute(sql, *args)


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
def test_a_setup_interrupted_while_filling_rebuilds(conn: Any, benchmark_class: type, table: str) -> None:
    with pytest.raises(KeyboardInterrupt):
        benchmark_class(scale_factor=0.01).setup(_InterruptedConnection(conn, table))
    assert _rows(conn, table) == 0

    benchmark_class(scale_factor=0.01).load_data(conn)

    assert _rows(conn, table) == 3


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
def test_a_benchbox_run_records_the_staging_tables_its_schema_creates(
    tmp_path: Any, benchmark_class: type, table: str
) -> None:
    benchmark = benchmark_class(scale_factor=0.01, output_dir=tmp_path / "data")
    benchmark.generate_data()
    adapter = DuckDBAdapter(database_path=str(tmp_path / "run.duckdb"))
    connection = adapter.create_connection(database_path=str(tmp_path / "run.duckdb"))
    try:
        adapter._setup_fresh_database_phases(benchmark, connection, None)
        assert _rows(connection, table) == 0

        benchmark_class(scale_factor=0.01).setup(connection)

        assert _rows(connection, table) > 0
    finally:
        adapter.close_connection(connection)


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
def test_a_run_does_not_record_tables_it_found(benchmark_class: type, table: str) -> None:
    connection = _minimal_tpch_conn()
    _user_table(connection, table)

    assert benchmark_class(scale_factor=0.01).record_staging_ownership(connection, "duckdb") is False
    with pytest.raises(RuntimeError, match=table):
        benchmark_class(scale_factor=0.01).setup(connection)

    assert connection.execute(f"SELECT * FROM {table}").fetchall() == [("mine",)]
    connection.close()


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
def test_a_complete_setup_reloads_and_tears_down(conn: Any, benchmark_class: type, table: str) -> None:
    benchmark_class(scale_factor=0.01).load_data(conn)
    benchmark_class(scale_factor=0.01).load_data(conn)
    assert _rows(conn, table) == 3

    benchmark_class(scale_factor=0.01).teardown(conn)
    _user_table(conn, table)

    with pytest.raises(RuntimeError, match=table):
        benchmark_class(scale_factor=0.01).load_data(conn)


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
def test_reset_refills_recorded_tables_and_a_later_setup_still_works(
    conn: Any, benchmark_class: type, table: str
) -> None:
    benchmark_class(scale_factor=0.01).load_data(conn)
    conn.execute(f"DELETE FROM {table}")
    benchmark_class(scale_factor=0.01).reset(conn)
    assert _rows(conn, table) == 3

    benchmark_class(scale_factor=0.01).load_data(conn)
    benchmark_class(scale_factor=0.01).reset(conn)

    assert _rows(conn, table) == 3


class _FaultyConnection:
    def __init__(self, conn: duckdb.DuckDBPyConnection, pattern: str, message: str, *, raises: bool = True) -> None:
        self.conn = conn
        self.pattern = re.compile(pattern)
        self.message = message
        self.raises = raises

    def execute(self, sql: str, *args: Any) -> Any:
        if not self.pattern.search(sql):
            return self.conn.execute(sql, *args)
        if self.raises:
            raise RuntimeError(f"{self.message} | Query: {sql}")
        return SimpleNamespace(platform_result={"status": "FAILED", "error": self.message}, fetchone=lambda: None)


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
@pytest.mark.parametrize("call", ["setup", "load_data", "teardown", "reset"])
@pytest.mark.parametrize("raises", [True, False], ids=["raised", "failed-result"])
def test_an_unreadable_table_is_named_and_left_intact(
    conn: Any, benchmark_class: type, table: str, call: str, raises: bool
) -> None:
    _user_table(conn, table)
    faulty = _FaultyConnection(conn, rf'FROM "?{table}"? LIMIT 0', "connection reset by peer", raises=raises)

    with pytest.raises(RuntimeError, match=table):
        getattr(benchmark_class(scale_factor=0.01), call)(faulty)

    assert conn.execute(f"SELECT * FROM {table}").fetchall() == [("mine",)]


@pytest.mark.parametrize(
    "message",
    [
        "Catalog Error: Table with name txn_orders does not exist!",
        "no such table: txn_orders",
        "[TABLE_OR_VIEW_NOT_FOUND] The table or view `txn_orders` cannot be found.",
        "Invalid object name 'txn_orders'.",
        "Unknown table expression identifier 'txn_orders'",
        "404 Not found: Table project:dataset.txn_orders was not found",
        "Object 'TXN_ORDERS' does not exist or not authorized.",
    ],
)
def test_a_missing_table_is_recognised(conn: Any, message: str) -> None:
    faulty = _FaultyConnection(conn, r"LIMIT 0", message)

    assert TransactionPrimitivesBenchmark(scale_factor=0.01)._staging_table_present(faulty, "txn_orders") is False


@pytest.mark.parametrize(
    "message",
    ["permission denied for relation txn_orders", "Database 'shop' not found", "Host not found", "timed out"],
)
def test_a_failed_existence_check_is_not_read_as_missing(conn: Any, message: str) -> None:
    faulty = _FaultyConnection(conn, r"LIMIT 0", message)

    with pytest.raises(RuntimeError, match="txn_orders"):
        TransactionPrimitivesBenchmark(scale_factor=0.01)._staging_table_present(faulty, "txn_orders")


def _legacy_manifest(conn: duckdb.DuckDBPyConnection, benchmark: Any) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS benchbox_staging_manifest_v2 "
        "(benchmark VARCHAR, scale VARCHAR, spec_version VARCHAR, source_digest VARCHAR, created_at VARCHAR)"
    )
    conn.execute(
        "INSERT INTO benchbox_staging_manifest_v2 VALUES (?, '0.01', '1', ?, '2026-08-05T00:00:00Z')",
        [benchmark._staging_provenance_key()[0], "0" * 64],
    )


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
def test_another_benchmarks_legacy_manifest_proves_nothing(conn: Any, benchmark_class: type, table: str) -> None:
    other = (
        WritePrimitivesBenchmark
        if benchmark_class is TransactionPrimitivesBenchmark
        else TransactionPrimitivesBenchmark
    )
    _legacy_manifest(conn, other(scale_factor=0.01))
    _user_table(conn, table)

    with pytest.raises(RuntimeError, match=table):
        benchmark_class(scale_factor=0.01).load_data(conn)

    assert conn.execute(f"SELECT * FROM {table}").fetchall() == [("mine",)]


def test_own_legacy_rows_rebuild_and_keep_the_other_benchmarks_proof(conn: Any) -> None:
    transaction = TransactionPrimitivesBenchmark(scale_factor=0.01)
    write = WritePrimitivesBenchmark(scale_factor=0.01)
    _legacy_manifest(conn, transaction)
    _legacy_manifest(conn, write)
    conn.execute("CREATE TABLE txn_orders AS SELECT * FROM orders LIMIT 1")
    conn.execute("CREATE TABLE update_ops_orders AS SELECT * FROM orders LIMIT 1")

    transaction.load_data(conn)
    write.load_data(conn)

    assert _rows(conn, "txn_orders") == 3
    assert _rows(conn, "update_ops_orders") == 3
    assert not transaction._table_exists(conn, "benchbox_staging_manifest_v2")


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
@pytest.mark.parametrize("raises", [True, False], ids=["raised", "failed-result"])
def test_partial_teardown_revokes_released_names(conn: Any, benchmark_class: type, table: str, raises: bool) -> None:
    benchmark_class(scale_factor=0.01).load_data(conn)
    remaining = next(name for name in _schema(benchmark_class).STAGING_TABLES if name != table)
    faulty = _FaultyConnection(conn, rf'DROP TABLE IF EXISTS "?{remaining}"?', "lock timeout", raises=raises)

    benchmark_class(scale_factor=0.01).teardown(faulty)
    _user_table(conn, table)
    benchmark_class(scale_factor=0.01).teardown(conn)

    assert conn.execute(f"SELECT * FROM {table}").fetchall() == [("mine",)]


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
@pytest.mark.parametrize("digest", [None, "invalid", "incomplete-legacy"])
def test_malformed_records_do_not_authorize_drop(conn, benchmark_class, table, digest):
    benchmark = benchmark_class(scale_factor=0.01)
    label, scale, spec = benchmark._staging_provenance_key()
    _user_table(conn, table)
    if digest == "incomplete-legacy":
        conn.execute("CREATE TABLE benchbox_staging_manifest_v2 (benchmark VARCHAR)")
        conn.execute("INSERT INTO benchbox_staging_manifest_v2 VALUES (?)", [label])
    else:
        benchmark._ensure_staging_manifest_table(conn)
        conn.execute(
            "INSERT INTO benchbox_staging_manifest_v3 VALUES (?, ?, ?, ?, '2026-08-05T00:00:00Z')",
            [label, scale, spec, digest],
        )

    benchmark.teardown(conn)

    assert conn.execute(f"SELECT * FROM {table}").fetchall() == [("mine",)]


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
def test_interrupted_manifest_insert_keeps_existing_ownership(conn, benchmark_class, table):
    benchmark = benchmark_class(scale_factor=0.01)
    benchmark.load_data(conn)
    broken = _FaultyConnection(conn, r'INSERT INTO "?benchbox_staging_manifest_v3', "interrupted")

    with pytest.raises(RuntimeError, match="interrupted"):
        benchmark.setup(broken, force=True)

    benchmark_class(scale_factor=0.01).load_data(conn)
    assert _rows(conn, table) == 3


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
def test_newest_release_blocks_is_setup_with_recreated_tables(conn, benchmark_class, table):
    questdb = _QuestDBConnection(conn)
    benchmark = benchmark_class(scale_factor=0.01)
    benchmark.setup(questdb, dialect="questdb")
    label, scale, spec = benchmark._staging_provenance_key()
    conn.execute(
        "INSERT INTO benchbox_staging_manifest_v3 VALUES (?, ?, ?, 'released', '2099-08-05T00:00:00Z')",
        [label, scale, spec],
    )

    assert not benchmark_class(scale_factor=0.01).is_setup(questdb)
    assert _rows(conn, table) == 3


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
def test_tied_newest_records_do_not_authorize_teardown(conn, benchmark_class, table):
    benchmark = benchmark_class(scale_factor=0.01)
    benchmark.load_data(conn)
    conn.execute(
        "INSERT INTO benchbox_staging_manifest_v3 "
        "SELECT benchmark, scale, spec_version, 'released', created_at "
        "FROM benchbox_staging_manifest_v3 ORDER BY created_at DESC LIMIT 1"
    )

    benchmark.teardown(conn)

    assert _rows(conn, table) == 3


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
def test_teardown_release_follows_a_record_written_with_a_faster_clock(conn, benchmark_class, table):
    owner = benchmark_class(scale_factor=0.01)
    owner.setup(_QuestDBConnection(conn), dialect="questdb")
    conn.execute(
        "UPDATE benchbox_staging_manifest_v3 SET created_at = '2099-08-05T00:00:00Z' WHERE length(source_digest) = 64"
    )

    owner.teardown(_QuestDBConnection(conn))
    _user_table(conn, table)
    benchmark_class(scale_factor=0.01).teardown(conn)

    assert conn.execute(f"SELECT * FROM {table}").fetchall() == [("mine",)]


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
def test_raw_postgres_teardown_does_not_abort(conn, benchmark_class, table):
    benchmark_class(scale_factor=0.01).load_data(conn)

    class RawPostgres(_PostgresTransaction):
        __module__ = "psycopg.connection"
        dialect = None
        autocommit = False

    postgres = RawPostgres(conn)

    benchmark_class(scale_factor=0.01).teardown(postgres)

    assert not postgres.aborted
    assert not benchmark_class(scale_factor=0.01)._table_exists(conn, table)


class _QuestDBConnection:
    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        self.conn = conn

    def execute(self, sql: str, *args: Any) -> Any:
        if sql.startswith("DELETE FROM"):
            raise RuntimeError("QuestDB does not support DELETE")
        return self.conn.execute(sql, *args)


def test_two_benchmarks_share_one_questdb_database_and_stay_owned(conn: Any) -> None:
    questdb = _QuestDBConnection(conn)
    transaction = TransactionPrimitivesBenchmark(scale_factor=0.01)
    write = WritePrimitivesBenchmark(scale_factor=0.01)

    transaction.setup(questdb, dialect="questdb")
    write.setup(questdb, dialect="questdb")
    conn.execute("DELETE FROM txn_orders WHERE o_orderkey > 1")
    conn.execute("DELETE FROM update_ops_orders WHERE o_orderkey > 1")
    _grow_tpch_source(conn)
    transaction.setup(questdb, dialect="questdb")
    write.setup(questdb, dialect="questdb")

    assert _rows(conn, "txn_orders") == 6
    assert _rows(conn, "update_ops_orders") == 6
    assert transaction.is_setup(questdb)
    assert write._owned_staging_tables(questdb)


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
def test_another_benchmarks_questdb_manifest_row_proves_nothing(conn: Any, benchmark_class: type, table: str) -> None:
    other = (
        WritePrimitivesBenchmark
        if benchmark_class is TransactionPrimitivesBenchmark
        else TransactionPrimitivesBenchmark
    )
    questdb = _QuestDBConnection(conn)
    other(scale_factor=0.01).setup(questdb, dialect="questdb")
    _user_table(conn, table)

    with pytest.raises(RuntimeError, match=table):
        benchmark_class(scale_factor=0.01).setup(questdb, dialect="questdb")

    assert conn.execute(f"SELECT * FROM {table}").fetchall() == [("mine",)]


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
@pytest.mark.parametrize("legacy", [False, True], ids=["current", "with-legacy"])
def test_questdb_teardown_gives_up_ownership(conn: Any, benchmark_class: type, table: str, legacy: bool) -> None:
    questdb = _QuestDBConnection(conn)
    if legacy:
        _legacy_manifest(conn, benchmark_class(scale_factor=0.01))
        _legacy_manifest(conn, WritePrimitivesBenchmark(scale_factor=0.01))
        _legacy_manifest(conn, TransactionPrimitivesBenchmark(scale_factor=0.01))
    benchmark = benchmark_class(scale_factor=0.01)
    benchmark.setup(questdb, dialect="questdb")
    benchmark.teardown(questdb)
    _user_table(conn, table)

    with pytest.raises(RuntimeError, match=table):
        benchmark.setup(questdb, dialect="questdb")

    assert conn.execute(f"SELECT * FROM {table}").fetchall() == [("mine",)]


class _BigQueryNames:
    dialect = "bigquery"

    def __init__(self, conn: duckdb.DuckDBPyConnection, names: list[str]) -> None:
        self.conn = conn
        self.names = {name.upper(): f"{name}__upper" for name in names}

    def execute(self, sql: str, *args: Any) -> Any:
        if sql.startswith("DELETE FROM") and " WHERE " not in sql:
            raise RuntimeError("BigQuery DELETE requires WHERE")
        return self.conn.execute(re.sub(r"`(\w+)`", lambda m: self.names.get(m[1], m[1].lower()), sql), *args)


def test_bigquery_setup_creates_the_same_tables_used_by_reset(conn: Any) -> None:
    names = list(_schema(TransactionPrimitivesBenchmark).STAGING_TABLES)
    bigquery = _BigQueryNames(conn, names)

    TransactionPrimitivesBenchmark(scale_factor=0.01).setup(bigquery)
    TransactionPrimitivesBenchmark(scale_factor=0.01).reset(bigquery)

    assert _rows(conn, "txn_orders__upper") == 3


@pytest.mark.parametrize("call", ["teardown", "reset"])
def test_only_the_table_that_was_checked_is_emptied_or_dropped(conn: Any, call: str) -> None:
    names = list(_schema(TransactionPrimitivesBenchmark).STAGING_TABLES)
    bigquery = _BigQueryNames(conn, names)
    owner = TransactionPrimitivesBenchmark(scale_factor=0.01)
    assert owner.record_staging_ownership(bigquery, "bigquery")
    for name in names:
        _empty_table(conn, TransactionPrimitivesBenchmark, name)
        conn.execute(f"ALTER TABLE {name} RENAME TO {name}__upper")
        owner.record_created_staging_table(bigquery, name)
        _user_table(conn, name)

    getattr(TransactionPrimitivesBenchmark(scale_factor=0.01), call)(bigquery)

    for name in names:
        assert conn.execute(f"SELECT * FROM {name}").fetchall() == [("mine",)]
    if call == "reset":
        assert _rows(conn, "txn_orders__upper") == 3


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
@pytest.mark.parametrize("call", ["teardown", "reset", "load_data"])
def test_a_released_questdb_record_proves_nothing_to_a_fresh_benchmark(
    conn: Any, benchmark_class: type, table: str, call: str
) -> None:
    questdb = _QuestDBConnection(conn)
    owner = benchmark_class(scale_factor=0.01)
    owner.setup(questdb, dialect="questdb")
    owner.teardown(questdb)
    _user_table(conn, table)

    fresh = benchmark_class(scale_factor=0.01)
    if call == "teardown":
        fresh.teardown(questdb)
    else:
        with pytest.raises(RuntimeError, match=table):
            getattr(fresh, call)(questdb)

    assert conn.execute(f"SELECT * FROM {table}").fetchall() == [("mine",)]


class _PostgresTransaction:
    dialect = "postgres"

    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        self.conn = conn
        self.aborted = False

    def execute(self, sql: str, *args: Any) -> Any:
        if self.aborted:
            raise RuntimeError("current transaction is aborted")
        if probe := re.search(r"""to_regclass\('"(\w+)"'\)""", sql):
            sql = f"SELECT true FROM information_schema.tables WHERE table_name = '{probe[1]}'"
        try:
            return self.conn.execute(sql, *args)
        except duckdb.Error:
            self.aborted = True
            raise


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
def test_a_fresh_benchmark_resets_and_tears_down_its_postgres_tables(
    conn: Any, benchmark_class: type, table: str
) -> None:
    conn.execute("CREATE TABLE supplier (s_suppkey INTEGER)")
    benchmark_class(scale_factor=0.01).load_data(conn)
    conn.execute(f"DELETE FROM {table}")

    benchmark_class(scale_factor=0.01).reset(_PostgresTransaction(conn))
    assert _rows(conn, table) == 3

    postgres = _PostgresTransaction(conn)
    benchmark_class(scale_factor=0.01).teardown(postgres)

    assert not postgres.aborted
    assert not benchmark_class(scale_factor=0.01)._table_exists(conn, table)
    assert not benchmark_class(scale_factor=0.01)._owned_staging_tables(conn)


def test_datafusion_write_loader_leaves_staging_to_setup(tmp_path, conn):
    pytest.importorskip("datafusion")
    from benchbox.platforms.datafusion import DataFusionAdapter

    adapter = DataFusionAdapter(working_dir=tmp_path)
    benchmark = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)
    connection = adapter.create_connection()
    adapter.create_schema(benchmark, connection)
    for name in ("orders", "lineitem"):
        path = tmp_path / f"{name}.parquet"
        conn.execute(f"COPY {name} TO '{path}' (FORMAT PARQUET)")
        benchmark.tables[name] = path
    adapter.load_data(benchmark, connection, tmp_path)
    assert not benchmark._table_exists(connection, "update_ops_orders")

    benchmark.setup(connection, dialect="datafusion")

    assert _rows(connection, "update_ops_orders") == _rows(conn, "orders")


@pytest.mark.parametrize("benchmark_class", [TransactionPrimitivesBenchmark, WritePrimitivesBenchmark])
@pytest.mark.parametrize(
    ("dialect", "statement"),
    [("doris", "TRUNCATE TABLE "), ("questdb", "TRUNCATE TABLE "), ("sqlite", "DELETE FROM ")],
)
def test_a_partial_table_is_cleared_without_a_constant_predicate(benchmark_class, dialect, statement):
    benchmark = benchmark_class(scale_factor=0.01)
    benchmark._setup_dialect = dialect
    connection = MagicMock()
    connection.execute.return_value.platform_result = None

    benchmark._clear_owned_staging_table(connection, "staging")

    (call,) = connection.execute.call_args_list
    assert call.args[0] == statement + benchmark._quote_identifier("staging")


@pytest.mark.parametrize("dialect", ["duckdb", "questdb", "bigquery"])
def test_partial_transaction_setup_refreshes_rows_after_source_changes(conn, dialect):
    connection, target = conn, "txn_orders"
    if dialect == "questdb":
        connection = _QuestDBConnection(conn)
    elif dialect == "bigquery":
        connection = _BigQueryNames(conn, list(_schema(TransactionPrimitivesBenchmark).STAGING_TABLES))
        target = "txn_orders__upper"
    with pytest.raises(KeyboardInterrupt):
        TransactionPrimitivesBenchmark(scale_factor=0.01).setup(
            _InterruptedConnection(connection, "txn_lineitem"), dialect=dialect
        )
    assert _rows(conn, target) == 3
    conn.execute("DELETE FROM orders WHERE o_orderkey > 1")

    TransactionPrimitivesBenchmark(scale_factor=0.01).setup(connection, dialect=dialect)

    assert conn.execute(f"SELECT o_orderkey FROM {target}").fetchall() == [(1,)]


def test_interrupted_transaction_setup_does_not_claim_an_uncreated_table(conn):
    benchmark = TransactionPrimitivesBenchmark(scale_factor=0.01)
    with pytest.raises(KeyboardInterrupt):
        benchmark.setup(_InterruptedConnection(conn, "txn_orders"))
    _user_table(conn, "txn_customer")

    with pytest.raises(RuntimeError, match="txn_customer"):
        TransactionPrimitivesBenchmark(scale_factor=0.01).setup(conn)

    assert conn.execute("SELECT * FROM txn_customer").fetchall() == [("mine",)]


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
def test_sqlite_direct_schema_records_real_created_tables(tmp_path, benchmark_class, table):
    path = tmp_path / "staging.sqlite"
    benchmark = benchmark_class(scale_factor=0.01)
    with sqlite3.connect(path) as connection:
        SQLiteAdapter(database_path=str(path)).create_schema(benchmark, connection)
        assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)
        assert table in benchmark_class(scale_factor=0.01)._owned_staging_tables(connection)


def test_manifest_history_is_read_without_sampling(conn):
    owner = TransactionPrimitivesBenchmark(scale_factor=0.01)
    owner.setup(conn)

    def execute_query(connection, sql, *args, **kwargs):
        rows = connection.execute(sql).fetchall()
        return {"status": "SUCCESS", "first_row": rows[-1] if rows else None, "rows_returned": len(rows)}

    adapter = SimpleNamespace(get_target_dialect=lambda: "standard", execute_query=execute_query)
    wrapped = PlatformAdapterConnection(conn, adapter)

    assert TransactionPrimitivesBenchmark(scale_factor=0.01).is_setup(wrapped)


def test_postgres_fallback_manifest_does_not_authorize_local_table(conn):
    benchmark = TransactionPrimitivesBenchmark(scale_factor=0.01)
    benchmark.setup(conn)
    conn.execute("CREATE SCHEMA other")
    conn.execute("SET search_path='other,main'")
    _user_table(conn, "other.txn_orders")

    class ScopedPostgres(_PostgresTransaction):
        def execute(self, sql, *args):
            if "n.nspname = current_schema()" in sql and "benchbox_staging_manifest_v3" in sql:
                return SimpleNamespace(fetchone=lambda: (False,))
            return super().execute(sql, *args)

    with pytest.raises(RuntimeError, match="outside the current schema"):
        TransactionPrimitivesBenchmark(scale_factor=0.01).teardown(ScopedPostgres(conn))

    assert conn.execute("SELECT * FROM other.txn_orders").fetchall() == [("mine",)]


def test_direct_primitives_create_preserves_caller_transaction():
    adapter = DuckDBAdapter()
    with duckdb.connect() as connection:
        connection.execute("CREATE TABLE user_data (id INTEGER)")
        connection.execute("BEGIN")
        connection.execute("INSERT INTO user_data VALUES (1)")

        adapter.create_schema(TransactionPrimitivesBenchmark(scale_factor=0.01), connection)
        connection.rollback()

        assert connection.execute("SELECT * FROM user_data").fetchall() == []


def _direct_adapter(tmp_path: Any, benchmark_class: type) -> tuple[Any, Any, Any]:
    benchmark = benchmark_class(scale_factor=0.01, output_dir=tmp_path / "data")
    benchmark.generate_data()
    path = str(tmp_path / "direct.duckdb")
    adapter = DuckDBAdapter(database_path=path)
    return benchmark, adapter, adapter.create_connection(database_path=path)


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
def test_direct_create_schema_then_setup_needs_no_force(tmp_path: Any, benchmark_class: type, table: str) -> None:
    benchmark, adapter, connection = _direct_adapter(tmp_path, benchmark_class)
    try:
        adapter.create_schema(benchmark, connection)
        adapter.load_data(benchmark, connection, benchmark.output_dir)

        benchmark.setup(connection)

        assert _rows(connection, table) > 0
    finally:
        adapter.close_connection(connection)


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
def test_an_unacknowledged_direct_create_is_not_claimed(tmp_path: Any, benchmark_class: type, table: str) -> None:
    benchmark, adapter, connection = _direct_adapter(tmp_path, benchmark_class)

    class _Interrupted:
        def execute(self, sql: str, *args: Any) -> Any:
            result = connection.execute(sql, *args)
            if re.search(rf"CREATE TABLE[^(]*\b{table}\b", sql):
                raise KeyboardInterrupt
            return result

        def __getattr__(self, name: str) -> Any:
            return getattr(connection, name)

    try:
        with pytest.raises(KeyboardInterrupt):
            adapter.create_schema(benchmark, _Interrupted())
        assert _columns(connection, table)

        benchmark_class(scale_factor=0.01).teardown(connection)
        assert _rows(connection, table) == 0
    finally:
        adapter.close_connection(connection)


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
def test_direct_create_schema_does_not_claim_a_users_empty_table(
    tmp_path: Any, benchmark_class: type, table: str
) -> None:
    benchmark, adapter, connection = _direct_adapter(tmp_path, benchmark_class)
    try:
        _empty_table(connection, benchmark_class, table)
        with pytest.raises(RuntimeError, match=rf"refusing to replace.*{table}.*setup\(force=True\)"):
            adapter.create_schema(benchmark, connection)

        assert _rows(connection, table) == 0
        assert not benchmark_class(scale_factor=0.01)._owned_staging_tables(connection)
    finally:
        adapter.close_connection(connection)


def _use_mixed_case_namespace(conn: duckdb.DuckDBPyConnection) -> None:
    sources = [row[0] for row in conn.execute("SELECT table_name FROM duckdb_tables()").fetchall()]
    conn.execute("""ATTACH ':memory:' AS "Bench-Lake" """)
    conn.execute('CREATE SCHEMA "Bench-Lake"."Stage.Area"')
    for source in sources:
        conn.execute(f'CREATE TABLE "Bench-Lake"."Stage.Area".{source} AS SELECT * FROM memory.main.{source}')
    conn.execute('USE "Bench-Lake"."Stage.Area"')


_ALIASES = [
    pytest.param('USE "bench-lake"."stage.area"', id="lower"),
    pytest.param('USE "BENCH-LAKE"."STAGE.AREA"', id="upper"),
]


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
@pytest.mark.parametrize("alias", _ALIASES)
def test_ownership_holds_under_another_spelling_of_the_namespace(
    conn: Any, benchmark_class: type, table: str, alias: str
) -> None:
    _use_mixed_case_namespace(conn)
    benchmark = benchmark_class(scale_factor=0.01)
    benchmark.setup(conn)
    conn.execute(alias)

    assert benchmark.is_setup(conn)
    benchmark.setup(conn)
    benchmark.reset(conn)
    benchmark.teardown(conn)

    assert not probe_table(conn, table, "duckdb")


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
@pytest.mark.parametrize("alias", _ALIASES)
@pytest.mark.parametrize("create", ["CREATE TABLE", "CREATE TEMP TABLE"])
def test_a_users_table_is_protected_under_another_spelling_of_the_namespace(
    conn: Any, benchmark_class: type, table: str, alias: str, create: str
) -> None:
    _use_mixed_case_namespace(conn)
    conn.execute(f"{create} {table.upper()} AS SELECT 'mine' AS note")
    conn.execute(alias)
    benchmark = benchmark_class(scale_factor=0.01)

    with pytest.raises(RuntimeError, match=rf"refusing to replace.*{table}"):
        benchmark.setup(conn)
    assert not benchmark.record_staging_ownership(conn, "duckdb")
    assert not probe_table(conn, benchmark._STAGING_MANIFEST_TABLE, "duckdb")
    benchmark.teardown(conn)

    assert conn.execute(f"SELECT * FROM {table}").fetchall() == [("mine",)]


@pytest.mark.parametrize("dialect", ["duckdb", "ducklake"])
def test_only_ascii_case_is_folded_when_probing_for_a_table(conn: Any, dialect: str) -> None:
    conn.execute('CREATE SCHEMA "Éspace"')
    conn.execute('CREATE SCHEMA "éspace"')
    conn.execute('CREATE TABLE "Éspace".stock (note VARCHAR)')
    conn.execute('CREATE TABLE "éspace"."stoc\u212a" (note VARCHAR)')

    conn.execute("""USE memory."éSPACE" """)

    assert not probe_table(conn, "stock", dialect)
    conn.execute("""USE memory."ÉSPACE" """)
    assert probe_table(conn, "STOCK", dialect)
