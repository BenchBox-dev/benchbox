from __future__ import annotations

import pytest

from tests.unit.core.transaction_primitives.test_doris_transaction_primitives import txn

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def test_begin_transaction_is_rewritten_to_begin_on_doris(txn):
    sql = txn._rewrite_transactional_sql_for_platform(
        "BEGIN TRANSACTION;\nINSERT INTO t VALUES (1);\nCOMMIT;\n", "doris"
    )
    assert sql.startswith("BEGIN;\n")
    assert "TRANSACTION" not in sql
