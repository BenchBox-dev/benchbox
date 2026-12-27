from __future__ import annotations

import re
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tests.unit.platforms.test_lakesail_coverage import _LeftoverWarehouse, mock_pyspark

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def test_velox_keeps_a_users_table_and_does_not_advise_a_force_it_rejects(mock_pyspark):
    from benchbox.platforms.velox import VeloxAdapter

    adapter = VeloxAdapter(database="bench")
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"orders": {}})
    warehouse = _LeftoverWarehouse({"orders"})
    warehouse.tables = ["orders"]

    with pytest.raises(RuntimeError, match=r"refusing to replace table\(s\) orders.*DROP DATABASE") as refusal:
        adapter.write_database_marker(warehouse)

    assert "--force" not in str(refusal.value)
    assert warehouse.tables == ["orders"]


@pytest.mark.parametrize("platform", ["lakesail", "velox"])
def test_leftover_table_directories_are_cleared_before_the_marker_is_created(mock_pyspark, platform):
    from benchbox.platforms.lakesail import LakeSailAdapter
    from benchbox.platforms.velox import VeloxAdapter

    adapter_class = {"lakesail": LakeSailAdapter, "velox": VeloxAdapter}[platform]
    benchmark = SimpleNamespace(get_schema=lambda: {"orders": {}})
    adapter = adapter_class(database="bench", table_format="parquet")
    adapter.benchmark_instance = benchmark
    warehouse = _LeftoverWarehouse({"orders"})

    adapter.write_database_marker(warehouse)
    with patch.object(adapter, "_create_schema_with_tuning", return_value="CREATE TABLE orders (id INT)"):
        adapter.create_schema(benchmark, warehouse)

    assert warehouse.tables == ["benchbox_database_marker", "orders"]
