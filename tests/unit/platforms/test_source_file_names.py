from __future__ import annotations

import bz2
import gzip
import io
import lzma
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import patch

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import zstandard

from benchbox.core.exceptions import ConfigurationError
from benchbox.platforms.dataframe.benchmark_mixin import DataFrameRunOptions
from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter
from benchbox.platforms.dataframe.datafusion_df import DataFusionDataFrameAdapter
from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter
from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter
from benchbox.platforms.datafusion import DataFusionAdapter
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.platforms.hardcharger import HardchargerAdapter
from benchbox.platforms.motherduck import MotherDuckAdapter
from benchbox.platforms.polars_platform import PolarsAdapter
from benchbox.utils.file_format import detect_compression, detect_data_format

pytestmark = [pytest.mark.unit, pytest.mark.medium]

CODECS = {
    "gz": gzip.compress,
    "bz2": bz2.compress,
    "xz": lzma.compress,
    "zst": zstandard.ZstdCompressor().compress,
    "lz4": partial(pa.compress, codec="lz4", asbytes=True),
}
LOADED = {
    "parquet": [
        "orders.parquet",
        "orders.PARQUET",
        "orders.parquet.1",
        "orders.PARQUET.1",
        "orders.1.parquet",
        "orders.snappy.parquet",
        "orders.parquet.snappy",
    ],
    "csv": ["orders.csv", "orders.CSV", "orders.csv.1", "orders.CSV.1", "orders.1.csv"],
    "csv.gz": ["orders.csv.gz", "orders.CSV.GZ", "orders.csv.1.gz"],
    "csv.zst": ["orders.csv.zst", "orders.CSV.ZST", "orders.csv.1.zst"],
    "tbl": ["orders.tbl", "orders.TBL", "orders.tbl.1", "orders.TBL.1", "orders.dat", "orders.DAT", "orders.dat.1"],
    "tbl.gz": ["orders.tbl.gz", "orders.TBL.GZ", "orders.tbl.1.gz", "orders.dat.gz"],
    "tbl.zst": ["orders.tbl.zst", "orders.TBL.ZST", "orders.tbl.1.zst", "orders.dat.zst"],
}
REFUSED = {
    "parquet.gz": ["orders.parquet.gz", "orders.parquet.1.gz"],
    "parquet.zst": ["orders.parquet.zst"],
    "csv.gz": ["orders.csv.gz.1"],
    "csv.bz2": ["orders.csv.bz2"],
    "csv.xz": ["orders.csv.xz"],
    "csv.lz4": ["orders.csv.lz4"],
    "tbl.gz": ["orders.tbl.gz.1"],
    "tbl.zst": ["orders.tbl.zst.1"],
    "tbl.bz2": ["orders.tbl.bz2"],
    "tbl.xz": ["orders.tbl.xz"],
    "tbl.lz4": ["orders.tbl.lz4"],
}
ENGINES = ["duckdb", "motherduck", "hardcharger", "polars", "datafusion", "datafusion-csv"]
DATAFRAMES = {
    "polars": PolarsDataFrameAdapter,
    "pandas": PandasDataFrameAdapter,
    "datafusion": DataFusionDataFrameAdapter,
    "dask": partial(DaskDataFrameAdapter, execution_engine="threaded"),
}


def _cases(names: dict[str, list[str]]) -> list[Any]:
    return [pytest.param(content, name, id=name) for content, group in names.items() for name in group]


class _Benchmark:
    name = "bench"
    scale_factor = 1

    def __init__(self, tables: dict[str, Path | list[Path]]) -> None:
        self.tables = tables

    def get_schema(self) -> dict[str, Any]:
        columns = [{"name": "id", "type": "INTEGER"}, {"name": "label", "type": "VARCHAR"}]
        return {table: {"columns": columns} for table in self.tables}

    def get_create_tables_sql(self, **_: Any) -> str:
        return ";".join(f"CREATE TABLE {table} (id INTEGER, label VARCHAR)" for table in self.tables)


