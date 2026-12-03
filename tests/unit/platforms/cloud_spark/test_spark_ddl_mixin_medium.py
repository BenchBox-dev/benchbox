from __future__ import annotations

import pytest

from benchbox.core.tuning import TuningColumn
from benchbox.core.tuning.ddl_generator import ColumnDefinition
from benchbox.core.tuning.interface import TableTuning
from tests.unit.platforms.cloud_spark.test_spark_ddl_mixin import MockSparkAdapter

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


class TestMixinCreateTableDDL:
    def test_delta_create_table(self) -> None:
        adapter = MockSparkAdapter()
        columns = [
            ColumnDefinition("o_orderkey", "BIGINT"),
            ColumnDefinition("o_orderdate", "DATE"),
        ]
        table_tuning = TableTuning(
            table_name="orders",
            partitioning=[TuningColumn(name="o_orderdate", type="DATE", order=1)],
        )
        ddl = adapter.generate_create_table_ddl("orders", columns, adapter.generate_table_layout(table_tuning))

        assert "CREATE TABLE orders" in ddl
        assert "USING DELTA" in ddl
        assert "PARTITIONED BY (o_orderdate)" in ddl
