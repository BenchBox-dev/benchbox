from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
import pytest

from benchbox.core.benchmark_loader import get_benchmark_instance
from benchbox.core.config import BenchmarkConfig
from benchbox.platforms.dataframe.benchmark_mixin import DataFrameRunOptions
from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

CONFIG = BenchmarkConfig(name="tpcds_obt", display_name="TPC-DS OBT", scale_factor=0.01, options={})


@pytest.fixture(scope="module")
def obt(tmp_path_factory: pytest.TempPathFactory) -> tuple[Any, Path]:
    data = tmp_path_factory.mktemp("obt_mean")
    benchmark = get_benchmark_instance(CONFIG, None, output_dir=data)
    benchmark.generate_data()
    return benchmark, data


def _dask_adapter() -> Any:
    pytest.importorskip("dask.dataframe")
    from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter

    return DaskDataFrameAdapter(execution_engine="threaded")


@pytest.mark.parametrize("adapter_factory", [PandasDataFrameAdapter, _dask_adapter], ids=["pandas", "dask"])
def test_means_keep_precision_and_sums_stay_exact(obt: tuple[Any, Path], tmp_path: Path, adapter_factory: Any) -> None:
    benchmark, data = obt
    adapter = adapter_factory()
    context = adapter.create_context()
    adapter._load_data_phase(context, CONFIG, benchmark, data, DataFrameRunOptions(cache_dir=tmp_path))
    queries = {query.query_id: query for query in benchmark.get_dataframe_queries()}
    connection = duckdb.connect()
    path = next(data.rglob("*.parquet"))
    connection.execute(f"CREATE VIEW tpcds_sales_returns_obt AS SELECT * FROM read_parquet('{path}')")

    for query_id in ("obt_avg_ticket_by_channel", "obt_ticket_extremes", "obt_channel_revenue"):
        query = queries[query_id]
        result = query.pandas_impl(context)
        expected = connection.execute(query.sql_equivalent).fetchall()
        actual = list(result.itertuples(index=False, name=None))
        assert len(actual) == len(expected)
        for row, expected_row in zip(actual, expected):
            for value, truth in zip(row, expected_row):
                if isinstance(truth, float):
                    assert float(value) == pytest.approx(truth, abs=1e-6)
                elif isinstance(truth, Decimal):
                    assert Decimal(str(value)) == truth
                else:
                    assert value == truth
