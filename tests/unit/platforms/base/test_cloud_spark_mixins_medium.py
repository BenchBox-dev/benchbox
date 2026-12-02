from __future__ import annotations

import pytest

from benchbox.core.tuning.ddl_generator import ColumnDefinition
from tests.unit.platforms.base.test_cloud_spark_mixins import StubDeltaDDL, _col, _table_tuning

pytestmark = [pytest.mark.unit, pytest.mark.medium]


class TestGenerateCreateTableDDL:
    def _columns(self):
        return [
            ColumnDefinition(name="id", data_type="BIGINT"),
            ColumnDefinition(name="name", data_type="VARCHAR(255)"),
        ]

    def test_delta_layout_with_partitioning(self):
        mixin = StubDeltaDDL()
        tt = _table_tuning(partitioning=[_col("l_shipdate", "DATE", order=1)])
        ddl = mixin.generate_create_table_ddl("lineitem", self._columns(), layout=mixin.generate_table_layout(tt))
        assert "USING DELTA" in ddl
        assert "PARTITIONED BY (l_shipdate)" in ddl
