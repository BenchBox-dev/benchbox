from __future__ import annotations

import gzip
import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import duckdb
import pytest

from benchbox.core.amplab.benchmark import AMPLabBenchmark
from benchbox.core.clickbench.benchmark import ClickBenchBenchmark
from benchbox.core.connection import DatabaseConnection
from benchbox.core.nyctaxi.benchmark import NYCTaxiBenchmark
from benchbox.core.read_primitives.benchmark import ReadPrimitivesBenchmark
from benchbox.core.ssb.benchmark import SSBBenchmark
from benchbox.core.tsbs_devops.benchmark import TSBSDevOpsBenchmark

pytestmark = [pytest.mark.unit, pytest.mark.medium]

ROWS = 40
LOADERS: dict[str, tuple[type, str, str]] = {
    "ssb": (SSBBenchmark, "setup_database", "|"),
    "clickbench": (ClickBenchBenchmark, "setup_database", "|"),
    "amplab": (AMPLabBenchmark, "setup_database", "|"),
    "nyctaxi": (NYCTaxiBenchmark, "setup_database", ","),
    "tsbs_devops": (TSBSDevOpsBenchmark, "setup_database", ","),
    "read_primitives_load": (ReadPrimitivesBenchmark, "load_data_to_database", "|"),
    "read_primitives_setup": (ReadPrimitivesBenchmark, "setup_database", "|"),
}


def _benchmark(name: str, directory: Path) -> Any:
    benchmark = LOADERS[name][0](scale_factor=0.01, output_dir=directory)
    benchmark._data_generated = True
    return benchmark


def _schema_sql(benchmark: Any) -> str:
    if isinstance(benchmark, TSBSDevOpsBenchmark):
        return benchmark.get_create_tables_sql(dialect="standard", include_constraints=False)
    return benchmark.get_create_tables_sql()


def _value_sql(column_type: str) -> str:
    if column_type.startswith("TIMESTAMP"):
        return "TIMESTAMP '2019-01-01 00:00:00' + to_seconds(i)"
    if column_type == "DATE":
        return "DATE '2019-01-01' + CAST(i AS INTEGER)"
    if column_type == "BOOLEAN":
        return "i % 2 = 0"
    if column_type.startswith(("VARCHAR", "CHAR")):
        return "chr(CAST(65 + i % 26 AS INTEGER))"
    return "i % 90"


