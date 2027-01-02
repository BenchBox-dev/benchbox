from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from datetime import datetime
from decimal import Decimal

import pytest

from benchbox.core.equivalence.cross_surface import GATES, get_gate

dask = pytest.importorskip("dask")
pd = pytest.importorskip("pandas")
dd = pytest.importorskip("dask.dataframe")

from benchbox.core.dataframe.pandas_ops import materialize_result
from benchbox.platforms.dataframe import pandas_family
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
            if name == "joinorder_synthetic" and not str(query_id).endswith("a"):
                continue
            query = data.dataframe_query(query_id)
            built = query.get_impl_for_family("pandas")(context)
            if query_id not in _ONE_ROW.get(name, ()) and dask.is_dask_collection(getattr(built, "native", built)):
                continue
            result = adapter.execute_query(context, replace(query, pandas_impl=lambda _, built=built: built))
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


def test_data_vault_q17_is_computed_when_its_filter_finds_rows(tmp_path, monkeypatch):
    from benchbox.core.datavault.dataframe_queries import parameters

    data = get_gate("datavault").build(0.01, tmp_path / "data")
    with (
        closing(data.connection) as connection,
        closing(DaskDataFrameAdapter(working_dir=tmp_path / "work", execution_engine="threaded")) as adapter,
    ):
        brand, container, expected = connection.execute(
            """
            SELECT p_brand, p_container, sum(l_extendedprice) / 7.0
            FROM (
                SELECT p_brand, p_container, l_extendedprice, l_quantity,
                       0.2 * avg(l_quantity) OVER (PARTITION BY hk_part) AS small_quantity
                FROM link_lineitem
                JOIN sat_lineitem USING (hk_lineitem_link)
                JOIN sat_part USING (hk_part)
                WHERE sat_lineitem.load_end_dts IS NULL AND sat_part.load_end_dts IS NULL
            )
            WHERE l_quantity < small_quantity
            GROUP BY p_brand, p_container
            ORDER BY 3 DESC
            LIMIT 1
            """
        ).fetchone()
        monkeypatch.setitem(parameters.DATAVAULT_DEFAULT_PARAMS, "Q17", {"brand": brand, "container": container})
        context = adapter.load_benchmark_into_context(data.benchmark, data.data_dir, scale_factor=0.01)
        result = adapter.execute_query(context, data.dataframe_query("Q17"))

    assert result["status"] == "SUCCESS"
    assert result["first_row"] == (pytest.approx(float(expected)),)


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


def test_results_without_lazy_values_are_not_computed_again(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(dask, "compute", lambda *values: calls.append(values) or values)
    amounts = pd.Series([1.5, 2.5])
    assert materialize_result(amounts) is amounts
    assert calls == []

    monkeypatch.setattr(pandas_family, "materialize_result", lambda result: calls.append(result) or result)
    with closing(DaskDataFrameAdapter(working_dir=tmp_path, execution_engine="threaded")) as adapter:
        computed = adapter._compute_result(dd.from_pandas(pd.DataFrame({"a": ["x", "y"]}), npartitions=2))

    assert computed["a"].tolist() == ["x", "y"]
    assert calls == []


@pytest.mark.parametrize(
    "build",
    [
        lambda context: context.scalar_to_df({"total": context.get_table("t")["a"].sum()}),
        lambda context: dask.delayed(lambda: pd.DataFrame({"total": [dask.delayed(sum)([1, 2])]}))(),
    ],
    ids=["wrapped_frame", "delayed_frame"],
)
def test_lazy_cells_in_a_plain_frame_are_still_computed(build, tmp_path):
    from benchbox.core.dataframe.query import DataFrameQuery

    query = DataFrameQuery(query_id="1", query_name="cells", description="cells", pandas_impl=build)
    with closing(DaskDataFrameAdapter(working_dir=tmp_path, execution_engine="threaded")) as adapter:
        context = adapter.create_context()
        context.register_table("t", dd.from_pandas(pd.DataFrame({"a": [1, 2]}), npartitions=2))
        result = adapter.execute_query(context, query)

    assert result["status"] == "SUCCESS", result.get("error")
    assert result["first_row"] == (3,)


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
