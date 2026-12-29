from decimal import Decimal

from benchbox.core.tpcds.benchmark.runner import TPCDSBenchmark
from benchbox.core.tpcds.queries import tpcds_query_target
from benchbox.core.tpcds_obt.benchmark import TPCDSOBTBenchmark


def assert_sales_totals(adapter, connection, series, obt):
    benchmark = TPCDSOBTBenchmark() if obt else TPCDSBenchmark()
    target = tpcds_query_target(adapter)
    area = "warehouse_w_warehouse_sq_ft" if obt else "w_warehouse_sq_ft"
    amounts = (
        "SELECT CAST(CASE WHEN n = 1 THEN '90071992547409.93' WHEN n = 30002 THEN '-90071992547409.92' "
        f"ELSE '0.01' END AS DECIMAL(16, 2)) AS jan_sales, 3 AS {area} FROM {series}"
    )

    def fetch(query_id, statement):
        if isinstance(benchmark, TPCDSOBTBenchmark):
            sql = benchmark.translate_query_text(statement, target, query_id=query_id)
        else:
            sql = benchmark.translate_query_text(statement, "netezza", target, query_id=query_id)
            sql = benchmark._apply_target_dialect_overrides(query_id, sql, target)
        result = adapter.execute_query(connection, sql, str(query_id), validate_row_count=False)
        assert result["status"] == "SUCCESS", result.get("error")
        return result["first_row"]

    original = getattr(adapter, "benchmark", None)
    adapter.benchmark = benchmark
    try:
        for sign in ("", "-"):
            (total,) = fetch(4, f"SELECT SUM({sign}jan_sales / 2) AS year_total FROM ({amounts}) AS x")
            assert isinstance(total, Decimal) and total == Decimal(f"{sign}150.005")

        monthly = f"SELECT SUM(jan_sales / {area}) AS jan_sales_per_sq_foot"
        (value,) = fetch(66, f"{monthly} FROM ({amounts}) AS x GROUP BY {area}")
        assert Decimal(str(value)).quantize(Decimal("0.01")) == Decimal("100.00")
        for divisor in ("0", "NULLIF(1, 1)"):
            controls = f"SELECT CAST('0.01' AS DECIMAL(16, 2)) AS jan_sales, {divisor} AS {area}"
            assert fetch(66, f"{monthly} FROM ({controls}) AS x GROUP BY {area}")[0] is None
    finally:
        adapter.benchmark = original
