from __future__ import annotations

import shutil
import uuid
from collections.abc import Callable
from contextlib import ExitStack
from decimal import Decimal
from pathlib import Path
from typing import Any

from benchbox import TPCH
from benchbox.core.benchmark_loader import get_benchmark_instance, get_core_benchmark_class
from benchbox.core.runner.conversion import FormatConversionOrchestrator
from benchbox.core.runner.runner import _ensure_data_generated, get_table_schemas_from_benchmark
from benchbox.core.schemas import BenchmarkConfig
from benchbox.core.validation.expected_tables import expected_table_names
from benchbox.platforms.base.data_loading import normalize_table_paths
from benchbox.platforms.presto_trino_utils import load_file_batches
from benchbox.utils.format_converters.base import ConversionOptions

_NUMERIC_TYPES = ("bigint", "integer", "decimal", "double")


def _rows(connection: Any, sql: str) -> list[Any]:
    cursor = connection.cursor()
    try:
        cursor.execute(sql)
        return cursor.fetchall() if cursor.description else []
    finally:
        cursor.close()


def _totals(connection: Any, table: str) -> tuple[Any, ...]:
    expressions = ["count(*)"]
    for name, kind, *_ in _rows(connection, f"DESCRIBE {table}"):
        expressions.append(f"count({name})")
        if kind.startswith(_NUMERIC_TYPES):
            expressions.append(f"sum({name})")
        else:
            expressions.extend([f"min({name})", f"max({name})"])
    return tuple(_rows(connection, f"SELECT {', '.join(expressions)} FROM {table}")[0])


def _load(adapter: Any, connection: Any, benchmark: Any, data_dir: Path, tables: list[str]) -> dict[str, Any]:
    for table in tables:
        _rows(connection, f"DROP TABLE IF EXISTS {table}")
    adapter.create_schema(benchmark, connection)
    stats, _, _ = adapter.load_data(benchmark, connection, data_dir)
    totals = {table: _totals(connection, table) for table in tables}
    assert stats == {table: values[0] for table, values in totals.items()}
    return totals


def assert_insert_values(adapter: Any, tmp_path: Path) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    table = f"insert_values_{uuid.uuid4().hex}"
    text = tmp_path / "orders.tbl"
    text.write_text("1|  X|5.20|0.03|\n2| |6.70|0.04|\n")
    parquet = tmp_path / "orders.parquet"
    pq.write_table(
        pa.table({"tax": [Decimal("0.02")], "id": [3], "price": [Decimal("1234567890123.45")], "flag": ["  Y"]}),
        parquet,
    )
    connection = adapter.create_connection()
    try:
        _rows(connection, f"CREATE TABLE {table} (id BIGINT, flag CHAR(4), price DECIMAL(15,2), tax DECIMAL(15,2))")
        cursor = connection.cursor()
        try:
            load_file_batches(cursor, text, table)
            load_file_batches(cursor, parquet, table)
        finally:
            cursor.close()
        rows = _rows(
            connection,
            f"SELECT id, rtrim(CAST(flag AS VARCHAR)), CAST(price AS VARCHAR), CAST(tax AS VARCHAR) FROM {table} ORDER BY id",
        )
        assert [tuple(row) for row in rows] == [
            (1, "  X", "5.20", "0.03"),
            (2, "", "6.70", "0.04"),
            (3, "  Y", "1234567890123.45", "0.02"),
        ]
    finally:
        _rows(connection, f"DROP TABLE IF EXISTS {table}")
        adapter.close_connection(connection)


def _required_tables(benchmark: Any) -> list[str]:
    required = expected_table_names(benchmark)
    assert required
    assert set(required) == {name.lower() for name in benchmark.tables}
    return sorted(required)


