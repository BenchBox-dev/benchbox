from __future__ import annotations

from decimal import Decimal

import pytest

from tests.fixtures.dataframe_parity import build_context, result_rows

pytestmark = [pytest.mark.unit, pytest.mark.medium]

_CASES = {
    "no_matching_part": ("Brand#11", [10, 10, 1, 10, 10, 1], ["7.00"] * 6, None),
    "nothing_below_threshold": ("Brand#23", [10] * 6, ["7.00"] * 6, None),
    "zero_sum": ("Brand#23", [100, 100, 1, 100, 100, 1], ["5.00", "5.00", "0.00", "5.00", "5.00", "0.00"], 0.0),
    "nonzero_sum": ("Brand#23", [100, 100, 1, 100, 100, 1], ["5.00", "5.00", "10.50", "5.00", "5.00", "3.50"], 2.0),
}


def _tables(case: str, price_type: str):
    import pandas as pd
    import pyarrow as pa

    brand, quantities, prices, _ = _CASES[case]
    part = pd.DataFrame(
        {"p_partkey": [1, 2], "p_brand": [brand] * 2, "p_container": ["MED BOX"] * 2, "p_size": [10, 40]}
    )
    dtype = pd.ArrowDtype(pa.decimal128(15, 2)) if price_type == "decimal" else "float64"
    values = [Decimal(price) if price_type == "decimal" else float(price) for price in prices]
    lineitem = pd.DataFrame(
        {
            "l_partkey": [1, 1, 1, 2, 2, 2],
            "l_quantity": [float(quantity) for quantity in quantities],
            "l_extendedprice": pd.Series(values, dtype=dtype),
        }
    )
    return {"part": part, "lineitem": lineitem}


@pytest.mark.parametrize("price_type", ["float", "decimal"])
@pytest.mark.parametrize("case", _CASES)
@pytest.mark.parametrize("variant", range(1, 11))
def test_q17_variant_matches_sql_sum(variant, case, price_type):
    duckdb = pytest.importorskip("duckdb")
    from benchbox.core.tpchavoc.dataframe_queries import get_query
    from benchbox.core.tpchavoc.queries import TPCHavocQueryManager

    tables = _tables(case, price_type)
    with duckdb.connect() as connection:
        for name, frame in tables.items():
            connection.register(name, frame)
        ((sql_value,),) = connection.execute(TPCHavocQueryManager().get_query_variant(17, variant)).fetchall()

    expected = _CASES[case][3]
    assert sql_value == expected

    impl = get_query(f"Q17v{variant}").pandas_impl
    for family, npartitions in (("pandas", 1), ("dask", 1), ("dask", 3)):
        rows = result_rows(impl(build_context(family, tables, npartitions=npartitions)))
        assert rows == [(expected,)], (family, npartitions)


@pytest.mark.parametrize("case", _CASES)
@pytest.mark.parametrize("variant", range(1, 11))
def test_q17_expression_preserves_empty_and_zero(variant, case):
    pl = pytest.importorskip("polars")
    from benchbox.core.tpchavoc.dataframe_queries import get_query
    from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

    ctx = PolarsDataFrameAdapter().create_context()
    for name, table in _tables(case, "float").items():
        ctx.register_table(name, pl.from_pandas(table).lazy())
    result = get_query(f"Q17v{variant}").expression_impl(ctx)
    assert result_rows(result) == [(_CASES[case][3],)]
