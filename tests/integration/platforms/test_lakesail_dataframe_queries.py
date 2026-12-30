from __future__ import annotations

from contextlib import closing
from types import SimpleNamespace

import pytest

from benchbox.core.equivalence import cross_surface
from tests.utilities.lakesail_server import require_lakesail_server

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
    pytest.mark.resource_heavy,
    pytest.mark.usefixtures("local_spark_gateway", "spark_runtime_environment"),
]


def test_every_tpcds_dataframe_query_matches_duckdb_on_a_sail_server(tmp_path, monkeypatch):
    require_lakesail_server()
    from benchbox.platforms.dataframe.lakesail_df import LakeSailDataFrameAdapter

    gate = cross_surface.get_gate("tpcds")
    data = gate.build(0.01, tmp_path)
    context = LakeSailDataFrameAdapter().load_benchmark_into_context(data.benchmark, data.data_dir, scale_factor=0.01)
    rows = cross_surface.materialize_rows
    monkeypatch.setattr(
        cross_surface,
        "materialize_rows",
        lambda result: rows(SimpleNamespace(native=getattr(result, "native", result).toArrow())),
    )
    compared: dict = {}

    with closing(data.connection):
        divergences = cross_surface.find_cross_surface_divergences(
            data.connection,
            query_ids=data.query_ids,
            reference_sql=data.reference_sql,
            dataframe_query=data.dataframe_query,
            contexts={"expression": context},
            validator=gate.build_validator(),
            backends=("expression",),
            order_statuses=compared,
        )

    assert not divergences, "; ".join(f"{found.key}: {found.detail}" for found in divergences)
    assert {query_id for query_id, _ in compared} == set(data.query_ids)
