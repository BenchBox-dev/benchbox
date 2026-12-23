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


def _stored_codec(connection) -> str | None:
    row = connection.execute(
        "SELECT value FROM ducklake_options('lake') WHERE option_name = 'parquet_compression'"
    ).fetchone()
    return row[0] if row else None


@pytest.mark.parametrize(("requested", "expected"), [(None, "gzip"), ("snappy", "snappy")])
def test_the_ducklake_platform_keeps_a_stored_codec_unless_one_is_named(
    tmp_path: Path, requested: str | None, expected: str
) -> None:
    config = {"metadata_path": str(tmp_path / "lake.ducklake"), "data_path": str(tmp_path / "data")}
    connection = DuckLakeAdapter.from_config({**config, "options": {"parquet_compression": "gzip"}}).create_connection()
    connection.close()
    adapter = DuckLakeAdapter.from_config({**config, "options": {"parquet_compression": requested}})

    connection = adapter.create_connection()
    try:
        assert _stored_codec(connection) == expected
    finally:
        connection.close()
    assert adapter.get_platform_info()["configuration"]["write_parquet_compression"] == expected


def test_a_ducklake_catalog_that_refuses_the_codec_still_connects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import duckdb

    from benchbox.platforms.duckdb import DuckDBAdapter

    class _ReadOnlyCatalog:
        def execute(self, sql: str):
            if "set_option" in sql:
                raise duckdb.InvalidInputException("catalog is read-only")
            return self

        def fetchone(self):
            return None

        def cursor(self):
            return self

        def close(self):
            pass

    monkeypatch.setattr(DuckDBAdapter, "create_connection", lambda self, **_: _ReadOnlyCatalog())
    adapter = DuckLakeAdapter(metadata_path=str(tmp_path / "l.ducklake"), data_path=str(tmp_path / "data"))

    adapter.create_connection()

    assert adapter.get_platform_info()["configuration"]["write_parquet_compression"] is None
