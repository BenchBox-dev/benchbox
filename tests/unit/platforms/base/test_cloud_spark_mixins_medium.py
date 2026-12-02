from __future__ import annotations

import pytest

from benchbox.core.tuning.ddl_generator import ColumnDefinition
from benchbox.core.tuning.interface import (
    TableTuning,
    TuningColumn,
)
from benchbox.platforms.base.cloud_spark.mixins import (
    SparkDDLGeneratorMixin,
    SparkTableFormat,
)

pytestmark = [pytest.mark.unit, pytest.mark.medium]


class StubDeltaDDL(SparkDDLGeneratorMixin):
    table_format = SparkTableFormat.DELTA


def _col(name: str, col_type: str = "INTEGER", order: int = 1) -> TuningColumn:
    return TuningColumn(name=name, type=col_type, order=order)


def _table_tuning(
    *,
    partitioning=None,
    clustering=None,
    distribution=None,
    sorting=None,
) -> TableTuning:
    return TableTuning(
        table_name="test_table",
        partitioning=partitioning,
        clustering=clustering,
        distribution=distribution,
        sorting=sorting,
    )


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
