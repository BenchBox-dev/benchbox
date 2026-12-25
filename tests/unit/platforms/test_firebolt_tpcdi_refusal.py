from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from benchbox.core.run_service import RunRefusedError
from benchbox.platforms.firebolt_tpcdi import FireboltTPCDIHooks

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def server(version: str, rows: list[tuple[int, int]]) -> tuple[FireboltTPCDIHooks, MagicMock]:
    adapter, connection = MagicMock(), MagicMock()
    for session in (connection, adapter.open_session.return_value):
        session.cursor.return_value.fetchone.return_value = (version,)
        session.cursor.return_value.fetchall.return_value = rows
    return FireboltTPCDIHooks(adapter), connection


@pytest.mark.parametrize(
    ("version", "rows", "message"),
    [
        ("4.32.14-0.20261029204754.7828f541be58", [(1, 1), (2, 2)], "needs server version 5.0.0"),
        ("5.0.0-pre.0.20261221081559.ca4f4c838e02", [(1, 0), (1, 1), (2, 0), (2, 2)], "is refused"),
    ],
)
def test_a_server_that_duplicates_updated_rows_is_refused(version, rows, message):
    hooks, connection = server(version, rows)
    with pytest.raises(RunRefusedError, match=message):
        hooks.prepare_session(connection)


def test_the_tested_server_is_accepted():
    hooks, connection = server("5.0.0-pre.0.20261221081559.ca4f4c838e02", [(1, 1), (2, 2)])
    hooks.prepare_session(connection)
