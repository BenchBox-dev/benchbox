from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from benchbox.platforms.databend.adapter import DatabendAdapter
from benchbox.platforms.databend_tpcdi import DatabendTPCDIHooks

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]


@pytest.mark.parametrize("failing", ["ALTER TABLE account SWAP WITH account_next", "INSERT INTO dimessages"])
def test_a_failed_publication_swaps_the_replaced_tables_back(failing):
    sent: list[str] = []

    def query_iter(sql):
        sent.append(sql)
        if sql.startswith(failing) and sent.count(sql) == 1:
            raise RuntimeError("refused")
        return iter(())

    connection = MagicMock()
    connection.query_iter.side_effect = query_iter
    swaps = {"customer": "customer_next", "account": "account_next", "dimessages": "dimessages_next"}

    with pytest.raises(RuntimeError, match="refused"):
        DatabendTPCDIHooks(MagicMock()).publish(connection, swaps)

    swapped = [sql for sql in sent if sql.startswith("ALTER TABLE customer")]
    assert swapped == ["ALTER TABLE customer SWAP WITH customer_next"] * 2
    assert not any(sql.startswith("DROP") for sql in sent)


@pytest.mark.parametrize(
    ("host", "deployment"),
    [("localhost", "self-hosted"), ("127.0.0.1", "self-hosted"), ("tn3ftqihs.gw.aws-us-east-2.databend.com", "cloud")],
)
def test_a_loopback_server_is_recorded_as_self_hosted(host, deployment):
    assert DatabendAdapter(host=host, password="secret").deployment_selected == deployment
