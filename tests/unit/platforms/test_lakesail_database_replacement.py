from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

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
@pytest.mark.parametrize("phase", ["marker", "schema"])
def test_load_keeps_functions_and_leftover_directories(mock_pyspark, platform, phase):
    from benchbox.platforms.lakesail import LakeSailAdapter
    from benchbox.platforms.velox import VeloxAdapter

    adapter_class = {"lakesail": LakeSailAdapter, "velox": VeloxAdapter}[platform]
    benchmark = SimpleNamespace(get_schema=lambda: {"orders": {}})
    adapter = adapter_class(database="bench", table_format="parquet")
    adapter.benchmark_instance = benchmark
    warehouse = _LeftoverWarehouse({"unregistered_data"})
    warehouse.functions = [SimpleNamespace(name="keep_me", isTemporary=False)]
    if phase == "marker":
        adapter.write_database_marker(warehouse)
        assert warehouse.directories == {"unregistered_data"}
    else:
        with patch.object(adapter, "_create_schema_with_tuning", return_value="CREATE TABLE orders (id INT)"):
            adapter.create_schema(benchmark, warehouse)
        assert warehouse.directories == {"unregistered_data", "orders"}
    assert [function.name for function in warehouse.functions] == ["keep_me"]


@pytest.mark.parametrize("platform", ["spark", "pyspark", "lakesail"])
@pytest.mark.parametrize("inventory", ["persistent", "denied", "temporary"])
def test_forced_cascade_requires_function_inspection(mock_pyspark, platform, inventory):
    from benchbox.platforms.lakesail import LakeSailAdapter
    from benchbox.platforms.pyspark.sql_adapter import PySparkSQLAdapter
    from benchbox.platforms.spark import SparkAdapter

    adapter_class = {"spark": SparkAdapter, "pyspark": PySparkSQLAdapter, "lakesail": LakeSailAdapter}[platform]
    _, session = mock_pyspark
    adapter = adapter_class(database="bench", force_recreate=True)
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"orders": {}})
    session.catalog.listTables.return_value = [SimpleNamespace(name="orders", isTemporary=False)]
    session.catalog.listFunctions.return_value = [
        SimpleNamespace(name="abs", isTemporary=True),
        SimpleNamespace(name="orders_view", isTemporary=inventory == "temporary"),
    ]
    if inventory == "denied":
        session.catalog.listFunctions.side_effect = RuntimeError("function inventory denied")

    adapter._spark_session = session
    with (
        patch.object(adapter, "check_server_database_exists", return_value=True),
        patch.object(adapter, "create_connection", return_value=session),
        patch.object(adapter, "close_connection"),
    ):
        if inventory == "temporary":
            adapter.handle_existing_database()
            session.sql.assert_any_call("DROP DATABASE IF EXISTS bench CASCADE")
        else:
            reason = "orders_view" if inventory == "persistent" else "function inventory denied"
            with pytest.raises(RuntimeError, match=reason):
                adapter.handle_existing_database()
            session.sql.assert_not_called()
