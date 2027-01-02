from __future__ import annotations

import gzip
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest

import benchbox.platforms.postgresql as postgresql_module
from benchbox.core.schema_primitives import order_tables_by_schema_references
from benchbox.platforms.base.data_loading import DataLoadingError, foreign_key_load_order
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.platforms.postgresql import PostgreSQLAdapter
from benchbox.tpcds_obt import TPCDSOBT

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]

_SCHEMA = """
CREATE TABLE region (id INTEGER PRIMARY KEY);
CREATE TABLE nation (id INTEGER PRIMARY KEY, region_id INTEGER, FOREIGN KEY (region_id) REFERENCES region(id));
"""


class _Benchmark:
    def __init__(self, data_dir: Path) -> None:
        self.tables = {}
        for name, row in (("nation", "1,1\n"), ("region", "1\n")):
            self.tables[name] = data_dir / f"{name}.csv"
            self.tables[name].write_text(row)

    def get_create_tables_sql(self, dialect: str = "standard", tuning_config=None) -> str:
        return _SCHEMA


def test_postgresql_copies_referenced_tables_first(monkeypatch, tmp_path):
    monkeypatch.setattr(postgresql_module, "psycopg", Mock(__version__="3.1.0"))
    cursor = MagicMock()
    cursor.fetchone.return_value = (1,)
    connection = Mock()
    connection.cursor.return_value = cursor

    PostgreSQLAdapter(schema="public").load_data(_Benchmark(tmp_path), connection, tmp_path)

    copied = [call.args[0].split('"')[3] for call in cursor.copy.call_args_list]
    assert copied == ["region", "nation"]


def test_duckdb_loads_referenced_tables_first_without_a_benchmark_order(tmp_path):
    adapter = DuckDBAdapter(database_path=":memory:")
    benchmark = _Benchmark(tmp_path)
    connection = adapter.create_connection()
    try:
        adapter.create_schema(benchmark, connection)
        table_stats, _, _ = adapter.load_data(benchmark, connection, tmp_path)
    finally:
        connection.close()

    assert table_stats == {"region": 1, "nation": 1}


def test_public_tpcds_obt_benchmark_has_a_load_order(tmp_path):
    adapter = DuckDBAdapter(database_path=":memory:")

    order = foreign_key_load_order(adapter, TPCDSOBT(output_dir=tmp_path), ["store_sales", "date_dim"])

    assert sorted(order) == ["date_dim", "store_sales"]


def test_cycles_and_self_references_do_not_disturb_the_rest_of_the_order():
    schema = """
    CREATE TABLE leaf (a INTEGER REFERENCES first(id));
    CREATE TABLE first (id INTEGER, other INTEGER REFERENCES public."second"(id));
    CREATE TABLE second (id INTEGER, other INTEGER REFERENCES first(id));
    CREATE TABLE tree (id INTEGER, parent INTEGER REFERENCES tree(id), top INTEGER REFERENCES root(id));
    CREATE TABLE root (id INTEGER);
    """

    order = order_tables_by_schema_references(["leaf", "tree", "first", "second", "root"], schema)

    assert sorted(order) == ["first", "leaf", "root", "second", "tree"]
    assert order.index("root") < order.index("tree")
    assert order.index("first") < order.index("leaf")


def test_a_table_left_empty_despite_source_rows_is_an_error(tmp_path):
    adapter = DuckDBAdapter(database_path=":memory:")

    with pytest.raises(DataLoadingError, match="nation"):
        adapter.require_source_rows_loaded(_Benchmark(tmp_path), tmp_path, {"region": 1, "nation": 0})


def test_a_table_left_empty_despite_compressed_source_rows_is_an_error(tmp_path):
    adapter = DuckDBAdapter(database_path=":memory:")
    benchmark = _Benchmark(tmp_path)
    benchmark.tables["nation"] = tmp_path / "nation.tbl.1.gz"
    benchmark.tables["nation"].write_bytes(gzip.compress(b"1|1|\n"))
    benchmark.tables["region"] = tmp_path / "region.tbl.gz"
    benchmark.tables["region"].write_bytes(gzip.compress(b""))

    adapter.require_source_rows_loaded(benchmark, tmp_path, {"region": 0, "nation": 1})
    with pytest.raises(DataLoadingError, match="nation"):
        adapter.require_source_rows_loaded(benchmark, tmp_path, {"region": 1, "nation": 0})


def test_a_table_the_benchmark_never_generated_may_stay_empty(tmp_path):
    adapter = DuckDBAdapter(database_path=":memory:")

    adapter.require_source_rows_loaded(_Benchmark(tmp_path), tmp_path, {"region": 1, "nation": 1, "staging": 0})
