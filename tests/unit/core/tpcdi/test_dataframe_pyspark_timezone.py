from __future__ import annotations

import sys
import time
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tests.utilities.optional_engines import pyspark_skip_reason, pyspark_usable

pytest.importorskip("duckdb")
pytest.importorskip("deltalake")

from deltalake import DeltaTable

from benchbox.core.tpcdi.dataframe.common import Warehouse, conform
from benchbox.core.tpcdi.dataframe.delta_warehouse import DeltaWarehouse
from benchbox.core.tpcdi.dataframe.family.runner import FamilyRun
from benchbox.core.tpcdi.schema import CORE_TABLES
from tests.unit.core.tpcdi import (
    test_dataframe_family_facts as facts,
    test_etl_incremental_facts as sql_facts,
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.usefixtures("spark_runtime_environment"),
    pytest.mark.skipif(sys.platform == "win32", reason="Local Spark on Windows requires Hadoop winutils.exe"),
    pytest.mark.skipif(not pyspark_usable(), reason=pyspark_skip_reason() or "PySpark is usable"),
]

SESSION_ZONE = "America/New_York"
SOURCES = {
    "BatchDate.txt": "2017-07-07\n",
    "Trade.txt": "1|2017-03-12 02:30:00|CMPT|TMB|1|AAA|10|4.05|100|exec|4.10|5000.00|2.00|3.00\n",
    "TradeHistory.txt": "1|2017-03-12 02:30:00|SBMT\n1|2017-03-12 02:45:00|CMPT\n",
    "CashTransaction.txt": "100|2017-03-12 23:30:00|0.10|deposit\n",
    "HoldingHistory.txt": "1|1|0|100\n",
    "WatchHistory.txt": "5|AAA|2017-03-12 00:30:00|ACTV\n6|AAA|2017-03-12 23:30:00|ACTV\n",
}
SPRING_GAP_TIMES = ((23000, "02:30:00"), (24500, "02:45:00"), (33000, "03:30:00"), (34500, "03:45:00"))


@pytest.fixture(params=[SESSION_ZONE, "Asia/Kolkata"], ids=["same-zone", "other-driver-zone"])
def driver_zone(request, monkeypatch) -> Iterator[str]:
    with monkeypatch.context() as environment:
        environment.setenv("TZ", request.param)
        time.tzset()
        yield request.param
    time.tzset()


@pytest.fixture
def context() -> Iterator[object]:
    from benchbox.platforms.dataframe.pyspark_df import PySparkDataFrameAdapter

    with PySparkDataFrameAdapter(
        master="local[2]", app_name="BenchBox-Tests", driver_memory="1g", shuffle_partitions=2
    ) as adapter:
        conf = adapter.spark.conf
        previous = conf.get("spark.sql.session.timeZone")
        conf.set("spark.sql.session.timeZone", SESSION_ZONE)
        try:
            yield adapter.create_context()
        finally:
            conf.set("spark.sql.session.timeZone", previous)


def session_wall_clock() -> datetime:
    return datetime.now(ZoneInfo(SESSION_ZONE)).replace(tzinfo=None)


def test_times_in_a_daylight_saving_gap_reach_delta_unchanged(driver_zone, context, tmp_path):
    batch = tmp_path / "staging"
    batch.mkdir()
    sql_facts.write_batch(batch, 1, SOURCES)
    connection = facts.seeded_without_facts()
    for time_id, value in SPRING_GAP_TIMES:
        connection.execute("INSERT INTO DimTime VALUES (?, ?, 0, '', 0, '', 0, '', false, false)", [time_id, value])
    messages = []
    warehouse = Warehouse(sink=messages.append, tables={name: facts.table_of(connection, name) for name in CORE_TABLES})
    run = FamilyRun(context, warehouse, batch, lambda tables, pending: None)
    run.transforms = replace(
        run.transforms,
        historical=tuple(step for step in run.transforms.historical if step.table in facts.HISTORICAL_TABLES),
    )

    started = session_wall_clock()
    run.historical()
    finished = session_wall_clock()

    delta = DeltaWarehouse(tmp_path / "delta")
    exported = {}
    for name in facts.HISTORICAL_TABLES:
        delta.write(name, warehouse.tables[name])
        exported[name] = conform(DeltaTable(str(delta.path(name))).to_pyarrow_table(), name).to_pylist()
    assert {(row["SK_CreateDateID"], row["SK_CreateTimeID"]) for row in exported["DimTrade"]} == {(20170312, 23000)}
    assert {(row["SK_CloseDateID"], row["SK_CloseTimeID"]) for row in exported["DimTrade"]} == {(20170312, 24500)}
    assert {row["SK_DateID"] for row in exported["FactCashBalances"]} == {20170312}
    assert {row["SK_DateID_DatePlaced"] for row in exported["FactWatches"]} == {20170312}

    emitted = [row for table in messages for row in table.to_pylist()]
    delta.write("DImessages", conform(messages[0], "DImessages"))
    written = DeltaTable(str(delta.path("DImessages"))).to_pyarrow_table().to_pylist()
    assert emitted and written
    for row in emitted:
        assert started <= row["MessageDateAndTime"] <= finished
