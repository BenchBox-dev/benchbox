from __future__ import annotations

import importlib
from typing import Any

import duckdb
import pytest

from benchbox.core.transaction_primitives.benchmark import TransactionPrimitivesBenchmark
from benchbox.core.write_primitives.benchmark import WritePrimitivesBenchmark
from tests.unit.core.transactional.test_staging_provenance import _minimal_tpch_conn, _rows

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
