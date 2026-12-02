from __future__ import annotations

import pytest

from benchbox.core.transaction_primitives.benchmark import TransactionPrimitivesBenchmark

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.fixture()
def txn(tmp_path):
    return TransactionPrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)


def test_begin_transaction_is_rewritten_to_begin_on_doris(txn):
    sql = txn._rewrite_transactional_sql_for_platform(
        "BEGIN TRANSACTION;\nINSERT INTO t VALUES (1);\nCOMMIT;\n", "doris"
    )
    assert sql.startswith("BEGIN;\n")
    assert "TRANSACTION" not in sql
