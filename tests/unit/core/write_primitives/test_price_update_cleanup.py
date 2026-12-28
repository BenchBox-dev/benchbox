from __future__ import annotations

import pytest

from benchbox.core.write_primitives.benchmark import WritePrimitivesBenchmark
from benchbox.platforms.clickhouse.client import ClickHouseLocalClient

duckdb = pytest.importorskip("duckdb")
pytest.importorskip("chdb")

pytestmark = [pytest.mark.unit, pytest.mark.medium]

OPERATIONS = ("update_computed_column", "update_conditional_multi_column")
TABLES = ("region", "nation", "customer", "supplier", "part", "partsupp", "orders", "lineitem")
ROWS = "SELECT o_orderkey, o_totalprice, o_orderpriority FROM {} ORDER BY o_orderkey"


@pytest.fixture(scope="module")
def source(tmp_path_factory):
    directory = tmp_path_factory.mktemp("tpch")
    connection = duckdb.connect()
    connection.execute("INSTALL tpch; LOAD tpch; CALL dbgen(sf=0.01)")
    for table in TABLES:
        connection.execute(f"COPY {table} TO '{directory / (table + '.parquet')}' (FORMAT PARQUET)")
    return directory


class _LightweightUpdateClient(ClickHouseLocalClient):
    def prepare_write(self, query):
        self.execute(
            "ALTER TABLE update_ops_orders MODIFY SETTING enable_block_number_column = 1, enable_block_offset_column = 1"
        )


def _duckdb(source, _client):
    connection = duckdb.connect()
    for table in TABLES:
        connection.execute(f"CREATE TABLE {table} AS SELECT * FROM '{source / (table + '.parquet')}'")
    return connection


def _clickhouse(source, client):
    for (table,) in client.execute("SHOW TABLES").fetchall():
        client.execute(f"DROP TABLE {table} SYNC")
    for table in TABLES:
        client.execute(
            f"CREATE TABLE {table} ENGINE = MergeTree ORDER BY tuple() "
            f"AS SELECT * FROM file('{source / (table + '.parquet')}', Parquet)"
        )
    return client


def _rows(connection, table):
    return [tuple(row) for row in connection.execute(ROWS.format(table)).fetchall()]


ENGINES = {"duckdb": _duckdb, "clickhouse": _clickhouse}


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    local = _LightweightUpdateClient(str(tmp_path_factory.mktemp("chdb")))
    yield local
    local.close()


@pytest.mark.parametrize("operation_id", OPERATIONS)
@pytest.mark.parametrize("engine", ENGINES)
def test_price_update_cleanup_restores_the_staging_rows_on_every_run(source, client, tmp_path, engine, operation_id):
    connection = ENGINES[engine](source, client)
    benchmark = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)
    original = _rows(connection, "orders")

    for _ in range(2):
        result = benchmark.execute_operation(operation_id, connection, platform_key=engine)

        assert (result.success, result.validation_passed, result.cleanup_success) == (True, True, True), result.error
        assert _rows(connection, "update_ops_orders") == original


@pytest.mark.parametrize("engine", ENGINES)
def test_computed_price_cleanup_inverts_the_update_for_every_order(source, client, tmp_path, engine):
    connection = ENGINES[engine](source, client)
    operation = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path).get_operation("update_computed_column")
    write = operation.platform_overrides.get(engine, operation.write_sql)
    cleanup = operation.cleanup_platform_overrides.get(engine, operation.cleanup_sql)
    WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path).setup(connection, dialect=engine)
    original = _rows(connection, "orders")
    if engine == "clickhouse":
        connection.prepare_write(write)

    connection.execute(write.split("\nWHERE ")[0] + "\nWHERE 1 = 1")
    assert _rows(connection, "update_ops_orders") != original
    connection.execute(cleanup)

    assert _rows(connection, "update_ops_orders") == original


def test_staging_prices_left_by_the_earlier_catalog_are_rebuilt_by_the_next_setup(source, tmp_path):
    connection = _duckdb(source, None)
    earlier = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path)
    earlier._version = "2.0"
    earlier.setup(connection, dialect="duckdb")
    original = _rows(connection, "orders")
    connection.execute("UPDATE update_ops_orders SET o_totalprice = o_totalprice + 1")

    WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path).setup(connection, force=False, dialect="duckdb")

    assert _rows(connection, "update_ops_orders") == original