def _write_tables(benchmark: Any, name: str, directory: Path, layout: str) -> dict[str, Any]:
    source = duckdb.connect()
    source.execute(_schema_sql(benchmark))
    delimiter = LOADERS[name][2]
    header = delimiter == ","
    tables: dict[str, Any] = {}
    for (table,) in source.execute("SHOW TABLES").fetchall():
        columns = source.execute(f"DESCRIBE {table}").fetchall()
        select = ", ".join(f'{_value_sql(column[1])} AS "{column[0]}"' for column in columns)
        parquet = layout.startswith("parquet")
        suffix = "parquet" if parquet else ("csv" if header else "tbl")
        compression = ".gz" if layout.endswith("gzip") else ""
        sharded = layout.endswith("sharded")
        bounds = [(0, ROWS // 2), (ROWS // 2, ROWS)] if sharded else [(0, ROWS)]
        paths = []
        for index, (start, stop) in enumerate(bounds):
            shard = f".{index + 1}" if sharded and not parquet else (f"_{index}" if sharded else "")
            path = directory / f"{table}{shard if parquet else ''}.{suffix}{'' if parquet else shard}{compression}"
            options = "FORMAT PARQUET" if parquet else f"DELIMITER '{delimiter}', HEADER {str(header).lower()}"
            source.execute(f"COPY (SELECT {select} FROM range({start}, {stop}) t(i)) TO '{path}' ({options})")
            paths.append(path)
        tables[table] = paths if sharded else paths[0]
    return tables


def _load(benchmark: Any, name: str, connection: Any) -> None:
    if LOADERS[name][1] == "load_data_to_database":
        benchmark.load_data_to_database(connection)
    else:
        benchmark.setup_database(connection)


def _counts(connection: Any, tables: dict[str, Any]) -> dict[str, int]:
    return {table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in tables}


def _wrapped(native: Any) -> Any:
    return DatabaseConnection(native)


@pytest.mark.parametrize("layout", ["single", "sharded", "gzip", "parquet", "parquet_sharded"])
@pytest.mark.parametrize("name", list(LOADERS))
def test_every_layout_loads_the_same_rows(tmp_path: Path, name: str, layout: str) -> None:
    benchmark = _benchmark(name, tmp_path)
    benchmark.tables = _write_tables(benchmark, name, tmp_path, layout)
    native = duckdb.connect()
    connection = native if LOADERS[name][1] == "load_data_to_database" else _wrapped(native)

    _load(benchmark, name, connection)

    assert _counts(native, benchmark.tables) == dict.fromkeys(benchmark.tables, ROWS)


@pytest.mark.parametrize("layout", ["single", "sharded", "gzip"])
@pytest.mark.parametrize("name", ["ssb", "read_primitives_load", "tsbs_devops"])
def test_delimited_layouts_load_without_duckdb(tmp_path: Path, name: str, layout: str) -> None:
    benchmark = _benchmark(name, tmp_path)
    benchmark.tables = _write_tables(benchmark, name, tmp_path, layout)
    native = sqlite3.connect(":memory:")
    connection = native if LOADERS[name][1] == "load_data_to_database" else _wrapped(native)

    _load(benchmark, name, connection)

    assert _counts(native, benchmark.tables) == dict.fromkeys(benchmark.tables, ROWS)


@pytest.mark.parametrize("name", [name for name in LOADERS if name != "read_primitives_setup"])
def test_unloadable_format_is_refused_before_anything_loads(tmp_path: Path, name: str) -> None:
    benchmark = _benchmark(name, tmp_path)
    benchmark.tables = _write_tables(benchmark, name, tmp_path, "parquet")
    connection = MagicMock()

    with pytest.raises(ValueError, match=r"Cannot load table '\w+' from parquet data"):
        _load(benchmark, name, connection)

    connection.execute.assert_not_called()
    connection.executescript.assert_not_called()


@pytest.mark.parametrize("name", list(LOADERS))
def test_unknown_format_is_refused_by_table_and_format(tmp_path: Path, name: str) -> None:
    benchmark = _benchmark(name, tmp_path)
    benchmark.tables = _write_tables(benchmark, name, tmp_path, "single")
    for table in benchmark.tables:
        path = tmp_path / f"{table}.vortex"
        path.write_bytes(b"VTXF")
        benchmark.tables[table] = path
    native = duckdb.connect()

    with pytest.raises(ValueError, match=r"Cannot load table '\w+' from vortex data"):
        _load(benchmark, name, native)

    assert native.execute("SHOW TABLES").fetchall() == []


@pytest.mark.parametrize("connect", [duckdb.connect, lambda: sqlite3.connect(":memory:")], ids=["duckdb", "sqlite"])
@pytest.mark.parametrize("name", ["ssb", "nyctaxi", "tsbs_devops", "read_primitives_setup"])
def test_non_empty_file_never_loads_zero_rows_silently(tmp_path: Path, name: str, connect: Any) -> None:
    benchmark = _benchmark(name, tmp_path)
    benchmark.tables = _write_tables(benchmark, name, tmp_path, "single")
    for path in benchmark.tables.values():
        path.write_text("header\nnot,enough|columns\n")

    with pytest.raises(Exception, match="Loaded 0 rows|columns|bindings"):
        _load(benchmark, name, _wrapped(connect()))


def test_partly_missing_shards_are_refused(tmp_path: Path) -> None:
    benchmark = _benchmark("ssb", tmp_path)
    benchmark.tables = _write_tables(benchmark, "ssb", tmp_path, "sharded")
    benchmark.tables["part"][1].unlink()

    with pytest.raises(FileNotFoundError, match="Table 'part'"):
        benchmark.setup_database(_wrapped(duckdb.connect()))


@pytest.mark.parametrize("name", list(LOADERS))
def test_a_repeated_file_is_refused_before_anything_loads(tmp_path: Path, name: str) -> None:
    benchmark = _benchmark(name, tmp_path)
    benchmark.tables = _write_tables(benchmark, name, tmp_path, "sharded")
    table = next(iter(benchmark.tables))
    benchmark.tables[table].append(benchmark.tables[table][0])
    native = duckdb.connect()
    connection = native if LOADERS[name][1] == "load_data_to_database" else _wrapped(native)

    with pytest.raises(ValueError, match=rf"'{table}'.*{benchmark.tables[table][0].name}.*more than once"):
        _load(benchmark, name, connection)

    assert native.execute("SHOW TABLES").fetchall() == []


def test_header_only_file_loads_an_empty_table(tmp_path: Path) -> None:
    benchmark = _benchmark("tsbs_devops", tmp_path)
    benchmark.tables = _write_tables(benchmark, "tsbs_devops", tmp_path, "gzip")
    with gzip.open(benchmark.tables["net"], "rt") as handle:
        header = handle.readline()
    with gzip.open(benchmark.tables["net"], "wt") as handle:
        handle.write(header)
    native = duckdb.connect()

    benchmark.setup_database(_wrapped(native))

    assert _counts(native, {"net": None}) == {"net": 0}
