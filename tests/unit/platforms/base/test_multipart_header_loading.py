from __future__ import annotations

import json
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import duckdb
import pyarrow.parquet as pq
import pytest

from benchbox.core.manifest_utils import write_delimited_manifest
from benchbox.platforms.base.data_loading import DataSourceResolver, resolve_csv_dialect
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.platforms.sqlite import SQLiteAdapter
from benchbox.utils.table_inventory import ManifestPaths, table_inventory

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


@pytest.mark.parametrize(
    "reader", ["duckdb_native", "duckdb_external", "motherduck", "pandas_direct", "polars_prepared"]
)
def test_readers_keep_paths_and_dialect_when_manifest_advances(tmp_path: Path, reader: str) -> None:
    from benchbox.core.dataframe.data_loader import DataFrameDataLoader
    from benchbox.core.schemas import BenchmarkConfig
    from benchbox.platforms.dataframe.benchmark_mixin import DataFrameRunOptions

    if reader.startswith("pandas"):
        pytest.importorskip("pandas")
        from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter

    def payload(generation: str, delimiter: str, header: bool, ids: tuple[int, int]) -> dict:
        directory = tmp_path / generation
        directory.mkdir()
        tables = {}
        for name, row_id in zip(("items", "labels"), ids, strict=True):
            path = directory / f"{name}.csv"
            prefix = f"id{delimiter}name\n" if header else ""
            path.write_text(f"{prefix}{row_id}{delimiter}{name}\n", encoding="utf-8")
            entry = {
                "path": path.relative_to(tmp_path).as_posix(),
                "size_bytes": path.stat().st_size,
                "row_count": 1,
                "metadata": {"csv_delimiter": delimiter, "csv_has_header": header},
            }
            tables[name] = {"formats": {"csv": [entry]}}
        return {
            "version": 2,
            "benchmark": "synthetic",
            "scale_factor": 1.0,
            "format_preference": ["csv"],
            "tables": tables,
        }

    root_manifest = tmp_path / "_datagen_manifest.json"
    root_manifest.write_text(json.dumps(payload("old", "^", True, (11, 12))), encoding="utf-8")
    staged_manifest = tmp_path / "_staged.json"
    staged_manifest.write_text(json.dumps(payload("new", ",", False, (21, 22))), encoding="utf-8")
    bound, published = Event(), Event()

    def bind() -> ManifestPaths:
        snapshot = json.loads(root_manifest.read_text(encoding="utf-8"))
        return ManifestPaths(
            {table: table_inventory(tmp_path, snapshot, table) for table in snapshot["tables"]},
            manifest=snapshot,
        )

    def read() -> dict[str, list[tuple]]:
        tables = bind()
        schema = {"items": _SCHEMA["items"], "labels": _SCHEMA["items"]}
        benchmark = types.SimpleNamespace(
            name="synthetic", get_schema=lambda: schema, tables=tables, output_dir=tmp_path
        )
        bound.set()
        assert published.wait(5)
        if reader.startswith("duckdb") or reader == "motherduck":
            from benchbox.platforms.motherduck import MotherDuckAdapter

            adapter = MotherDuckAdapter(token="unused") if reader == "motherduck" else DuckDBAdapter()
            with duckdb.connect() as conn:
                if reader == "duckdb_external":
                    adapter.table_mode = "external"
                    stats, _, _ = adapter.create_external_tables(benchmark, conn, tmp_path)
                else:
                    conn.execute(_DDL)
                    conn.execute(_DDL.replace("items", "labels"))
                    stats, _, _ = adapter.load_data(benchmark, conn, tmp_path)
                assert stats == {"items": 1, "labels": 1}
                return {name: conn.execute(f"SELECT * FROM {name}").fetchall() for name in tables}

        if reader == "polars_prepared":
            loader = DataFrameDataLoader(platform="polars", cache_dir=tmp_path / "cache")
            paths = loader.prepare_benchmark_data(benchmark, 1.0, tmp_path)
            benchmark.tables = bind()
            latest_paths = loader.prepare_benchmark_data(benchmark, 1.0, tmp_path)

            def load_rows(files):
                return {
                    name: [(row["id"], row["name"]) for row in pq.read_table(path).to_pylist()]
                    for name, path in files.items()
                }

            assert load_rows(latest_paths) == {"items": [(21, "items")], "labels": [(22, "labels")]}
            return load_rows(paths)

        adapter = PandasDataFrameAdapter()
        context = adapter.create_context()
        stats, _ = adapter._load_data_phase(
            context,
            BenchmarkConfig(name="synthetic", display_name="synthetic", scale_factor=1.0, queries=[]),
            benchmark,
            tmp_path,
            DataFrameRunOptions(prefer_parquet=False),
        )
        assert stats == {"items": 1, "labels": 1}
        return {name: list(context.get_table(name).native.itertuples(index=False, name=None)) for name in tables}

    with ThreadPoolExecutor(max_workers=1) as executor:
        read_future = executor.submit(read)
        assert bound.wait(5)
        staged_manifest.replace(root_manifest)
        published.set()
        assert read_future.result(timeout=5) == {"items": [(11, "items")], "labels": [(12, "labels")]}


