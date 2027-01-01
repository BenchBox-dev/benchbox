from __future__ import annotations

import types
from pathlib import Path

import duckdb
import pyarrow.parquet as pq
import pytest

from benchbox.core.manifest_utils import write_delimited_manifest
from benchbox.platforms.base.data_loading import DataSourceResolver, resolve_csv_dialect
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.platforms.sqlite import SQLiteAdapter

pytestmark = [pytest.mark.unit, pytest.mark.fast]

TOTAL_ROWS = 10
HEADER = "id|name"
_SCHEMA = {
    "items": {
        "columns": [
            {"name": "id", "type": "INTEGER", "nullable": False, "primary_key": True},
            {"name": "name", "type": "TEXT", "nullable": True},
        ]
    }
}
_DDL = "CREATE TABLE items (id INTEGER NOT NULL, name TEXT)"


def write_native_parts(data_dir: Path, parts: int, *, name: str = "items") -> list[Path]:
    rows = [f"{index}|name{index}" for index in range(1, TOTAL_ROWS + 1)]
    chunks = [rows[start:end] for start, end in _split(len(rows), parts)]
    paths: list[Path] = []
    for index, chunk in enumerate(chunks):
        path = data_dir / (f"{name}.csv" if parts == 1 else f"{name}.csv.{index + 1}")
        lines = ([HEADER] if index == 0 else []) + chunk
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        paths.append(path)
    generator = types.SimpleNamespace(output_dir=data_dir, scale_factor=1.0, compression_type="none")
    write_delimited_manifest(
        generator,
        "synthetic",
        {name: paths},
        {name: [len(chunk) for chunk in chunks]},
        delimiter="|",
        has_header=True,
        header_on_first_part_only=True,
    )
    return paths


def _split(total: int, parts: int) -> list[tuple[int, int]]:
    base, extra = divmod(total, parts)
    bounds = []
    start = 0
    for index in range(parts):
        end = start + base + (1 if index < extra else 0)
        bounds.append((start, end))
        start = end
    return bounds


def _benchmark(data_dir: Path) -> types.SimpleNamespace:
    return types.SimpleNamespace(get_schema=lambda: _SCHEMA, tables={})


@pytest.mark.parametrize("parts", [1, 2, 4])
def test_resolver_records_header_only_on_part_one(tmp_path: Path, parts: int) -> None:
    paths = write_native_parts(tmp_path, parts)
    source = DataSourceResolver().resolve(_benchmark(tmp_path), tmp_path)
    benchmark = _benchmark(tmp_path)

    flags = [resolve_csv_dialect(source, "items", path, benchmark).has_header for path in source.tables["items"]]

    assert [Path(p).name for p in source.tables["items"]] == [p.name for p in paths]
    assert flags == [True] + [False] * (parts - 1)


@pytest.mark.parametrize("parts", [1, 2, 4])
def test_sqlite_loads_exact_rows_without_header_as_data(tmp_path: Path, parts: int) -> None:
    paths = write_native_parts(tmp_path, parts)
    (tmp_path / "unrelated.csv").write_text("unrelated", encoding="utf-8")
    adapter = SQLiteAdapter(database_path=":memory:")
    observed: dict[str, list[Path]] = {}
    adapter._load_input_observer = lambda table, paths: observed.setdefault(table, []).extend(paths)
    connection = adapter.create_connection()
    adapter.write_database_marker(connection)
    connection.execute(_DDL)

    stats, _, _ = adapter.load_data(_benchmark(tmp_path), connection, tmp_path)

    assert stats == {"items": TOTAL_ROWS}
    assert observed == {"items": paths}
    ids = sorted(int(row[0]) for row in connection.execute("SELECT id FROM items").fetchall())
    assert ids == list(range(1, TOTAL_ROWS + 1))
    assert connection.execute("SELECT COUNT(*) FROM items WHERE name = 'name'").fetchone() == (0,)


@pytest.mark.parametrize("parts", [1, 2, 4])
def test_duckdb_loads_exact_rows_without_header_as_data(tmp_path: Path, parts: int) -> None:
    write_native_parts(tmp_path, parts)
    adapter = DuckDBAdapter(database_path=":memory:")
    connection = adapter.create_connection()
    adapter.write_database_marker(connection)
    connection.execute(_DDL)

    stats, _, _ = adapter.load_data(_benchmark(tmp_path), connection, tmp_path)

    assert stats == {"items": TOTAL_ROWS}
    assert connection.execute("SELECT COUNT(*), MIN(id), MAX(id) FROM items").fetchone() == (
        TOTAL_ROWS,
        1,
        TOTAL_ROWS,
    )
    assert connection.execute("SELECT COUNT(*) FROM items WHERE name = 'name'").fetchone() == (0,)


