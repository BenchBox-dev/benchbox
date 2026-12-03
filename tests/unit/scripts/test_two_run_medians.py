from __future__ import annotations

import pytest

from _project.scripts.explorer_pipeline import medians
from benchbox.core.results import corpus_score
from scripts import corpus_compliance_snapshot as snapshot
from tests.unit.core.results.tpch_two_run_fixture import two_run_bundle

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