def _source(path: Path, content: str, ids: list[int]) -> Path:
    file_format, _, codec = content.partition(".")
    if file_format == "parquet":
        buffer = io.BytesIO()
        pq.write_table(pa.table({"id": pa.array(ids, pa.int32()), "label": [f"n{i}" for i in ids]}), buffer)
        data = buffer.getvalue()
    else:
        delimiter = "|" if file_format == "tbl" else ","
        data = "".join(f"{i}{delimiter}n{i}\n" for i in ids).encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(CODECS[codec](data) if codec else data)
    return path


def _open(engine: str, benchmark: _Benchmark, directory: Path) -> tuple[Any, Any]:
    name, _, data_format = engine.partition("-")
    work = str(directory / "work")
    if name == "polars":
        adapter: Any = PolarsAdapter(working_dir=work)
    elif name == "datafusion":
        adapter = DataFusionAdapter(working_dir=work, data_format=data_format or "parquet")
    elif name == "hardcharger":
        adapter = HardchargerAdapter(dry_run=True, schema="bench")
    elif name == "motherduck":
        adapter = MotherDuckAdapter(token="token", database="db")
    else:
        adapter = DuckDBAdapter(database_path=":memory:")
    adapter.table_mode = "external"
    if name not in {"polars", "datafusion"}:
        return adapter, duckdb.connect()
    connection = adapter.create_connection()
    adapter.create_schema(benchmark, connection)
    return adapter, connection


def _load(adapter: Any, connection: Any, benchmark: _Benchmark, directory: Path) -> None:
    def rows(connection: Any, sql: str, parameters: Any = None) -> list[Any]:
        return connection.execute(sql, parameters or []).fetchall()

    if isinstance(adapter, HardchargerAdapter):
        with patch.object(adapter, "_rows", side_effect=rows):
            adapter.create_external_tables(benchmark, connection, directory)
    else:
        adapter.create_external_tables(benchmark, connection, directory)


def _tables(connection: Any) -> set[str]:
    if isinstance(connection, duckdb.DuckDBPyConnection):
        return {name for (name,) in connection.execute("SHOW TABLES").fetchall()}
    if hasattr(connection, "get_tables"):
        return set(connection.get_tables())
    return set(connection.catalog().schema().names())


def _rows(connection: Any) -> list[tuple[int, str]]:
    query = "SELECT id, label FROM orders"
    if isinstance(connection, duckdb.DuckDBPyConnection):
        return sorted(connection.execute(query).fetchall())
    if hasattr(connection, "get_table"):
        return sorted(connection.get_table("orders").select("id", "label").collect().rows())
    return sorted(tuple(row.values()) for row in connection.sql(query).to_pylist())


@pytest.mark.parametrize("codec", ["gz", "zst"])
@pytest.mark.parametrize("previous_rows", [False, True])
def test_datafusion_header_only_shards_register_an_empty_table(tmp_path: Path, codec: str, previous_rows: bool) -> None:
    source = tmp_path / f"orders.csv.{codec}"
    source.write_bytes(CODECS[codec](b"id,label\n"))
    benchmark = _Benchmark({"orders": [source]})
    benchmark.csv_has_header = True
    adapter, connection = _open("datafusion", benchmark, tmp_path)
    adapter.table_mode = "native"
    if previous_rows:
        _source(adapter.working_dir / "orders.parquet", "parquet", [1, 2])

    _load(adapter, connection, benchmark, tmp_path)

    assert _rows(connection) == []


