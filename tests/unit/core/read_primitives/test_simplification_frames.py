from __future__ import annotations

import itertools
import sqlite3
from typing import Any

import pytest

from benchbox.core.read_primitives.dataframe_queries import REGISTRY
from benchbox.core.read_primitives.simplification import PROBES

pytestmark = [pytest.mark.unit, pytest.mark.medium]

_COLUMNS = ("l_orderkey", "l_partkey", "l_suppkey", "l_linenumber", "l_quantity", "l_discount", "l_tax")
_PROBE_IDS = [probe.query_id for probe in PROBES]


def _rows() -> list[tuple[Any, ...]]:
    quantities = (None, 5, 10, 15, 20, 25, 30, 35, 40)
    discounts = (None, 0.02, 0.05, 0.08)
    taxes = (None, 0.02, 0.04, 0.06)
    partkeys = (25, 25, 35, 10, None, 25, 15)
    suppkeys = (25, 10, 35, 35, 25, None, 15)
    orderkeys = (25, 25, 35, 10, 7, 25, None)
    rows = []
    for index, (quantity, discount, tax) in enumerate(itertools.product(quantities, discounts, taxes)):
        slot = index % len(partkeys)
        rows.append((orderkeys[slot], partkeys[slot], suppkeys[slot], index % 7 + 1, quantity, discount, tax))
    return rows


@pytest.fixture(scope="module")
def expected_counts() -> dict[str, int]:
    connection = sqlite3.connect(":memory:")
    connection.execute(f"CREATE TABLE lineitem ({', '.join(_COLUMNS)})")
    connection.executemany(f"INSERT INTO lineitem VALUES ({', '.join('?' * len(_COLUMNS))})", _rows())
    counts = {probe.query_id: connection.execute(probe.sql).fetchone()[0] for probe in PROBES}
    connection.close()
    return counts


def _query(query_id: str) -> Any:
    return REGISTRY.get_or_raise(query_id)


def _pandas_frame(nullable_integers: bool) -> Any:
    import pandas as pd

    frame = pd.DataFrame(_rows(), columns=list(_COLUMNS))
    if nullable_integers:
        frame = frame.astype(dict.fromkeys(_COLUMNS[:5], "Int64"))
        frame = frame.astype({"l_discount": "Float64", "l_tax": "Float64"})
    return frame


def _pandas_count(result: Any) -> int:
    native = getattr(result, "native", result)
    if hasattr(native, "compute"):
        native = native.compute()
    return int(native["matched_rows"].iloc[0])


def _pandas_context(nullable_integers: bool) -> Any:
    from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter

    ctx = PandasDataFrameAdapter().create_context()
    ctx.register_table("lineitem", _pandas_frame(nullable_integers))
    return ctx


@pytest.mark.parametrize("query_id", _PROBE_IDS)
@pytest.mark.parametrize("nullable_integers", [False, True], ids=["numpy", "nullable"])
def test_pandas_matches_sql_counts_with_null_semantics(query_id, nullable_integers, expected_counts):
    ctx = _pandas_context(nullable_integers)

    result = _query(query_id).pandas_impl(ctx)

    assert _pandas_count(result) == expected_counts[query_id]


@pytest.mark.parametrize("query_id", _PROBE_IDS)
def test_dask_matches_sql_counts_with_null_semantics(query_id, expected_counts):
    dd = pytest.importorskip("dask.dataframe")
    from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter

    adapter = DaskDataFrameAdapter(execution_engine="threaded")
    try:
        ctx = adapter.create_context()
        ctx.register_table("lineitem", dd.from_pandas(_pandas_frame(False), npartitions=3))

        result = _query(query_id).pandas_impl(ctx)

        assert _pandas_count(result) == expected_counts[query_id]
    finally:
        adapter.close()


@pytest.mark.parametrize("query_id", _PROBE_IDS)
def test_polars_matches_sql_counts_with_null_semantics(query_id, expected_counts):
    pl = pytest.importorskip("polars")
    from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

    ctx = PolarsDataFrameAdapter().create_context()
    ctx.register_table("lineitem", pl.DataFrame(_rows(), schema=list(_COLUMNS), orient="row").lazy())

    result = _query(query_id).expression_impl(ctx).collect()

    assert result.columns == ["matched_rows"]
    assert result["matched_rows"].to_list() == [expected_counts[query_id]]


@pytest.mark.parametrize("query_id", _PROBE_IDS)
def test_datafusion_matches_sql_counts_with_null_semantics(query_id, expected_counts):
    pytest.importorskip("datafusion")
    import pyarrow as pa

    from benchbox.platforms.dataframe.datafusion_df import DataFusionDataFrameAdapter

    adapter = DataFusionDataFrameAdapter(target_partitions=2)
    ctx = adapter.create_context()
    table = pa.table(dict(zip(_COLUMNS, zip(*_rows(), strict=True), strict=True)))
    adapter.session_ctx.register_record_batches("lineitem", [table.to_batches()])
    ctx.register_table("lineitem", adapter.session_ctx.table("lineitem"))

    result = _query(query_id).expression_impl(ctx).collect()

    assert result.column("matched_rows").to_pylist() == [expected_counts[query_id]]


def test_fixture_exercises_null_and_complement_edge_cases(expected_counts):
    total = len(_rows())
    non_null_quantity = sum(row[4] is not None for row in _rows())
    assert non_null_quantity < total
    assert expected_counts["optimizer_simplify_ref_nonnull"] == non_null_quantity
    assert expected_counts["optimizer_simplify_excluded_middle"] == non_null_quantity
    assert expected_counts["optimizer_simplify_null_not_in"] == 0
    assert expected_counts["optimizer_simplify_ref_equal_keys"] > 0
    assert expected_counts["optimizer_simplify_null_in"] == expected_counts["optimizer_simplify_ref_set"] > 0
