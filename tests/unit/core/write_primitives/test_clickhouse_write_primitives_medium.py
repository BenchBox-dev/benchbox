from __future__ import annotations

import pytest

from benchbox.core.write_primitives.benchmark import WritePrimitivesBenchmark

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.fixture()
def wp(tmp_path):
    return WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)


def test_supported_operations_are_not_skipped(wp):
    for operation_id in (
        "insert_single_row",
        "update_single_row_pk",
        "delete_single_row_pk",
        "ddl_alter_table_add_column",
    ):
        sql, reason = wp._get_effective_write_sql(wp.get_operation(operation_id), platform_key="clickhouse")
        assert reason is None
        assert sql
