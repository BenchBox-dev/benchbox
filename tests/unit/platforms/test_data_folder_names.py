from __future__ import annotations

from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.platforms.base.data_loading import DuckDBParquetHandler
from benchbox.platforms.base.external_scan import detect_external_scan
from benchbox.utils.hive_paths import hive_parquet_select

pl = pytest.importorskip("polars")

pytestmark = [pytest.mark.unit, pytest.mark.medium]

FOLDERS = ["k=w", "g[1]x", "k=v/g[1]x"]
ROWS = [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}]


def parquet_files(root: Path) -> list[Path]:
    root.mkdir(parents=True)
    paths = [root / "t.parquet", root / "u.parquet"]
    for path, row in zip(paths, ROWS):
        pq.write_table(pa.Table.from_pylist([row]), path)
    return paths


@pytest.mark.parametrize("folder", FOLDERS)
def test_duckdb_reads_keep_the_file_columns_under_any_folder_name(tmp_path, folder):
    files = parquet_files(tmp_path / folder / "data")
    text = tmp_path / folder / "data" / "t.csv"
    text.write_text("1,a\n2,b\n", encoding="utf-8")
    handler = DuckDBParquetHandler(object())
    with duckdb.connect() as connection:
        connection.execute("CREATE TABLE t (id BIGINT, name VARCHAR)")
        assert handler.load_table("t", files[0], connection, None, None) == 1
        assert handler.load_table_bulk("t", files, connection, None, None) == 2
        for source in (files, [text]):
            scan = detect_external_scan(source, table_name="t")
            result = connection.execute(f"SELECT * FROM {scan.expression} ORDER BY ALL")
            assert len(result.description) == 2
            assert len(result.fetchall()) == 2


@pytest.mark.parametrize("folder", FOLDERS)
def test_polars_loads_only_the_file_columns_under_any_folder_name(tmp_path, folder):
    from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter
    from benchbox.platforms.polars_platform import PolarsAdapter

    files = parquet_files(tmp_path / folder / "data")
    text = [tmp_path / folder / "data" / f"t.csv.{part}" for part in (1, 2)]
    for path, row in zip(text, ROWS):
        path.write_text(f"{row['id']},{row['name']}\n", encoding="utf-8")
    adapter = PolarsDataFrameAdapter()
    platform = PolarsAdapter(working_dir=str(tmp_path / "work"))

    assert adapter.read_parquet(files[0]).collect().to_dicts() == ROWS[:1]
    assert adapter.read_csv(text[0], delimiter=",", has_header=False).collect().width == 2
    assert platform._load_parquet(files).collect().to_dicts() == ROWS
    loaded = platform._load_csv(text, ",", ["id", "name"]).collect()
    assert loaded.sort("id").to_dicts() == ROWS


@pytest.mark.parametrize("folder", FOLDERS)
def test_hive_reads_ignore_key_folders_above_the_table(tmp_path, folder):
    from benchbox.platforms.polars_compat import scan_hive_parquet

    files = []
    for key in ("F", "O"):
        path = tmp_path / folder / "t" / f"status={key}" / "part-00000.parquet"
        path.parent.mkdir(parents=True)
        pq.write_table(pa.table({"id": [1]}), path)
        files.append(path)
    columns = {"id": "BIGINT", "status": "VARCHAR"}
    expected = [{"id": 1, "status": "F"}, {"id": 1, "status": "O"}]

    assert scan_hive_parquet(files, columns, rechunk=True).collect().to_dicts() == expected
    with duckdb.connect() as connection:
        loaded = connection.sql(f"{hive_parquet_select(files, columns)} ORDER BY status").to_arrow_table()
    assert loaded.to_pylist() == expected


def test_hive_reads_refuse_a_folder_that_would_replace_a_column(tmp_path):
    from benchbox.platforms.polars_compat import scan_hive_parquet

    path = tmp_path / "ID=9" / "t" / "status=F" / "part-00000.parquet"
    path.parent.mkdir(parents=True)
    pq.write_table(pa.table({"id": [1]}), path)
    columns = {"id": "BIGINT", "status": "VARCHAR"}

    for read in (hive_parquet_select, lambda files, types: scan_hive_parquet(files, types, rechunk=True)):
        with pytest.raises(ValueError, match="named like a column"):
            read([path], columns)
