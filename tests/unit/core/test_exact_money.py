from __future__ import annotations

import pytest
from click.testing import CliRunner

from benchbox.core.run_service import RunRefusedError, refuse_unsupported_run
from benchbox.platforms.questdb_rewrites import rewrite_query

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.mark.parametrize("platform", ["sqlite", "sqlite3", "cudf", "cudf-df"])
def test_decimal_run_refused_before_setup(platform, tmp_path):
    from benchbox.cli.app import cli

    output = tmp_path / "not-created"
    result = CliRunner().invoke(
        cli, ["run", "--platform", platform, "--benchmark", "tpch", "--scale", "0.01", "--dry-run", str(output)]
    )
    assert result.exit_code != 0
    assert "DECIMAL" in result.output and "DuckDB" in result.output
    assert not output.exists()


@pytest.mark.parametrize("benchmark_id", ["tpcds_obt", "datavault", "coffeeshop", "read_primitives", "tpcdi"])
def test_refusal_uses_declared_types(benchmark_id):
    with pytest.raises(RunRefusedError, match="DECIMAL.*DuckDB"):
        refuse_unsupported_run(benchmark_id, platform="sqlite")


def test_questdb_keeps_decimal_writes():
    assert "DECIMAL(15, 2)" in rewrite_query("UPDATE t SET amount = CAST(a AS DECIMAL(15, 2))")


def test_questdb_decimal_wire_values_keep_all_digits():
    import pyarrow as pa

    from benchbox.platforms.questdb import _ilp_lines_from_strings

    prices = pa.array(["1234567890123456.78", "0.10", "-4.00"])
    lines = _ilp_lines_from_strings("orders", ["price"], [prices], None, decimal_columns=frozenset({"price"}))
    assert lines.to_pylist() == ["orders price=1234567890123456.78d", "orders price=0.10d", "orders price=-4.00d"]


def test_questdb_decimal_literal_follows_schema_through_aggregate():
    sql = "SELECT 100.00 * SUM(CASE WHEN x > 0 THEN gross * (1 - discount) ELSE 0 END) FROM receipt"
    assert rewrite_query(sql, decimal_columns=frozenset({"gross", "discount"})) == sql.replace("100.00", "100.00m")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT SUM(ps_supplycost * ps_availqty) * 0.0001 FROM partsupp",
        "SELECT SUM(l_extendedprice) OVER (PARTITION BY l_orderkey) * 0.0001 FROM lineitem",
        "SELECT (SELECT MAX(l_extendedprice) AS high FROM lineitem) * 0.0001",
        "SELECT MAX(l_extendedprice) OVER () * 0.0001 FROM lineitem",
        "SELECT 0.0001 * (SELECT SUM(o_totalprice) FROM orders)",
        "SELECT ABS(COALESCE(SUM(l_extendedprice), 0)) * 0.0001 FROM lineitem",
        "SELECT x.net * 0.0001 FROM (SELECT SUM(ps_supplycost * ps_availqty) AS net FROM partsupp) x",
        "WITH v AS (SELECT l_extendedprice AS amt FROM lineitem) SELECT amt * 0.0001 FROM v",
    ],
)
def test_questdb_decimal_product_and_derived_alias_preserve_exact_literals(sql):
    assert "0.0001m" in rewrite_query(sql)


@pytest.mark.parametrize(
    "arm",
    [
        "COALESCE(l_extendedprice, 0.0001)",
        "CASE WHEN temperature > 0.123 THEN 0.0001 ELSE l_extendedprice END",
        "GREATEST(l_extendedprice, 0.0001)",
        "NULLIF(l_extendedprice, 0.0001)",
        "l_extendedprice IN (0.0001, 1)",
        "l_extendedprice * (1 - 0.0001)",
    ],
)
def test_questdb_common_decimal_arms_do_not_change_predicates(arm):
    rewritten = rewrite_query(f"SELECT {arm} FROM lineitem")
    assert "0.0001m" in rewritten and "0.123m" not in rewritten


def test_transaction_scripts_keep_insert_and_update_literals_exact():
    from benchbox.core.transactional.questdb_sql import rewrite_questdb_operation_sql

    script = (
        "INSERT INTO txn_orders (o_totalprice) VALUES (0.10); "
        "INSERT INTO txn_orders (o_totalprice) SELECT 1000.0 * n FROM t; "
        "UPDATE txn_orders SET o_totalprice = -1.25;"
    )
    result = rewrite_questdb_operation_sql(script)
    assert "0.10m" in result and "1000.0m * n" in result and "-1.25m" in result
    unrelated = "INSERT INTO weather SELECT temperature * 1.8 FROM stations"
    assert rewrite_questdb_operation_sql(unrelated) == unrelated
    for expression in ("ROW_NUMBER() OVER (ORDER BY l_extendedprice)", "(SELECT COUNT(l_extendedprice) FROM lineitem)"):
        assert "0.0001m" not in rewrite_query(f"SELECT {expression} * 0.0001 FROM lineitem")


def test_adapters_refuse_schema_not_in_registry(tmp_path):
    from benchbox.platforms.sqlite import SQLiteAdapter

    class CustomBenchmark:
        def get_schema(self):
            return [{"name": "receipts", "columns": [{"name": "charge", "type": "decimal(8,2)"}]}]

    path = tmp_path / "unopened.sqlite"
    with pytest.raises(RunRefusedError, match="DECIMAL.*DuckDB"):
        SQLiteAdapter(database_path=str(path)).run_benchmark(CustomBenchmark())
    assert not path.exists()


def test_sqlite_load_refuses_decimal_parquet_before_binding(tmp_path):
    from decimal import Decimal

    import pyarrow as pa
    import pyarrow.parquet as pq

    from benchbox.platforms.sqlite import SQLiteAdapter

    path = tmp_path / "events.parquet"
    pq.write_table(pa.table({"amount": pa.array([Decimal("1.25"), None, Decimal("3.75")])}), path)

    class Events:
        tables = {"events": path}

        def get_schema(self):
            return {"events": {"columns": [{"name": "amount", "type": "DECIMAL(15,2)"}]}}

    database = tmp_path / "events.sqlite"
    adapter = SQLiteAdapter(database_path=str(database))
    with pytest.raises(RunRefusedError, match="DECIMAL.*DuckDB"):
        adapter.open_loaded_database(Events(), database_path=str(database))
    assert not database.exists()
