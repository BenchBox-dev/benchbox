from __future__ import annotations

import pytest

from _project.scripts.explorer_pipeline.models import get_ranking_config, primary_metric_value
from _project.scripts.explorer_pipeline.transformer import _tpc_di_rps
from tests.fixtures.tpcdi_result import complete_payload

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]


class Row:
    tpc_di_rps = 2501.0
    display_geomean_ms = 9.0


def test_tpcdi_ranks_by_tpc_di_rps_descending() -> None:
    config = get_ranking_config("tpcdi", "power")

    assert (config.primary_metric, config.primary_order) == ("tpc_di_rps", "desc")
    assert primary_metric_value(Row(), config.primary_metric) == 2501.0


def test_the_metric_comes_from_the_tpc_metrics_of_the_bundle() -> None:
    payload = complete_payload()

    assert _tpc_di_rps(payload) == float(payload["summary"]["tpc_metrics"]["tpc_di_rps"])
    assert _tpc_di_rps({"summary": {}}) is None
    assert _tpc_di_rps({"summary": {"tpc_metrics": {"tpc_di_rps": True}}}) is None


def test_other_benchmarks_keep_their_metrics() -> None:
    assert get_ranking_config("tpch", "power").primary_metric == "power_score"
    assert get_ranking_config("clickbench", "power").primary_metric == "display_geomean_ms"
