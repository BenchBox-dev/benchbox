from __future__ import annotations

import pytest

from _project.scripts.explorer_pipeline import medians
from benchbox.core.results import corpus_score
from scripts import corpus_compliance_snapshot as snapshot
from tests.unit.core.results.tpch_two_run_fixture import two_run_bundle
from tests.unit.scripts.explorer_pipeline.conftest import scored_minimal_bundle

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_snapshot_medians_keep_the_two_runs_apart() -> None:
    merged = snapshot._median_data([two_run_bundle(), two_run_bundle()])

    assert corpus_score.power_at_size(merged, 1) == pytest.approx(1000.0)
    assert corpus_score.power_at_size(merged, 2) == pytest.approx(2000.0)
    assert corpus_score.combined_score(merged) == pytest.approx(300.0, abs=0.1)


def test_explorer_medians_keep_the_two_runs_apart() -> None:
    merged = medians._median_queries([two_run_bundle(), two_run_bundle()])

    power_rows = [row for row in merged if row.get("test_type") == "power"]
    assert len(power_rows) == 44
    assert {row.get("run") for row in power_rows} == {None, 2}


def _stream_run(final_iteration: int, factor: float) -> dict:
    data = scored_minimal_bundle(1000.0)
    data["queries"] = [
        {
            **query,
            "iter": final_iteration,
            "stream": final_iteration,
            "run_type": "measurement",
            "ms": query["ms"] * factor,
        }
        for query in data["queries"]
    ]
    return data


def test_snapshot_medians_merge_runs_ending_on_different_streams_into_one_row_per_query() -> None:
    runs = [_stream_run(1, 1.0), _stream_run(3, 2.0), _stream_run(2, 3.0)]

    merged = snapshot._median_data(runs)

    assert len(merged["queries"]) == len(runs[0]["queries"])
    assert corpus_score.power_at_size(merged) == pytest.approx(500.0)


def test_snapshot_medians_keep_a_repeated_query_so_no_power_score_is_produced() -> None:
    runs = [_stream_run(1, 1.0), _stream_run(1, 2.0)]
    runs[0]["queries"].append(dict(runs[0]["queries"][0]))

    assert corpus_score.power_at_size(snapshot._median_data(runs)) is None
