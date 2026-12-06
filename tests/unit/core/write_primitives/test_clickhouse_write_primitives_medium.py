from __future__ import annotations

import pytest

from tests.unit.core.write_primitives.test_clickhouse_write_primitives import wp

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def test_supported_operations_are_not_skipped(wp):
    for operation_id in (
        "insert_single_row",
        "update_single_row_pk",
        "delete_single_row_pk",
        "ddl_alter_table_add_column",
        "update_conditional_multi_column",
        "delete_with_aggregation",
    ):
        sql, reason = wp._get_effective_write_sql(wp.get_operation(operation_id), platform_key="clickhouse")
        assert reason is None
        assert sql
