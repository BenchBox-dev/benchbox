from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from benchbox import TPCH
from benchbox.core.runner.conversion import FormatConversionOrchestrator
from benchbox.core.runner.runner import get_table_schemas_from_benchmark
from benchbox.utils.format_converters.base import ConversionOptions

_NUMERIC_TYPES = ("bigint", "integer", "decimal", "double")


def _rows(connection: Any, sql: str) -> list[Any]:
    cursor = connection.cursor()
    try:
        cursor.execute(sql)
        return cursor.fetchall()
    finally:
        cursor.close()


def _totals(connection: Any, table: str) -> tuple[Any, ...]:
    expressions = ["count(*)"]
    for name, kind, *_ in _rows(connection, f"DESCRIBE {table}"):
        if kind.startswith(_NUMERIC_TYPES):
            expressions.append(f"sum({name})")
        else:
            value = f"rtrim({name})" if kind.startswith(("char", "varchar")) else name
            expressions.extend([f"count({name})", f"min({value})", f"max({value})"])
    return tuple(_rows(connection, f"SELECT {', '.join(expressions)} FROM {table}")[0])


def _load(adapter: Any, connection: Any, benchmark: Any, data_dir: Path, tables: list[str]) -> dict[str, Any]:
    for table in tables:
        _rows(connection, f"DROP TABLE IF EXISTS {table}")
    adapter.create_schema(benchmark, connection)
    stats, _, _ = adapter.load_data(benchmark, connection, data_dir)
    totals = {table: _totals(connection, table) for table in tables}
    assert stats == {table: values[0] for table, values in totals.items()}
    return totals


def assert_open_tables_match_delimited(adapter: Any, tmp_path: Path) -> None:
    benchmark = TPCH(scale_factor=0.01, output_dir=tmp_path / "delimited", verbose=False)
    benchmark.generate_data()
    tables = sorted(name.lower() for name in benchmark.tables)
    connection = adapter.create_connection()
    try:
        delimited = _load(adapter, connection, benchmark, tmp_path / "delimited", tables)
        assert delimited["lineitem"][0] > 50_000
        for table_format in ("delta", "iceberg"):
            output_dir = tmp_path / table_format
            shutil.copytree(tmp_path / "delimited", output_dir)
            results = FormatConversionOrchestrator().convert_benchmark_tables(
                manifest_path=output_dir / "_datagen_manifest.json",
                output_dir=output_dir,
                target_format=table_format,
                schemas=get_table_schemas_from_benchmark(benchmark),
                options=ConversionOptions(compression="snappy", merge_shards=True, validate_row_count=True),
            )
            benchmark._impl.tables = {name.lower(): list(result.output_files) for name, result in results.items()}
            assert all(path.is_dir() for paths in benchmark._impl.tables.values() for path in paths)
            adapter.requested_table_format = table_format
            loaded = _load(adapter, connection, benchmark, output_dir, tables)
            differing = {name: (delimited[name], loaded[name]) for name in tables if loaded[name] != delimited[name]}
            assert not differing, f"{table_format}: {differing}"
    finally:
        for table in tables:
            _rows(connection, f"DROP TABLE IF EXISTS {table}")
        adapter.close_connection(connection)
