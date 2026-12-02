from __future__ import annotations

import re
from unittest.mock import Mock

import pytest

from benchbox.core.tuning.interface import (
    TableTuning,
    TuningColumn,
)
from benchbox.platforms.clickhouse.workload import ClickHouseWorkloadMixin

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]

ORDERS_STATEMENT_WITH_PRIMARY_KEY = (
    "CREATE TABLE orders (\n"
    "    o_orderkey INTEGER NOT NULL,\n"
    "    o_custkey INTEGER NOT NULL,\n"
    "    o_orderdate DATE NOT NULL,\n"
    "    o_comment VARCHAR(79) NOT NULL,\n"
    "    PRIMARY KEY (o_orderkey)\n"
    ")"
)


class _Host(ClickHouseWorkloadMixin):
    def __init__(self):
        self.logger = Mock()


def _sorting(*names: str) -> list[TuningColumn]:
    return [TuningColumn(name=name, type="INTEGER", order=position) for position, name in enumerate(names, start=1)]


def _orders_tuning(sorting: tuple[str, ...] = (), clustering: tuple[str, ...] = ()) -> TableTuning:
    return TableTuning(
        table_name="ORDERS",
        sorting=_sorting(*sorting) if sorting else None,
        clustering=_sorting(*clustering) if clustering else None,
    )


def _primary_key_clauses(ddl: str) -> list[str]:
    return re.findall(r"PRIMARY\s+KEY[^\n]*", ddl, flags=re.IGNORECASE)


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
