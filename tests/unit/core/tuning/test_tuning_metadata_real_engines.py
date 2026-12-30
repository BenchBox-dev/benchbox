from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from benchbox.core.tuning.interface import UnifiedTuningConfiguration
from benchbox.core.tuning.metadata import TuningMetadataManager

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def _datafusion(tmp_path: Path) -> Any:
    pytest.importorskip("datafusion")
    from benchbox.platforms.datafusion import DataFusionAdapter

    return DataFusionAdapter(working_dir=str(tmp_path), tuning_enabled=True)


def _clickhouse_local(tmp_path: Path) -> Any:
    pytest.importorskip("chdb")
    from benchbox.platforms.clickhouse_local import ClickHouseLocalAdapter

    return ClickHouseLocalAdapter(database_path=str(tmp_path / "clickhouse"), tuning_enabled=True)


def _spark(tmp_path: Path) -> Any:
    if sys.platform == "win32":
        pytest.skip("Local Spark on Windows requires Hadoop winutils.exe setup")
    pytest.importorskip("pyspark")
    from benchbox.platforms.pyspark import ensure_compatible_java, is_java_compatible
    from benchbox.platforms.spark import SparkAdapter

    version, _ = ensure_compatible_java()
    if not is_java_compatible(version):
        pytest.skip("Spark requires a compatible Java runtime")
    return SparkAdapter(
        master="local[1]", database="tuning", warehouse_dir=str(tmp_path / "warehouse"), tuning_enabled=True
    )


@pytest.fixture(
    params=[
        pytest.param(_datafusion, id="datafusion"),
        pytest.param(_clickhouse_local, id="clickhouse-local"),
        pytest.param(_spark, id="spark"),
    ]
)
def tuned_run(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[tuple[Any, Any]]:
    with patch.dict(os.environ, {"PYSPARK_PYTHON": sys.executable, "SPARK_LOCAL_IP": "127.0.0.1"}):
        adapter = request.param(tmp_path)
        adapter.unified_tuning_configuration = UnifiedTuningConfiguration()
        adapter.benchmark_instance = _benchmark("orders")
        connection = adapter.create_connection()
        try:
            yield adapter, connection
        finally:
            adapter.close_connection(connection)


def _benchmark(table: str) -> SimpleNamespace:
    return SimpleNamespace(name="tiny", _name="tiny", scale_factor=1.0, get_schema=lambda: {table: {}})


def test_tuning_records_survive_a_round_trip_on_a_real_connection(tuned_run: tuple[Any, Any]) -> None:
    adapter, connection = tuned_run
    settings = adapter.unified_tuning_configuration
    manager = TuningMetadataManager(adapter, connection=connection)

    assert adapter.ensure_tuned_run_marker(connection) is True
    assert manager.validate_unified_tunings(settings).is_valid is False

    assert adapter.save_tuning_metadata(connection) is True
    assert manager.validate_unified_tunings(settings).errors == []
    assert manager.tuned_records_apply_to_this_benchmark() is True

    adapter.benchmark_instance = _benchmark("store_sales")
    assert manager.tuned_records_apply_to_this_benchmark() is False
    assert manager.validate_unified_tunings(settings).is_valid is False


def test_a_managed_spark_connection_that_returns_no_rows_can_still_be_marked() -> None:
    statements: list[str] = []

    def execute_query(_connection: Any, sql: str, _query_id: str) -> dict[str, Any]:
        if sql.lstrip().upper().startswith("SELECT COLUMN_NAME FROM"):
            writer = statements[0].split("'run_kind', '")[1].split("'")[0]
            return {"status": "SUCCESS", "results": [(writer,)]}
        if sql.lstrip().upper().startswith("SELECT"):
            return {"status": "SUCCESS", "results": [("orders", 1, "tuned")] if statements else []}
        if sql.lstrip().upper().startswith("INSERT"):
            statements.append(sql)
        return {"status": "SUCCESS"}

    adapter = SimpleNamespace(
        platform_name="Fabric Spark",
        execute_query=execute_query,
        benchmark_instance=_benchmark("orders"),
        _current_benchmark=lambda: _benchmark("orders"),
    )
    manager = TuningMetadataManager(adapter, connection={"session_id": "s"})

    assert manager.write_tuned_run_marker() is True
    assert manager.save_unified_tunings(UnifiedTuningConfiguration()) is True
    markers = [statement for statement in statements if "'orders'" in statement]
    assert "'orders', 1, 'tuned'" in markers[0]
    assert "'orders', 1, 'tuned'" not in markers[-1]
    assert "'orders', 1," in markers[-1]
