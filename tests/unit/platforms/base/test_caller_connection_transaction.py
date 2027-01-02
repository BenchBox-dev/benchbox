from __future__ import annotations

from types import SimpleNamespace

import duckdb
import pytest

from benchbox.platforms.duckdb import DuckDBAdapter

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
