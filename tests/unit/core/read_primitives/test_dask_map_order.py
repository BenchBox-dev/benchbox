from __future__ import annotations

from typing import Any

import pytest

from benchbox.core.read_primitives.benchmark import ReadPrimitivesBenchmark
from benchbox.core.read_primitives.dataframe_queries import get_dataframe_queries

dask = pytest.importorskip("dask")
dd = pytest.importorskip("dask.dataframe")
duckdb = pytest.importorskip("duckdb")
pd = pytest.importorskip("pandas")

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def _partsupp() -> Any:
    rows = [
        (part, supplier, float(supplier * 100 + part))
        for part in range(1, 7)
        for supplier in (13, 2, 11, 5, 8, 1, 14, 4, 10, 7, 12, 3, 9, 6)
        if not (part == 5 and supplier == 3)
    ]
    return pd.DataFrame(rows, columns=["ps_partkey", "ps_suppkey", "ps_supplycost"])


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return list(value.items())
    if hasattr(value, "tolist"):
        value = value.tolist()
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return None if pd.isna(value) else value


def _rows(frame: Any) -> list[list[Any]]:
    native = getattr(frame, "native", frame)
    if hasattr(native, "compute"):
        native = native.compute()
    return [[_plain(value) for value in row] for row in native.itertuples(index=False, name=None)]


@pytest.mark.parametrize("partitions", [None, 1, 3], ids=["pandas", "dask-1", "dask-3"])
@pytest.mark.parametrize("query_id", ["map_construction", "map_access", "map_keys_values"])
def test_map_queries_return_suppliers_in_duckdb_order(query_id: str, partitions: int | None) -> None:
    from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter
    from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter

    partsupp = _partsupp()
    with duckdb.connect() as connection:
        connection.register("partsupp", partsupp)
        sql = ReadPrimitivesBenchmark().get_queries(dialect="duckdb")[query_id]
        expected = [[_plain(value) for value in row] for row in connection.execute(sql).fetchall()]

    query = get_dataframe_queries().get_or_raise(query_id).get_impl_for_family("pandas")
    with dask.config.set({"dataframe.convert-string": False}):
        if partitions is None:
            context = PandasDataFrameAdapter().create_context()
            context.register_table("partsupp", partsupp)
            assert _rows(query(context)) == expected
        else:
            adapter = DaskDataFrameAdapter(execution_engine="threaded")
            try:
                context = adapter.create_context()
                context.register_table("partsupp", dd.from_pandas(partsupp, npartitions=partitions))
                assert _rows(query(context)) == expected
            finally:
                adapter.close()
