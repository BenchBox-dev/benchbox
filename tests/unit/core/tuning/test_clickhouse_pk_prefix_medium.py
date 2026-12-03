from __future__ import annotations

import pytest

from tests.unit.core.tuning.test_clickhouse_pk_prefix import (
    ORDERS_STATEMENT_WITH_PRIMARY_KEY,
    _Host,
    _orders_tuning,
    _primary_key_clauses,
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


class TestDateFirstSortKeyDdl:
    def test_primary_keys_disabled_emits_no_primary_key_clause(self):
        tuning = _orders_tuning(sorting=("O_ORDERDATE", "O_ORDERKEY"))

        rendered = _Host()._translate_schema_statement(
            ORDERS_STATEMENT_WITH_PRIMARY_KEY,
            {"ORDERS": tuning},
            primary_keys_enabled=False,
        )

        assert _primary_key_clauses(rendered) == []
        assert rendered.endswith("ENGINE=MergeTree() ORDER BY (o_orderdate, o_orderkey)")
