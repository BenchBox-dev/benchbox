from __future__ import annotations

from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.core.loaded_data import dataframe_money_type
from benchbox.core.tpcds_obt.benchmark import TPCDSOBTBenchmark
from benchbox.core.tpcds_obt.dataframe_queries import OBT_TABLE, REGISTRY
from benchbox.platforms import get_dataframe_adapter
from tests.unit.core.tpcds_obt.test_tpcds_obt_dataframe_execution import _make_obt

pytestmark = [pytest.mark.unit, pytest.mark.medium]

MONEY = (
    "sales_price",
    "ext_discount_amt",
    "coupon_amt",
    "net_paid",
    "net_paid_inc_tax",
    "net_profit",
    "return_amount",
)


@pytest.fixture(scope="module")
def obt_file(tmp_path_factory: pytest.TempPathFactory) -> Any:
    table = pa.Table.from_pandas(_make_obt(), preserve_index=False)
    for name in MONEY:
        index = table.column_names.index(name)
        table = table.set_column(index, name, table[name].cast(pa.decimal128(15, 2)))
    path = tmp_path_factory.mktemp("obt") / f"{OBT_TABLE}.parquet"
    pq.write_table(table, path)
    return path


def _rows(frame: Any) -> list[tuple[Any, ...]]:
    collected = frame.collect().to_pandas() if hasattr(frame, "collect") else frame
    collected = collected.compute() if hasattr(collected, "compute") else collected
    return sorted(collected.itertuples(index=False, name=None), key=repr)


@pytest.mark.parametrize("engine", ["pandas", "dask"])
def test_every_obt_query_matches_the_exact_answer_on_loaded_float_money(
    engine: str, obt_file: Any, tmp_path: Any
) -> None:
    pytest.importorskip(engine)
    options = {"execution_engine": "threaded"} if engine == "dask" else {}
    adapter = get_dataframe_adapter(f"{engine}-df", working_dir=tmp_path / "work", **options)
    exact = get_dataframe_adapter("polars-df")
    try:
        ctx, exact_ctx = adapter.create_context(), exact.create_context()
        ctx.register_table(OBT_TABLE, adapter.read_parquet(obt_file))
        exact_ctx.register_table(OBT_TABLE, exact.read_parquet(obt_file))
        queries = REGISTRY.get_all_queries()

        assert len(queries) == 17
        for query in queries:
            actual = _rows(query.pandas_impl(ctx))
            wanted = _rows(query.expression_impl(exact_ctx))
            assert len(actual) == len(wanted), query.query_id
            for row, expected in zip(actual, wanted, strict=True):
                numbers = [float(value) if not isinstance(value, str) else value for value in expected]
                assert list(row) == pytest.approx(numbers, rel=1e-10), query.query_id
        assert dataframe_money_type(TPCDSOBTBenchmark(scale_factor=0.01), "tpcds_obt", ctx) == "float"
    finally:
        if hasattr(adapter, "close"):
            adapter.close()
