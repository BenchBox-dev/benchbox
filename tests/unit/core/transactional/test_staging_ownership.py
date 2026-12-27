from __future__ import annotations

import importlib
import re
from types import SimpleNamespace
from typing import Any

import duckdb
import pytest

from benchbox.core.transaction_primitives.benchmark import TransactionPrimitivesBenchmark
from benchbox.core.write_primitives.benchmark import WritePrimitivesBenchmark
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


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
@pytest.mark.parametrize("call", ["load_data", "teardown", "reset"])
def test_a_users_rows_are_named_and_left_intact(conn: Any, benchmark_class: type, table: str, call: str) -> None:
    _user_table(conn, table)

    with pytest.raises(RuntimeError, match=table):
        getattr(benchmark_class(scale_factor=0.01), call)(conn)

    assert conn.execute(f"SELECT * FROM {table}").fetchall() == [("mine",)]


@pytest.mark.parametrize(("benchmark_class", "table"), _BENCHMARKS)
@pytest.mark.parametrize("call", ["load_data", "teardown", "reset"])
def test_a_users_empty_table_with_other_columns_is_named_and_kept(
    conn: Any, benchmark_class: type, table: str, call: str
) -> None:
    conn.execute(f"CREATE TABLE {table} (note VARCHAR)")

    with pytest.raises(RuntimeError, match=table):
        getattr(benchmark_class(scale_factor=0.01), call)(conn)

    assert _columns(conn, table) == ["note"]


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
def test_empty_tables_from_the_benchmark_schema_are_filled(conn: Any, benchmark_class: type, table: str) -> None:
    benchmark = benchmark_class(scale_factor=0.01)
    schema = importlib.import_module(f"{benchmark_class.__module__.rsplit('.', 1)[0]}.schema")
    for name in schema.STAGING_TABLES:
        conn.execute(schema.get_create_table_sql(name, dialect="duckdb"))

    benchmark.load_data(conn)

    assert _rows(conn, table) == 3
    assert benchmark.is_setup(conn)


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
    schema = importlib.import_module(f"{benchmark_class.__module__.rsplit('.', 1)[0]}.schema")
    for name in schema.STAGING_TABLES:
        conn.execute(schema.get_create_table_sql(name, dialect="duckdb"))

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
@pytest.mark.parametrize("call", ["load_data", "teardown", "reset"])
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
        "INSERT INTO benchbox_staging_manifest_v2 VALUES (?, '0.01', '1', 'old', 'then')",
        [benchmark._staging_provenance_key()[0]],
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
def test_a_table_left_by_a_failed_teardown_is_still_benchboxs(
    conn: Any, benchmark_class: type, table: str, raises: bool
) -> None:
    benchmark_class(scale_factor=0.01).load_data(conn)
    faulty = _FaultyConnection(conn, rf'DROP TABLE IF EXISTS "?{table}"?', "lock timeout", raises=raises)

    benchmark_class(scale_factor=0.01).teardown(faulty)
    assert _rows(conn, table) == 3
    benchmark_class(scale_factor=0.01).load_data(conn)

    assert _rows(conn, table) == 3


class _QuestDBConnection:
    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        self.conn = conn

    def execute(self, sql: str, *args: Any) -> Any:
        if sql.startswith("DELETE FROM") and "staging_manifest" in sql:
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
    assert write._staging_ownership_recorded(questdb)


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
