from __future__ import annotations

from contextlib import closing
from datetime import datetime
from decimal import Decimal

import pytest

from benchbox.core.equivalence.cross_surface import GATES, get_gate

dask = pytest.importorskip("dask")
pd = pytest.importorskip("pandas")

from benchbox.core.dataframe.pandas_ops import materialize_result
from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

_REFUSED = {"vector_search"}
_OVER_A_MINUTE = {"joinorder_synthetic", "tpcds"}
_ONE_ROW = {
    "amplab": {"1a"},
    "clickbench": {"Q30"},
    "datavault": {"Q6", "Q16", "Q19"},
    "h2odb": {"Q2"},
    "nyctaxi": {"single-day-summary"},
}


def _comparable(value):
    if isinstance(value, datetime):
        return pd.Timestamp(value)
    return pytest.approx(float(value)) if isinstance(value, (int, float, Decimal)) else value


@pytest.mark.parametrize(
    "name",
    [
        pytest.param(name, marks=pytest.mark.slow) if name in _OVER_A_MINUTE else name
        for name in sorted(set(GATES) - _REFUSED)
    ],
)
def test_every_dask_result_outside_one_collection_is_computed(name, tmp_path):
    gate = get_gate(name)
    data = gate.build(min(gate.scale_factor, 0.01), tmp_path / "data")
    with (
        closing(data.connection) as connection,
        closing(DaskDataFrameAdapter(working_dir=tmp_path / "work", execution_engine="threaded")) as adapter,
    ):
        context = adapter.load_benchmark_into_context(data.benchmark, data.data_dir, scale_factor=0.01)
        problems = {}
        checked = set()
        for query_id in data.query_ids:
            query = data.dataframe_query(query_id)
            built = query.get_impl_for_family("pandas")(context)
            if query_id not in _ONE_ROW.get(name, ()) and dask.is_dask_collection(getattr(built, "native", built)):
                continue
            result = adapter.execute_query(context, query)
            row = result.get("first_row") or ()
            if result["status"] != "SUCCESS" or any(dask.is_dask_collection(value) for value in row):
                problems[query_id] = result.get("error") or "uncomputed value"
            if query_id in _ONE_ROW.get(name, ()):
                expected = connection.execute(data.reference_sql(query_id)).fetchone()
                assert tuple(_comparable(value) for value in expected) == tuple(
                    float(value) if isinstance(value, Decimal) else value for value in row
                ), query_id
                checked.add(query_id)
    assert not problems
    assert checked == _ONE_ROW.get(name, set())


@pytest.mark.parametrize("profiled", [False, True])
def test_a_value_that_stays_uncomputed_fails_the_query(profiled, tmp_path, monkeypatch):
    from benchbox.core.dataframe.query import DataFrameQuery
    from benchbox.platforms.dataframe import pandas_family

    monkeypatch.setattr(pandas_family, "materialize_result", lambda result: result)
    query = DataFrameQuery(
        query_id="1",
        query_name="lazy",
        description="lazy",
        pandas_impl=lambda ctx: pd.DataFrame({"total": [dask.delayed(sum)([1, 2])]}),
    )
    with closing(DaskDataFrameAdapter(working_dir=tmp_path, execution_engine="threaded")) as adapter:
        context = adapter.create_context()
        result = (
            adapter.execute_query_profiled(context, query)[0] if profiled else adapter.execute_query(context, query)
        )

    assert result["status"] == "FAILED"
    assert "never computed" in result["error"]


def test_lazy_values_in_one_result_share_a_single_computation():
    calls = []
    scan = dask.delayed(lambda: calls.append(1) or 5, pure=True)()
    frame = pd.DataFrame({"a": [scan + 1], "b": [scan + 2], "c": ["text"]})

    computed = materialize_result(frame)

    assert computed.iloc[0].tolist() == [6, 7, "text"]
    assert calls == [1]
    assert dask.is_dask_collection(frame.iloc[0, 0])


@pytest.mark.parametrize("wrap", [lambda value: [value], lambda value: {"total": value}, lambda value: (value,)])
def test_lazy_values_in_plain_containers_are_computed(wrap):
    assert materialize_result(wrap(dask.delayed(sum)([1, 2]))) == wrap(3)