@pytest.mark.parametrize("engine", ["datafusion", "datafusion-csv"])
def test_datafusion_streams_numbered_zstd_shards_without_a_system_decoder(
    tmp_path: Path, engine: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _source(tmp_path / "orders.tbl.1.zst", "tbl.zst", [1, 2])
    benchmark = _Benchmark({"orders": [source]})
    adapter, connection = _open(engine, benchmark, tmp_path)
    adapter.table_mode = "native"
    monkeypatch.setenv("PATH", "")

    _load(adapter, connection, benchmark, tmp_path)

    assert _rows(connection) == [(1, "n1"), (2, "n2")]


@pytest.mark.parametrize("codec", ["gz", "zst"])
@pytest.mark.parametrize("extension", ["csv", "tbl", "dat"])
def test_native_duckdb_reads_numbered_compressed_shards(tmp_path: Path, codec: str, extension: str) -> None:
    content = "csv" if extension == "csv" else "tbl"
    shards = [
        _source(tmp_path / f"orders.{extension}.{codec}.{index}", f"{content}.{codec}", ids)
        for index, ids in enumerate(([1, 2], [3]), start=1)
    ]
    for files, count in ((shards[0], 2), (shards, 3)):
        benchmark = _Benchmark({"orders": files})
        adapter = DuckDBAdapter(database_path=":memory:")
        with duckdb.connect() as connection:
            adapter.write_database_marker(connection)
            connection.execute(benchmark.get_create_tables_sql())
            stats, _, _ = adapter.load_data(benchmark, connection, tmp_path)
            assert stats == {"orders": count}
            assert _rows(connection) == [(i, f"n{i}") for i in range(1, count + 1)]


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize(("content", "name"), _cases(LOADED))
def test_external_mode_loads_every_row_of_a_readable_name(tmp_path: Path, engine: str, content: str, name: str) -> None:
    shards = [_source(tmp_path / "a" / name, content, [1, 2, 3]), _source(tmp_path / "b" / name, content, [4, 5])]
    for paths, last in ((shards[:1], 3), (shards, 5)):
        benchmark = _Benchmark({"orders": paths})
        adapter, connection = _open(engine, benchmark, tmp_path)

        if engine.startswith("datafusion") and detect_compression(name) and detect_data_format(name) != "parquet":
            with pytest.raises(ValueError, match="--table-format parquet"):
                _load(adapter, connection, benchmark, tmp_path)
            assert not _tables(connection)
            continue
        _load(adapter, connection, benchmark, tmp_path)

        assert _rows(connection) == [(i, f"n{i}") for i in range(1, last + 1)]


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize(("content", "name"), _cases(REFUSED))
def test_external_mode_refuses_an_unreadable_name_before_creating_a_table(
    tmp_path: Path, engine: str, content: str, name: str
) -> None:
    good = _source(tmp_path / "customer.parquet", "parquet", [1])
    benchmark = _Benchmark({"customer": [good], "orders": [_source(tmp_path / name, content, [1, 2])]})
    adapter, connection = _open(engine, benchmark, tmp_path)

    with pytest.raises(ConfigurationError, match=r"'orders' lists compressed files that cannot be read"):
        _load(adapter, connection, benchmark, tmp_path)

    assert not _tables(connection)


@pytest.mark.parametrize("engine", ["hardcharger", "polars", "datafusion", "datafusion-csv"])
@pytest.mark.parametrize("name", ["orders.vortex", "orders.VORTEX", "orders.vortex.1"])
def test_external_mode_refuses_vortex_on_engines_without_a_reader(tmp_path: Path, engine: str, name: str) -> None:
    good = _source(tmp_path / "customer.parquet", "parquet", [1])
    benchmark = _Benchmark({"customer": [good], "orders": [_source(tmp_path / name, "csv", [1])]})
    adapter, connection = _open(engine, benchmark, tmp_path)

    with pytest.raises(ConfigurationError, match="cannot read the vortex source"):
        _load(adapter, connection, benchmark, tmp_path)

    assert not _tables(connection)


@pytest.mark.parametrize("platform", list(DATAFRAMES))
@pytest.mark.parametrize(("content", "name"), _cases(LOADED))
def test_dataframe_runs_load_every_row_of_a_readable_name(
    tmp_path: Path, platform: str, content: str, name: str
) -> None:
    source = _source(tmp_path / name, content, [1, 2, 3])
    adapter = DATAFRAMES[platform](working_dir=str(tmp_path / "work"))
    options = DataFrameRunOptions(prefer_parquet=False)

    context = adapter.load_benchmark_into_context(
        _Benchmark({"orders": [source]}), tmp_path, scale_factor=1, options=options
    )

    assert adapter.get_row_count(context.get_table("orders").native) == 3
