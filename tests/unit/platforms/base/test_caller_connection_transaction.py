from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock, patch

import duckdb
import pytest

from benchbox.platforms import postgresql
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.platforms.postgresql import PostgreSQLAdapter
from benchbox.platforms.timescaledb import TimescaleDBAdapter

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.parametrize(
    ("connection", "expected"),
    [
        (SimpleNamespace(in_transaction=True), True),
        (SimpleNamespace(in_transaction=False), False),
        (SimpleNamespace(info=SimpleNamespace(transaction_status=2)), True),
        (SimpleNamespace(info=SimpleNamespace(transaction_status=0)), False),
        (SimpleNamespace(), False),
    ],
)
def test_the_driver_state_decides(connection: object, expected: bool) -> None:
    assert DuckDBAdapter()._has_open_transaction(connection) is expected


def test_a_duckdb_transaction_is_found() -> None:
    connection = duckdb.connect()
    adapter = DuckDBAdapter()

    assert adapter._has_open_transaction(connection) is False
    connection.execute("BEGIN")
    assert adapter._has_open_transaction(connection) is True
    connection.rollback()
    assert adapter._has_open_transaction(connection) is False


class _PsycopgConnection:
    autocommit = False

    def __init__(self) -> None:
        self.info = SimpleNamespace(transaction_status=0)
        self.rollbacks = 0

    def cursor(self) -> Mock:
        cursor = Mock()
        cursor.execute.side_effect = self._begin
        cursor.fetchone.return_value = ("1",)
        return cursor

    def _begin(self, *_args: object) -> None:
        self.info.transaction_status = 2

    def commit(self) -> None:
        self.info.transaction_status = 0

    def rollback(self) -> None:
        self.rollbacks += 1
        self.info.transaction_status = 0


@pytest.mark.parametrize("adapter_class", [PostgreSQLAdapter, TimescaleDBAdapter])
def test_a_connection_that_the_adapter_opened_has_no_open_transaction(adapter_class: type) -> None:
    connection = _PsycopgConnection()
    with patch.object(postgresql, "psycopg", Mock(connect=Mock(return_value=connection))):
        adapter = adapter_class()
        with (
            patch.object(adapter, "check_server_database_exists", return_value=True),
            patch.object(adapter, "handle_existing_database"),
        ):
            assert adapter._has_open_transaction(adapter.create_connection()) is False


def test_the_transaction_that_the_run_opened_is_ended() -> None:
    connection = _PsycopgConnection()
    adapter = DuckDBAdapter()
    with patch.object(adapter, "_require_matching_database", connection._begin):
        adapter._open_run_connection(connection, object(), {})
    adapter._close_run_connection(connection, None)

    assert connection.rollbacks == 1
    assert adapter._has_open_transaction(connection) is False


def test_the_transaction_that_the_caller_opened_is_kept() -> None:
    connection = _PsycopgConnection()
    connection._begin()
    adapter = DuckDBAdapter()
    with pytest.raises(RuntimeError, match="open transaction"):
        adapter._open_run_connection(connection, object(), {})
    adapter._close_run_connection(connection, None)

    assert connection.rollbacks == 0
    assert adapter._has_open_transaction(connection) is True


def test_an_attached_catalog_string_is_not_recorded() -> None:
    connection = duckdb.connect()
    connection.execute(
        "CREATE TEMP MACRO duckdb_databases() AS TABLE SELECT 'memory' AS database_name, "
        "'ducklake:postgres:password=hidden' AS path, 'ducklake' AS type"
    )

    info = DuckDBAdapter._caller_connection_info(connection)

    assert "hidden" not in str(info)
    assert info["configuration"]["database_path"] == ":memory:"