def test_explicit_sql_shards_keep_distinct_delimiters(tmp_path: Path) -> None:
    paths = []
    entries = []
    for name, delimiter, row in (("a", ",", "1,a\n"), ("b", ";", "2;d,e\n")):
        path = tmp_path / f"{name}.csv"
        path.write_bytes(row.encode())
        paths.append(path)
        entries.append(
            {
                "path": path.name,
                "size_bytes": path.stat().st_size,
                "row_count": 1,
                "metadata": {"csv_delimiter": delimiter, "csv_has_header": False},
            }
        )
    manifest = {
        "version": 2,
        "benchmark": "synthetic",
        "scale_factor": 1,
        "tables": {"items": {"formats": {"csv": entries}}},
    }
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    benchmark = _benchmark(tmp_path)
    benchmark.tables = {"items": paths}
    adapter = DuckDBAdapter(database_path=":memory:")
    with adapter.create_connection() as connection:
        connection.execute(_DDL)
        adapter.load_data(benchmark, connection, tmp_path)
        assert connection.execute("SELECT * FROM items ORDER BY id").fetchall() == [(1, "a"), (2, "d,e")]


@pytest.mark.parametrize("explicit", [False, True])
def test_sql_source_rejects_same_size_parquet_substitution(tmp_path: Path, explicit: bool, monkeypatch) -> None:
    from hashlib import sha256

    path = tmp_path / "items.parquet"
    path.write_bytes(b"other")
    entry = {"path": path.name, "row_count": 1, "size_bytes": 5, "checksum": sha256(b"first").hexdigest()}
    manifest = {
        "version": 2,
        "benchmark": "synthetic",
        "scale_factor": 1.0,
        "tables": {"items": {"formats": {"parquet": [entry]}}},
    }
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    benchmark = types.SimpleNamespace(tables={"items": path} if explicit else {})
    monkeypatch.chdir(tmp_path.parent)
    with pytest.raises(ValueError, match="content differs"):
        DataSourceResolver().resolve(benchmark, Path(tmp_path.name))


def test_pandas_loads_partition_columns_from_pinned_parquet_dataset(tmp_path: Path) -> None:
    pytest.importorskip("pandas")
    import pyarrow as pa

    from benchbox.core.schemas import BenchmarkConfig
    from benchbox.platforms.dataframe.benchmark_mixin import DataFrameRunOptions
    from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter

    dataset = tmp_path / "generation" / "items"
    pq.write_to_dataset(pa.table({"name": ["one", "two"], "id": [1, 2]}), dataset, partition_cols=["id"])
    pq.write_table(pa.table({"id": [3], "name": ["flat"]}), tmp_path / "items.parquet")
    manifest = {
        "format_preference": ["parquet"],
        "tables": {
            "items": {
                "formats": {
                    "parquet": [{"path": "generation/items", "is_directory": True}],
                }
            }
        },
    }
    benchmark = _benchmark(tmp_path)
    benchmark.tables = ManifestPaths(
        {"items": table_inventory(tmp_path, manifest, "items", allow_directories=True, require_sizes=False)},
        manifest=manifest,
    )
    adapter = PandasDataFrameAdapter()
    context = adapter.create_context()
    stats, _ = adapter._load_data_phase(
        context,
        BenchmarkConfig(name="synthetic", display_name="synthetic", scale_factor=1.0, queries=[]),
        benchmark,
        tmp_path,
        DataFrameRunOptions(prefer_parquet=False),
    )

    assert stats == {"items": 2}
    assert sorted(context.get_table("items").native[["id", "name"]].itertuples(index=False, name=None)) == [
        (1, "one"),
        (2, "two"),
    ]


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
    write_native_parts(tmp_path, parts)
    adapter = SQLiteAdapter(database_path=":memory:")
    connection = adapter.create_connection()
    connection.execute(_DDL)

    stats, _, _ = adapter.load_data(_benchmark(tmp_path), connection, tmp_path)

    assert stats == {"items": TOTAL_ROWS}
    ids = sorted(int(row[0]) for row in connection.execute("SELECT id FROM items").fetchall())
    assert ids == list(range(1, TOTAL_ROWS + 1))
    assert connection.execute("SELECT COUNT(*) FROM items WHERE name = 'name'").fetchone() == (0,)


@pytest.mark.parametrize("parts", [1, 2, 4])
def test_duckdb_loads_exact_rows_without_header_as_data(tmp_path: Path, parts: int) -> None:
    write_native_parts(tmp_path, parts)
    adapter = DuckDBAdapter(database_path=":memory:")
    connection = adapter.create_connection()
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
    from benchbox.platforms.duckdb import _build_csv_scan_expression

    paths = write_native_parts(tmp_path, parts)
    source = DataSourceResolver().resolve(_benchmark(tmp_path), tmp_path)

    expression = _build_csv_scan_expression(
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

    write_native_parts(tmp_path, parts)
    loader = DataFrameDataLoader(platform="polars", cache_dir=tmp_path / "cache")
    result = loader.prepare_benchmark_data(_benchmark(tmp_path), 1.0, tmp_path)["items"]
    converted = result if isinstance(result, list) else [result]
    assert sum(pq.read_metadata(path).num_rows for path in converted) == TOTAL_ROWS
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
    connection.execute(_DDL)
    stats, _, _ = adapter.load_data(_benchmark(tmp_path), connection, tmp_path)
    assert stats == {"items": TOTAL_ROWS}
