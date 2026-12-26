from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from benchbox.platforms.databend.adapter import DatabendAdapter
from benchbox.platforms.databend_tpcdi import DatabendTPCDIHooks

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]


@pytest.mark.parametrize("failing", ["ALTER TABLE account SWAP WITH account_next__typed", "INSERT INTO dimessages"])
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
    assert swapped == ["ALTER TABLE customer SWAP WITH customer_next__typed"] * 2
    assert not any(sql.endswith(f"DROP TABLE IF EXISTS {clone}") for sql in sent for clone in swaps.values())


def test_a_published_table_keeps_the_definition_of_the_table_it_replaces() -> None:
    sent: list[str] = []
    connection = MagicMock()
    connection.query_iter.side_effect = lambda sql: sent.append(sql) or iter(())

    DatabendTPCDIHooks(MagicMock()).publish(connection, {"customer": "customer_next"})

    assert sent.index("CREATE TABLE customer_next__typed LIKE customer") < sent.index(
        "INSERT INTO customer_next__typed SELECT * FROM customer_next"
    )
    assert "ALTER TABLE customer SWAP WITH customer_next__typed" in sent
    assert "ALTER TABLE customer SWAP WITH customer_next" not in sent


@pytest.mark.parametrize(
    ("options", "deployment"),
    [
        ({"host": "localhost"}, "self-hosted"),
        ({"host": "127.0.0.1"}, "self-hosted"),
        ({"host": "tn3ftqihs.gw.aws-us-east-2.databend.com"}, "cloud"),
        ({"dsn": "databend://benchbox:secret@localhost:8000/benchbox"}, "self-hosted"),
        ({"host": "localhost", "dsn": "databend+https://u:secret@tn3ftqihs.gw.databend.com/db"}, "cloud"),
    ],
)
def test_the_server_that_is_connected_to_decides_the_default_deployment(options, deployment):
    with patch("benchbox.platforms.databend.adapter.DATABEND_AVAILABLE", True):
        adapter = DatabendAdapter(password="secret", **options)

    assert adapter.deployment_selected == deployment