def assert_parquet_matches_delimited(
    adapter: Any,
    connection: Any,
    benchmark: Any,
    tmp_path: Path,
    *,
    wait_for_rows: Callable[[str, int], None] | None = None,
) -> None:
    import pyarrow.parquet as pq

    schemas = get_table_schemas_from_benchmark(benchmark)
    tables = _required_tables(benchmark)
    name = type(benchmark).__name__.lower()
    config = BenchmarkConfig(
        name=name,
        display_name=name.upper(),
        scale_factor=benchmark.scale_factor,
        options={"datagen_backend": "native", "table_format": "parquet"},
    )
    parquet = get_benchmark_instance(
        config, benchmark_class=get_core_benchmark_class(name), output_dir=tmp_path / "parquet"
    )
    _ensure_data_generated(parquet, config)
    assert set(parquet.tables) == set(tables)
    expected = {}
    for table in tables:
        paths = normalize_table_paths(parquet.tables[table])
        assert paths and all(path.suffix == ".parquet" for path in paths)
        expected[table] = sum(pq.read_metadata(path).num_rows for path in paths)
    decimal_columns = {
        table: [column["name"] for column in schemas[table]["columns"] if column["type"].lower().startswith("decimal")]
        for table in tables
    }

    def load(dataset: Any) -> dict[str, tuple[Any, ...]]:
        adapter.create_schema(dataset, connection)
        stats, _, _ = adapter.load_data(dataset, connection, Path(dataset.output_dir))
        assert stats == expected, (stats, expected)
        totals = {}
        for table in tables:
            if wait_for_rows is not None:
                wait_for_rows(table, stats[table])
            columns = decimal_columns[table]
            expressions = ", ".join(["count(*)", *(f"count({column}), sum({column})" for column in columns)])
            (row,) = _rows(connection, f"SELECT {expressions} FROM {table}")
            assert all(value is None or isinstance(value, Decimal) for value in row[2::2]), (table, row)
            totals[table] = tuple(row)
        observed = {table: row[0] for table, row in totals.items()}
        assert observed == expected, (observed, expected)
        assert any(value is not None for row in totals.values() for value in row[2::2])
        return totals

    def clear_schema() -> None:
        for table in reversed(schemas):
            _rows(connection, f"DROP TABLE IF EXISTS {table}")

    try:
        text = load(benchmark)
        clear_schema()
        adapter.requested_table_format = "parquet"
        assert load(parquet) == text
    finally:
        clear_schema()


def assert_open_tables_match_delimited(adapter: Any, tmp_path: Path) -> None:
    benchmark = TPCH(scale_factor=0.01, output_dir=tmp_path / "delimited", verbose=False)
    benchmark.generate_data()
    tables = _required_tables(benchmark)
    schema = f"parity_{uuid.uuid4().hex}"
    with ExitStack() as stack:
        admin = adapter.create_connection()
        stack.callback(adapter.close_connection, admin)
        _rows(admin, f"CREATE SCHEMA memory.{schema}")
        stack.callback(_rows, admin, f"DROP SCHEMA memory.{schema}")
        for table in tables:
            stack.callback(_rows, admin, f"DROP TABLE IF EXISTS memory.{schema}.{table}")
        stack.callback(setattr, adapter, "schema", adapter.schema)
        adapter.schema = schema
        connection = adapter.create_connection()
        stack.callback(adapter.close_connection, connection)
        probe = f"probe_{uuid.uuid4().hex}"
        _rows(admin, f"CREATE TABLE memory.{schema}.{probe} AS SELECT 1 AS id")
        stack.callback(_rows, admin, f"DROP TABLE IF EXISTS memory.{schema}.{probe}")
        assert _rows(connection, f"SELECT id FROM {probe}")[0][0] == 1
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
            assert set(benchmark._impl.tables) == set(tables)
            assert all(path.is_dir() for paths in benchmark._impl.tables.values() for path in paths)
            adapter.requested_table_format = table_format
            loaded = _load(adapter, connection, benchmark, output_dir, tables)
            differing = {name: (delimited[name], loaded[name]) for name in tables if loaded[name] != delimited[name]}
            assert not differing, f"{table_format}: {differing}"

            direct_dir = tmp_path / f"direct-{table_format}"
            config = BenchmarkConfig(
                name="tpch",
                display_name="TPC-H",
                scale_factor=0.01,
                options={"datagen_backend": "native", "table_format": table_format},
            )
            direct = get_benchmark_instance(
                config, benchmark_class=get_core_benchmark_class("tpch"), output_dir=direct_dir
            )
            _ensure_data_generated(direct, config)
            assert set(direct.tables) == set(tables)
            assert all(path.is_dir() for paths in direct.tables.values() for path in normalize_table_paths(paths))
            assert _load(adapter, connection, direct, direct_dir, tables) == delimited
