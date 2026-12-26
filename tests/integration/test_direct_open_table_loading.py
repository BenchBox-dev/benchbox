from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from benchbox.core.benchmark_loader import get_benchmark_instance, get_core_benchmark_class
from benchbox.core.runner.runner import _ensure_data_generated
from benchbox.core.schemas import BenchmarkConfig
from benchbox.platforms.duckdb import DuckDBAdapter
from tests.integration.platforms.test_hardcharger_live import skip_when_server_lacks_extension
from tests.integration.test_ducklake_integration import _skip_unless_extensions

wheel = pytest.importorskip("benchbox_datagen")

pytestmark = [pytest.mark.integration, pytest.mark.slow]


@pytest.fixture(params=["duckdb", "hardcharger"])
def new_adapter(request: pytest.FixtureRequest) -> Iterator[Callable[[str], Any]]:
    if request.param == "duckdb":
        _skip_unless_extensions(request.getfixturevalue("table_format"))
        yield lambda schema: DuckDBAdapter(database_path=":memory:")
        return
    hardcharger = pytest.importorskip("hardcharger", minversion="2.15.0")
    pytest.importorskip("adbc_driver_hardcharger")
    from benchbox.platforms.hardcharger import HardchargerAdapter

    with hardcharger.Server() as server, skip_when_server_lacks_extension():
        yield lambda schema: HardchargerAdapter(
            host=server.host,
            port=server.port,
            username=server.username,
            password=server.password,
            tls=False,
            allow_insecure_connection=True,
            schema=schema,
        )


def _benchmark(directory: Path, table_format: str | None) -> Any:
    config = BenchmarkConfig(
        name="tpch",
        display_name="TPC-H",
        scale_factor=0.01,
        options={
            "datagen_backend": "native",
            "datagen_backend_version": wheel.__version__,
            **({"table_format": table_format} if table_format else {}),
        },
    )
    benchmark = get_benchmark_instance(config, benchmark_class=get_core_benchmark_class("tpch"), output_dir=directory)
    _ensure_data_generated(benchmark, config)
    return benchmark


def _loaded(adapter: Any, benchmark: Any, table_format: str | None) -> dict[str, list[str]]:
    adapter.requested_table_format = table_format
    connection = adapter.create_connection()
    try:
        adapter.create_schema(benchmark, connection)
        counts, *_ = adapter.load_data(benchmark, connection, benchmark.output_dir)
        tables = {}
        for table in counts:
            with closing(connection.cursor()) as cursor:
                cursor.execute(f"SELECT * FROM {table}")
                tables[table] = sorted(map(repr, cursor.fetchall()))
        return tables
    finally:
        adapter.close_connection(connection)


@pytest.fixture(params=["delta", "iceberg"])
def table_format(request: pytest.FixtureRequest) -> str:
    return request.param


def test_directly_written_tables_load_the_same_rows_as_delimited_files(
    new_adapter: Callable[[str], Any], table_format: str, tmp_path: Path
) -> None:
    delimited = _loaded(new_adapter("delimited"), _benchmark(tmp_path / "delimited", None), None)
    direct = _benchmark(tmp_path / table_format, table_format)

    assert not list(Path(direct.output_dir).rglob("*.tbl*"))
    assert len(delimited) == 8
    assert all(delimited.values())
    loaded = _loaded(new_adapter(table_format), direct, table_format)
    assert loaded.keys() == delimited.keys()
    assert [table for table in delimited if loaded[table] != delimited[table]] == []