@pytest.mark.parametrize("parts", [1, 2, 4])
def test_duckdb_external_scan_expression_reads_exact_rows(tmp_path: Path, parts: int) -> None:
    from benchbox.platforms.base.external_scan import build_csv_scan_expression

    paths = write_native_parts(tmp_path, parts)
    source = DataSourceResolver().resolve(_benchmark(tmp_path), tmp_path)

    expression = build_csv_scan_expression(
        paths, ["id", "name"], data_source=source, table_name="items", benchmark=_benchmark(tmp_path)
    )

    connection = duckdb.connect()
    rows = connection.execute(f"SELECT * FROM {expression}").fetchall()
    assert len(rows) == TOTAL_ROWS
    assert sorted(int(row[0]) for row in rows) == list(range(1, TOTAL_ROWS + 1))


@pytest.mark.parametrize("parts", [1, 2, 4])
def test_polars_loads_exact_rows_without_header_as_data(tmp_path: Path, parts: int) -> None:
    pytest.importorskip("polars")
    from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

    paths = write_native_parts(tmp_path, parts)
    source = DataSourceResolver().resolve(_benchmark(tmp_path), tmp_path)
    adapter = PolarsDataFrameAdapter()
    ctx = adapter.create_context()

    count = adapter.load_table(
        ctx, "items", paths, ["id", "name"], delimiter="|", format_hint="csv", data_source=source
    )

    assert count == TOTAL_ROWS


@pytest.mark.parametrize("parts", [1, 2, 4])
def test_pandas_loads_exact_rows_without_header_as_data(tmp_path: Path, parts: int) -> None:
    pytest.importorskip("pandas")
    from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter

    paths = write_native_parts(tmp_path, parts)
    source = DataSourceResolver().resolve(_benchmark(tmp_path), tmp_path)
    adapter = PandasDataFrameAdapter()
    ctx = adapter.create_context()

    count = adapter.load_table(
        ctx, "items", paths, ["id", "name"], delimiter="|", format_hint="csv", data_source=source
    )

    assert count == TOTAL_ROWS


@pytest.mark.parametrize("parts", [1, 2, 4])
def test_dataframe_parquet_conversion_reads_exact_rows(tmp_path: Path, parts: int) -> None:
    from benchbox.core.dataframe.data_loader import DataFrameDataLoader

    paths = write_native_parts(tmp_path, parts)
    hints = DataFrameDataLoader._read_manifest_dialect_hints(tmp_path, ["items"])
    from benchbox.core.manifest.file_headers import FILE_HEADERS_KEY
    from benchbox.platforms.base.data_loading import CsvDialect

    loader = DataFrameDataLoader(platform="polars")
    cache = tmp_path / "cache"
    cache.mkdir()
    converted, entries = loader._convert_table_files(
        "items",
        paths,
        ["id", "name"],
        None,
        None,
        CsvDialect(delimiter="|", has_header=True, null_marker="", normalize_booleans=False, quote=None),
        cache,
        file_headers=hints["items"].get(FILE_HEADERS_KEY),
    )

    assert sum(entry["row_count"] for entry in entries) == TOTAL_ROWS
    ids = sorted(value for path in converted for value in pq.read_table(path).column("id").to_pylist())
    assert [int(v) for v in ids] == list(range(1, TOTAL_ROWS + 1))


@pytest.mark.parametrize("parts", [1, 2, 4])
def test_format_conversion_reads_exact_rows(tmp_path: Path, parts: int) -> None:
    from benchbox.core.runner.conversion import FormatConversionOrchestrator

    write_native_parts(tmp_path, parts)
    schema = {"items": {"columns": [{"name": "id", "type": "INTEGER"}, {"name": "name", "type": "VARCHAR(20)"}]}}

    results = FormatConversionOrchestrator().convert_benchmark_tables(
        manifest_path=tmp_path / "_datagen_manifest.json",
        output_dir=tmp_path,
        target_format="parquet",
        schemas=schema,
    )

    assert results["items"].row_count == TOTAL_ROWS
    table = pq.read_table(results["items"].output_files[0])
    assert sorted(table.column("id").to_pylist()) == list(range(1, TOTAL_ROWS + 1))


def test_legacy_shards_each_carrying_a_header_still_skip_every_header(tmp_path: Path) -> None:
    shards = []
    for index, (start, end) in enumerate(_split(TOTAL_ROWS, 2)):
        path = tmp_path / f"items.csv.{index + 1}"
        lines = [HEADER] + [f"{value}|name{value}" for value in range(start + 1, end + 1)]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        shards.append(path)
    generator = types.SimpleNamespace(output_dir=tmp_path, scale_factor=1.0, compression_type="none")
    write_delimited_manifest(
        generator,
        "synthetic",
        {"items": shards},
        {"items": [TOTAL_ROWS // 2, TOTAL_ROWS // 2]},
        delimiter="|",
        has_header=True,
    )
    source = DataSourceResolver().resolve(_benchmark(tmp_path), tmp_path)

    assert "csv_file_headers" not in source.table_metadata["items"]
    flags = [resolve_csv_dialect(source, "items", p, _benchmark(tmp_path)).has_header for p in shards]
    assert flags == [True, True]

    adapter = SQLiteAdapter(database_path=":memory:")
    connection = adapter.create_connection()
    adapter.write_database_marker(connection)
    connection.execute(_DDL)
    stats, _, _ = adapter.load_data(_benchmark(tmp_path), connection, tmp_path)
    assert stats == {"items": TOTAL_ROWS}
