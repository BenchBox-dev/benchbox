from __future__ import annotations

from contextlib import closing

import pytest

from benchbox.core.equivalence.cross_surface import find_cross_surface_divergences, get_gate

pytestmark = [pytest.mark.unit, pytest.mark.medium]

_SCALAR_ONLY = {"single-day-summary"}


@pytest.mark.parametrize("engine", ["pandas", "dask"])
@pytest.mark.parametrize(
    ("name", "query_ids"),
    [
        ("nyctaxi", None),
        (
            "read_primitives",
            {"aggregation_materialize_subquery", "optimizer_aggregate_pushdown", "timeseries_trend_analysis"},
        ),
        ("tpcds", {"1", "6", "24", "24b", "30", "44", "65", "78", "81"}),
        ("tpch", None),
    ],
)
def test_dataframe_family_matches_duckdb(name, query_ids, engine, tmp_path):
    pytest.importorskip("dask")
    from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter
    from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter

    gate = get_gate(name)
    data = gate.build(0.01, tmp_path / "data")
    selected = [q for q in data.query_ids if (str(q) in query_ids if query_ids else q not in _SCALAR_ONLY)]
    assert len(selected) >= len(query_ids or ())
    statuses = {}
    with (
        closing(data.connection) as connection,
        closing(DaskDataFrameAdapter(working_dir=tmp_path / "dask", execution_engine="threaded")) as dask_adapter,
    ):
        adapter = dask_adapter if engine == "dask" else PandasDataFrameAdapter(working_dir=tmp_path / "work")
        context = adapter.load_benchmark_into_context(data.benchmark, data.data_dir, scale_factor=0.01)
        differences = find_cross_surface_divergences(
            connection,
            query_ids=selected,
            reference_sql=data.reference_sql,
            dataframe_query=data.dataframe_query,
            contexts={"pandas": context},
            validator=gate.build_validator(),
            backends=("pandas",),
            order_statuses=statuses,
        )

    unknown = [item for item in differences if f"{item.query_id}_pandas" not in gate.known_divergences]
    assert not unknown
    assert {query_id for query_id, _ in statuses} == set(selected)
