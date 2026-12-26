from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from benchbox.core.run_service import RunRefusedError
from benchbox.platforms.databend_tpcdi import DatabendTPCDIHooks

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]


def server(version: str) -> tuple[DatabendTPCDIHooks, MagicMock]:
    connection = MagicMock()
    connection.query_iter.return_value = [MagicMock(values=lambda: (version,))]
    return DatabendTPCDIHooks(MagicMock()), connection


@pytest.mark.parametrize(
    "version",
    [
        "Databend Query v1.2.881-ca29960f5c(rust-1.94.0)",
        "Databend Query v1.2.925-patch-15-aaaa(rust-1.94.0)",
        "Databend Query v1.2.925-aaaa(rust-1.94.0)",
    ],
)
def test_a_server_older_than_the_tested_one_is_refused(version):
    hooks, connection = server(version)
    with pytest.raises(RunRefusedError, match="needs server version 1.2.925-patch-16"):
        hooks.prepare_session(connection)


@pytest.mark.parametrize(
    "version",
    [
        "Databend Query v1.2.925-patch-16-dbecd51bc5(rust-1.94.0)",
        "Databend Query v1.2.978-patch-1-3bca(rust-1.101.0)",
        "Databend Query v1.2.926-3bca(rust-1.101.0)",
    ],
)
def test_the_tested_server_and_newer_are_accepted(version):
    hooks, connection = server(version)

    hooks.prepare_session(connection)

    connection.query_iter.assert_called_once_with("SELECT version()")
