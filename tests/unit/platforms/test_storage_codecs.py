from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pyarrow.parquet as pq
import pytest

from benchbox.platforms._spark_helpers import apply_default_storage_codecs
from benchbox.platforms.datafusion import DataFusionAdapter
from benchbox.platforms.ducklake import DuckLakeAdapter

pytestmark = [pytest.mark.unit, pytest.mark.fast]

PARQUET = "spark.sql.parquet.compression.codec"
ORC = "spark.sql.orc.compression.codec"


class _Session:
    def __init__(self, external: set[str]) -> None:
        self.runtime: dict[str, str] = {}
        self.conf = SimpleNamespace(set=self.runtime.__setitem__)
        self.sparkContext = SimpleNamespace(getConf=lambda: SimpleNamespace(contains=external.__contains__))


@pytest.mark.parametrize(
    ("external", "benchbox_conf", "expected"),
    [
        (set(), {}, {PARQUET: "zstd", ORC: "zstd"}),
        ({PARQUET}, {}, {ORC: "zstd"}),
        (set(), {ORC: "snappy"}, {PARQUET: "zstd"}),
    ],
)
def test_spark_codecs_are_set_only_where_nobody_chose_one(
    external: set[str], benchbox_conf: dict[str, str], expected: dict[str, str]
) -> None:
    session = _Session(external)

    apply_default_storage_codecs(session, benchbox_conf)

    assert session.runtime == expected


def test_a_connect_session_keeps_the_server_codecs() -> None:
    class _ConnectSession(_Session):
        @property
        def sparkContext(self):
            raise NotImplementedError

        @sparkContext.setter
        def sparkContext(self, value):
            pass

    session = _ConnectSession(set())

    apply_default_storage_codecs(session, {})

    assert session.runtime == {}


@pytest.mark.parametrize(("requested", "written"), [(None, "ZSTD"), ("snappy", "SNAPPY")])
def test_the_ducklake_platform_writes_the_requested_codec(tmp_path: Path, requested: str | None, written: str) -> None:
    config = {"metadata_path": str(tmp_path / "lake.ducklake"), "data_path": str(tmp_path / "data")}
    if requested:
        config["options"] = {"parquet_compression": requested}
    adapter = DuckLakeAdapter.from_config(config)
    connection = adapter.create_connection()
    try:
        connection.execute("CREATE TABLE t AS SELECT range AS k FROM range(20000)")
    finally:
        connection.close()

    files = list((tmp_path / "data").rglob("*.parquet"))
    assert files
    assert {pq.read_metadata(path).row_group(0).column(0).compression for path in files} == {written}


def test_datafusion_reports_the_codec_of_its_parquet_conversion(tmp_path: Path) -> None:
    adapter = DataFusionAdapter(working_dir=str(tmp_path / "wd"), data_format="parquet")

    assert adapter.get_platform_info()["configuration"]["conversion_parquet_compression"] == "zstd"


def test_datafusion_replaces_an_older_snappy_working_copy(tmp_path: Path) -> None:
    import pyarrow as pa

    adapter = DataFusionAdapter(working_dir=str(tmp_path / "wd"), data_format="parquet")
    source = tmp_path / "nation.tbl"
    source.write_text("0|ALGERIA|0|x|\n", encoding="utf-8")
    stale = tmp_path / "wd" / "nation.parquet"
    pq.write_table(pa.table({"n_nationkey": [9]}), stale, compression="snappy")
    connection = adapter.create_connection()
    pq.write_table(pa.table({"n_nationkey": [9]}), stale, compression="snappy")

    adapter._load_table_parquet(connection, "nation", [source], tmp_path)

    assert pq.read_metadata(stale).row_group(0).column(0).compression == "ZSTD"


def test_delta_maintenance_results_record_the_writer_codec(tmp_path: Path) -> None:
    import pyarrow as pa

    from benchbox.platforms.dataframe.delta_lake_maintenance import DeltaLakeMaintenanceOperations

    operations = DeltaLakeMaintenanceOperations()
    path = tmp_path / "t"

    inserted = operations.insert_rows(path, pa.table({"k": [1, 2]}), mode="overwrite")
    updated = operations.update_rows(path, "k = 1", {"k": "3"})
    deleted = operations.delete_rows(path, "k = 3")
    merged = operations.merge_rows(path, pa.table({"k": [2]}), "target.k = source.k", {"k": "source.k"}, None)
    optimized = operations.optimize_table(path)

    for result in (inserted, updated, deleted, merged, optimized):
        assert result.success, result.error_message
        assert result.metrics["writer_codec"] == "zstd"
