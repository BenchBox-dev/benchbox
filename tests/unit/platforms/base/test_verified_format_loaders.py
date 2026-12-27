from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pyarrow as pa
import pytest
from deltalake import write_deltalake
from pyiceberg.catalog.sql import SqlCatalog

from benchbox.platforms.ducklake import DuckLakeAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

ROWS = pa.table({"o_orderkey": [1, 2], "o_comment": ["", "kept"]})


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
