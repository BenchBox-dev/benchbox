from __future__ import annotations

from pathlib import Path
from typing import Any, Iterator

import pytest

from benchbox import TPCH
from benchbox.core.validation.expected_tables import created_table_names
from benchbox.platforms.questdb import QuestDBAdapter

from .conftest import skip_unless_docker_service
from .open_table_parity import assert_parquet_matches_delimited

QUESTDB_HOST = "127.0.0.1"
QUESTDB_PG_PORT = 8812
QUESTDB_HTTP_PORT = 19000
MARKER = "benchbox_database_marker"

pytestmark = [
    pytest.mark.integration,
    pytest.mark.docker_integration,
    pytest.mark.live_integration,
    pytest.mark.live_questdb,
]


def _rows(connection: Any, sql: str) -> list[tuple]:
    with connection.cursor() as cursor:
        cursor.execute(sql)
        return cursor.fetchall() if cursor.description else []


def _tables(connection: Any) -> set[str]:
    return {str(name).lower() for (name,) in _rows(connection, "SELECT table_name FROM tables()")}


@pytest.fixture()
def tpch(tmp_path: Path) -> TPCH:
    return TPCH(scale_factor=0.01, output_dir=tmp_path)


@pytest.fixture()
def empty_questdb(tpch: TPCH) -> Iterator[tuple[QuestDBAdapter, Any]]:
    skip_unless_docker_service(QUESTDB_HOST, QUESTDB_PG_PORT, platform="QuestDB")
    adapter = QuestDBAdapter(host=QUESTDB_HOST, pg_port=QUESTDB_PG_PORT, http_port=QUESTDB_HTTP_PORT, password="quest")
    connection = adapter.create_connection()
    try:
        if existing := _tables(connection):
            pytest.skip(f"QuestDB marker test needs an empty database, found: {', '.join(sorted(existing))}")
        try:
            yield adapter, connection
        finally:
            for name in _tables(connection) & (created_table_names(tpch) | {MARKER}):
                _rows(connection, f'DROP TABLE IF EXISTS "{name}"')
    finally:
        connection.close()


def test_unmarked_user_tables_are_refused_and_unchanged(empty_questdb: tuple[QuestDBAdapter, Any], tpch: TPCH) -> None:
    adapter, connection = empty_questdb
    for name, value in (("orders", 7), ("customer", 8)):
        _rows(connection, f'CREATE TABLE "{name}" (user_value INT)')
        _rows(connection, f'INSERT INTO "{name}" VALUES ({value})')

    with pytest.raises(RuntimeError, match="refusing to replace table.*customer, orders"):
        adapter.create_schema(tpch, connection)

    assert _tables(connection) == {"orders", "customer"}
    assert _rows(connection, 'SELECT user_value FROM "orders"') == [(7,)]
    assert _rows(connection, 'SELECT user_value FROM "customer"') == [(8,)]


def test_a_fresh_load_is_marked_and_reloads_clean(empty_questdb: tuple[QuestDBAdapter, Any], tpch: TPCH) -> None:
    adapter, connection = empty_questdb
    adapter.create_schema(tpch, connection)
    assert {MARKER, "orders", "region"} <= _tables(connection)
    _rows(connection, "INSERT INTO region (r_regionkey) VALUES (1)")
    assert _rows(connection, "SELECT r_regionkey FROM region") == [(1,)]

    adapter.create_schema(tpch, connection)

    assert MARKER in _tables(connection)
    assert _rows(connection, "SELECT r_regionkey FROM region") == []


def test_parquet_load_matches_delimited_tpch(empty_questdb: tuple[QuestDBAdapter, Any], tmp_path: Path) -> None:
    skip_unless_docker_service(QUESTDB_HOST, QUESTDB_HTTP_PORT, platform="QuestDB")
    adapter, connection = empty_questdb
    benchmark = TPCH(scale_factor=0.01, output_dir=tmp_path / "text")
    benchmark.generate_data()
    assert_parquet_matches_delimited(
        adapter,
        connection,
        benchmark,
        tmp_path,
        wait_for_rows=lambda table, rows: adapter._await_ilp_row_count(table, rows, rows),
    )
