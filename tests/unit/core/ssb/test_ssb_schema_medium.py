from __future__ import annotations

import pytest

from benchbox.core.ssb.schema import TABLES

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


class TestLoOrderdateNonNullable:
    def test_ssb_tuned_sort_key_passes_nullable_guard(self):
        from types import SimpleNamespace

        from benchbox.core.tuning.interface import TableTuning, TuningColumn
        from benchbox.platforms.clickhouse.workload import ClickHouseWorkloadMixin

        benchmark = SimpleNamespace(get_schema=lambda: TABLES)
        nullable_by_table = ClickHouseWorkloadMixin._get_nullable_columns_by_table(benchmark)
        nullable_columns = nullable_by_table.get("lineorder", set())

        assert "lo_orderdate" not in nullable_columns

        statement = "CREATE TABLE lineorder (lo_orderkey INTEGER, lo_linenumber INTEGER, lo_orderdate INTEGER)"
        tunings = {
            "lineorder": TableTuning(
                table_name="lineorder",
                sorting=[
                    TuningColumn(name=name, type="INTEGER", order=order)
                    for order, name in enumerate(("lo_orderdate", "lo_orderkey", "lo_linenumber"), start=1)
                ],
            )
        }
        rendered = ClickHouseWorkloadMixin()._translate_schema_statement(
            statement, tunings, nullable_columns=nullable_columns
        )

        assert "ORDER BY (lo_orderdate, lo_orderkey, lo_linenumber)" in rendered
