# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

from decimal import Decimal

import pyarrow as pa
import pytest

pytest.importorskip("polars", reason="Polars not installed")
pytest.importorskip("pandas", reason="Pandas not installed")
pytest.importorskip("duckdb", reason="DuckDB not installed")

from benchbox import ReadPrimitives
from benchbox.core.equivalence.cross_surface import (
    GATES,
    build_production_contexts,
    count_executed_cells,
    find_cross_surface_divergences,
    find_cross_surface_dtype_divergences,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.medium,
    pytest.mark.duckdb,
]


@pytest.mark.timeout(600)
def test_read_primitives_dataframe_surface_equivalent_to_sql(tmp_path):
    gate = GATES["read_primitives"]
    data = gate.build(gate.scale_factor, tmp_path)
    connection = data.connection
    try:
        contexts = build_production_contexts(
            data.benchmark, data.data_dir, backends=gate.backends, scale_factor=gate.scale_factor
        )
        divergences = find_cross_surface_divergences(
            connection,
            query_ids=data.query_ids,
            reference_sql=data.reference_sql,
            dataframe_query=data.dataframe_query,
            contexts=contexts,
            validator=gate.build_validator(),
            backends=gate.backends,
        )
        coverage = count_executed_cells(data.query_ids, data.dataframe_query, gate.backends)
    finally:
        connection.close()

    missing = sorted(backend for backend, count in coverage.items() if count == 0)
    assert not missing, f"gated Read Primitives backend(s) implement no queries: {missing}"

    unexpected = {d.key for d in divergences} - set(gate.known_divergences)
    assert not unexpected, "Read Primitives DataFrame surface diverges from SQL: " + ", ".join(
        f"{d.key} ({d.detail})" for d in divergences if d.key in unexpected
    )


@pytest.mark.timeout(600)
def test_read_primitives_expression_frame_dtypes_match_sql(tmp_path):
    gate = GATES["read_primitives"]
    data = gate.build(gate.scale_factor, tmp_path)
    connection = data.connection
    try:
        contexts = build_production_contexts(
            data.benchmark, data.data_dir, backends=gate.backends, scale_factor=gate.scale_factor
        )
        divergences, compared = find_cross_surface_dtype_divergences(
            connection,
            query_ids=data.query_ids,
            reference_sql=data.reference_sql,
            dataframe_query=data.dataframe_query,
            contexts=contexts,
            backends=("expression",),
            skip_keys=gate.dtype_skip_keys,
            skip_query_ids=frozenset({"json_extract_nested"}),
        )
    finally:
        connection.close()

    assert compared.get("expression", 0) > 100, (
        f"dtypes compared on too few cells ({compared}): the cell must not go green by comparing nothing"
    )
    assert not divergences, "Read Primitives expression frame dtypes diverge from SQL: " + ", ".join(
        f"{d.key} ({d.detail})" for d in divergences
    )


@pytest.mark.parametrize("engine", ["duckdb", "datafusion"])
def test_decimal_unit_price_exact_sql(engine, tmp_path):
    benchmark = ReadPrimitives(output_dir=tmp_path)
    sql = benchmark.get_queries(dialect=engine)["decimal_arithmetic"]
    dialect = "ducklake" if engine == "duckdb" else engine
    assert benchmark.translate_query("decimal_arithmetic", dialect) == sql
    decimal_type = pa.decimal128(15, 2)

    def lineitems(rows):
        return pa.table(
            {
                "l_orderkey": range(len(rows)),
                "l_extendedprice": pa.array([Decimal(price) for price, _ in rows], type=decimal_type),
                "l_quantity": pa.array([Decimal(quantity) for _, quantity in rows], type=decimal_type),
                "l_discount": pa.array([Decimal("0.10")] * len(rows), type=decimal_type),
                "l_tax": pa.array([Decimal("0.05")] * len(rows), type=decimal_type),
            }
        )

    def run(rows):
        items = lineitems(rows)
        if engine == "duckdb":
            import duckdb

            with duckdb.connect() as connection:
                connection.register("lineitem", items)
                return connection.sql(sql).to_arrow_table()

        datafusion = pytest.importorskip("datafusion")
        ctx = datafusion.SessionContext()
        ctx.register_record_batches("lineitem", [items.to_batches()])
        return ctx.sql(sql).to_arrow_table()

    result = run(
        [
            ("0.01", "83886.08"),
            ("0.03", "8"),
            ("0.02", "0.03"),
            ("-0.02", "0.03"),
            ("9999999999999.99", "0.01"),
            ("-9999999999999.99", "0.01"),
            ("0", "167772.16"),
            ("0.01", "0"),
            ("0.01", "-167772.16"),
            ("0.01", "503316.48"),
        ]
    )
    assert result.schema.field("unit_price").type == pa.decimal128(38, 23)
    assert {row["l_orderkey"]: row["unit_price"] for row in result.to_pylist()} == {
        0: Decimal("0.00000011920928955078125"),
        1: Decimal("0.00375"),
        2: Decimal("0.66666666666666666666666"),
        3: Decimal("-0.66666666666666666666666"),
        4: Decimal("999999999999999"),
        5: Decimal("-999999999999999"),
        6: Decimal("0"),
        9: Decimal("0.00000001986821492513020"),
    }
    with pytest.raises(Exception, match="Exact quotient exceeds scale 23"):
        run([("0.01", "1"), ("-0.01", "167772.16")])


def test_decimal_arithmetic_direct_run_reports_executed_sql(tmp_path):
    import duckdb

    benchmark = ReadPrimitives(output_dir=tmp_path)
    query_id = "decimal_arithmetic"
    with duckdb.connect() as connection:
        connection.execute(
            """
            CREATE TABLE lineitem (
                l_orderkey INTEGER, l_extendedprice DECIMAL(15,2), l_quantity DECIMAL(15,2),
                l_discount DECIMAL(15,2), l_tax DECIMAL(15,2)
            );
            INSERT INTO lineitem VALUES (1, -0.02, 0.03, 0, 0);
            """
        )
        report = benchmark.run_benchmark(connection, [query_id], iterations=2)["queries"][query_id]
        expected = [(1, Decimal("-0.02"), Decimal("-0.66666666666666666666666"))]
        assert benchmark.execute_query(query_id, connection) == expected
        assert connection.execute(report["sql_text"]).fetchall() == expected

    assert report["sql_text"] == benchmark.translate_query(query_id, "duckdb")
    assert [(run["success"], run["rows"]) for run in report["iterations"]] == [(True, 1), (True, 1)]
