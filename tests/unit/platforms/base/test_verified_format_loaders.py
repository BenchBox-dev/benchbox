from __future__ import annotations

import gzip
import io
import os
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pyarrow as pa
import pytest
from deltalake import write_deltalake
from pyiceberg.catalog.sql import SqlCatalog

from benchbox.core.platform_manifest import get_all_platform_aliases
from benchbox.core.platform_registry import PlatformRegistry
from benchbox.platforms.base.data_loading import SchemaInspector
from benchbox.platforms.base.format_capabilities import (
    get_preferred_format,
    get_supported_formats,
    normalize_platform_key,
)
from benchbox.platforms.ducklake import DuckLakeAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

ROWS = pa.table({"o_orderkey": [1, 2], "o_comment": ["", "kept"]})


@pytest.mark.parametrize("key, metadata", PlatformRegistry.get_all_platform_metadata().items())
def test_registry_names_select_the_same_loader(key, metadata):
    expected = {
        "clickhouse-local": "clickhouse",
        "clickhouse-server": "clickhouse",
        "databricks-df": "databricks",
        "pg-duckdb": "pg_duckdb",
    }.get(key, key)
    assert normalize_platform_key(key) == expected
    assert normalize_platform_key(metadata["display_name"]) == expected
    assert get_supported_formats(metadata["display_name"]) == get_supported_formats(key)


@pytest.mark.parametrize("alias, key", get_all_platform_aliases().items())
def test_registry_aliases_select_the_same_loader(alias, key):
    assert normalize_platform_key(alias) == normalize_platform_key(key)


@pytest.mark.parametrize("key", ["pg_duckdb", "pg-duckdb"])
def test_pg_duckdb_excludes_unbacked_formats(key):
    assert {"delta", "iceberg"}.isdisjoint(get_supported_formats(key))


@pytest.mark.parametrize("platform", ["bigquery", "snowflake", "clickhouse-cloud"])
def test_external_tables_need_storage_configuration(platform):
    assert get_supported_formats(platform, table_mode="external") == ["parquet", "tbl", "csv"]


@pytest.mark.parametrize(
    "platform, extra",
    [
        ("DuckLake", ["ducklake", "delta", "iceberg"]),
        ("Starburst", ["delta", "iceberg"]),
        ("PySpark SQL", []),
    ],
)
def test_table_folders_only_follow_proven_native_loaders(platform, extra):
    assert get_supported_formats(platform) == ["tbl", "parquet", "csv", *extra]
    assert get_preferred_format(platform, [*extra, "parquet"]) == "parquet"


def test_native_table_folder_loaders_do_not_enable_external_registration():
    assert get_supported_formats("Starburst", table_mode="external") == ["parquet"]
    assert get_supported_formats("DuckLake", table_mode="external") == []


def test_empty_first_line_rewinds():
    fh = io.StringIO("\n1|2\n")
    assert SchemaInspector.get_column_count(SimpleNamespace(), "t1", fh, "|") is None
    assert fh.readline() == "\n"


@pytest.mark.parametrize(
    ("null_marker", "expected_text"),
    [("", ["007", None, "\\N"]), (None, ["007", "", "\\N"]), ("\\N", ["007", "", None])],
)
@pytest.mark.parametrize("compressed", [True, False], ids=["gzip-trailing", "plain"])
def test_datafusion_tbl_applies_null_marker_and_string_columns(tmp_path, null_marker, expected_text, compressed):
    pytest.importorskip("datafusion")
    from benchbox.platforms.dataframe.datafusion_df import DataFusionDataFrameAdapter

    rows = "1|007|10|01\n2|||02\n3|\\N|30|03\n"
    if compressed:
        path = tmp_path / "t.tbl.gz"
        with gzip.open(path, "wt") as handle:
            handle.write(rows.replace("\n", "|\n"))
    else:
        path = tmp_path / "t.tbl"
        path.write_text(rows)

    frame = DataFusionDataFrameAdapter().read_csv(
        path,
        delimiter="|",
        has_header=False,
        column_names=["k", "code", "n", "zip"],
        null_marker=null_marker,
        string_columns=["code", "zip"],
    )

    table = frame.to_arrow_table()
    assert table.column("code").to_pylist() == expected_text
    assert table.column("n").to_pylist() == [10, None, 30]
    assert table.column("zip").to_pylist() == ["01", "02", "03"]


def _delta_table(root: Path) -> Path:
    write_deltalake(str(root / "orders"), ROWS)
    return root / "orders"


def _iceberg_table(root: Path) -> Path:
    catalog = SqlCatalog("test", uri=f"sqlite:///{root}/catalog.db", warehouse=f"file://{root}")
    catalog.create_namespace("ns")
    catalog.create_table("ns.orders", schema=ROWS.schema, location=f"file://{root}/orders").append(ROWS)
    catalog.engine.dispose()
    return root / "orders"


def _ducklake_table(root: Path) -> Path:
    table_dir = root / "orders"
    table_dir.mkdir()
    with duckdb.connect() as connection:
        connection.execute("LOAD ducklake")
        connection.execute(f"ATTACH 'ducklake:{table_dir}/metadata.ducklake' AS source (DATA_PATH '{table_dir}/data')")
        connection.register("rows", ROWS)
        connection.execute("CREATE TABLE source.main.orders AS SELECT * FROM rows")
    return table_dir


@pytest.mark.parametrize(
    ("format_name", "build"), [("delta", _delta_table), ("iceberg", _iceberg_table), ("ducklake", _ducklake_table)]
)
def test_ducklake_engine_loads_table_folder_into_the_lake(tmp_path, monkeypatch, format_name, build):
    if extensions := os.environ.get("DUCKDB_EXTENSION_DIRECTORY"):
        monkeypatch.setenv("HOME", str(tmp_path))
        (tmp_path / ".duckdb").mkdir()
        (tmp_path / ".duckdb" / "extensions").symlink_to(extensions, target_is_directory=True)
    source_root = tmp_path / "source"
    source_root.mkdir()
    adapter = DuckLakeAdapter(metadata_path=str(tmp_path / "lake.ducklake"), data_path=str(tmp_path / "data"))
    adapter.requested_table_format = format_name
    connection = adapter.create_connection()
    try:
        table_dir = build(source_root)
        connection.execute("CREATE TABLE orders(o_orderkey BIGINT, o_comment VARCHAR)")

        stats, _, _ = adapter.load_data(SimpleNamespace(tables={"orders": [table_dir]}), connection, source_root)

        assert stats == {"orders": 2}
        assert connection.execute("SELECT * FROM lake.main.orders ORDER BY 1").fetchall() == [(1, ""), (2, "kept")]
    finally:
        adapter.close_connection(connection)
