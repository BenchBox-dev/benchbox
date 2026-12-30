from __future__ import annotations

from decimal import Decimal

import pytest

from benchbox.core.write_primitives.benchmark import WritePrimitivesBenchmark

duckdb = pytest.importorskip("duckdb")
chdb_session = pytest.importorskip("chdb.session")

pytestmark = [pytest.mark.unit, pytest.mark.medium]

OPERATIONS = (
    "update_single_row_pk",
    "update_set_multiple_columns",
    "update_computed_column",
    "update_conditional_multi_column",
)
PRICES = ("0.05", "2.30", "10.05", "172799.49", "250000.05", "300000.15")
PRIORITIES = ("1-URGENT", "2-HIGH", "3-MEDIUM")


def _rows(first):
    prices = PRICES[first:] + PRICES[:first]
    cases = [(price, priority) for priority in PRIORITIES for price in prices]
    return ", ".join(
        f"({key}, {price}, '{priority}', '', 0, 'Clerk#000000000')" for key, (price, priority) in enumerate(cases, 1)
    )


@pytest.fixture(scope="module")
def session(tmp_path_factory):
    active = chdb_session.Session(str(tmp_path_factory.mktemp("chdb")))
    yield active
    active.close()


def _clickhouse_prices(session):
    text = str(session.query("SELECT o_totalprice FROM update_ops_orders ORDER BY o_orderkey", "TabSeparated"))
    return [Decimal(line) for line in text.split()]


@pytest.mark.parametrize("first", range(len(PRICES)))
@pytest.mark.parametrize("operation_id", OPERATIONS)
def test_clickhouse_price_updates_store_what_duckdb_stores(session, tmp_path, operation_id, first):
    operation = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path).get_operation(operation_id)
    columns = (
        "o_orderkey Int64, o_totalprice Decimal(15, 2), o_orderpriority String, o_comment String, "
        "o_shippriority Int32, o_clerk String"
    )
    session.query("DROP TABLE IF EXISTS update_ops_orders SYNC")
    session.query(
        f"CREATE TABLE update_ops_orders ({columns}) ENGINE = MergeTree ORDER BY o_orderkey "
        "SETTINGS enable_block_number_column = 1, enable_block_offset_column = 1"
    )
    session.query(f"INSERT INTO update_ops_orders VALUES {_rows(first)}")
    session.query("DROP TABLE IF EXISTS orders SYNC")
    session.query("CREATE TABLE orders ENGINE = Memory AS SELECT * FROM update_ops_orders")
    reference = duckdb.connect()
    reference.execute(
        "CREATE TABLE update_ops_orders (o_orderkey BIGINT, o_totalprice DECIMAL(15,2), o_orderpriority VARCHAR, "
        "o_comment VARCHAR, o_shippriority INTEGER, o_clerk VARCHAR)"
    )
    reference.execute(f"INSERT INTO update_ops_orders VALUES {_rows(first)}")
    reference.execute("CREATE TABLE orders AS SELECT * FROM update_ops_orders")
    steps = (
        (operation.platform_overrides["clickhouse"], operation.write_sql),
        ((operation.cleanup_platform_overrides or {}).get("clickhouse", operation.cleanup_sql), operation.cleanup_sql),
    )

    for clickhouse_sql, reference_sql in steps:
        session.query(clickhouse_sql)
        reference.execute(reference_sql)
        expected = reference.execute("SELECT o_totalprice FROM update_ops_orders ORDER BY o_orderkey").fetchall()

        assert _clickhouse_prices(session) == [price for (price,) in expected]
