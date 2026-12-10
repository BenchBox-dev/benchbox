from __future__ import annotations

import pytest

from tests.uat import compatibility
from tests.uat.matrix import BenchmarkInfo

pytestmark = [pytest.mark.unit, pytest.mark.fast]

INFO = BenchmarkInfo("flightdata", "olap", 1.0, None, (0.01, 0.1, 1.0), True)


def _rule(platform: str, scale: float):
    return compatibility.compatibility_rule_for(
        platform, "flightdata", INFO, include_release_gate_runtime_envelopes=True, scale=scale
    )


@pytest.mark.parametrize("platform", ["duckdb", "spark", "polars-df", "starrocks", "datafusion"])
@pytest.mark.parametrize("scale", [0.1, 1.0])
def test_flightdata_that_needs_bts_is_pruned_on_every_platform_with_its_evidence(platform, scale):
    rule = _rule(platform, scale)

    assert rule is not None and rule.status == "blocked"
    assert rule.rule_id.endswith(".bts_outage_prune")
    assert "Temporary prune until the BTS archive cache is seeded" in rule.reason
    assert "48322031923" in rule.evidence and "48533503407" in rule.evidence


@pytest.mark.parametrize("platform", ["duckdb", "spark", "polars-df"])
def test_synthetic_flightdata_and_other_benchmarks_stay_in_the_gate(platform):
    assert _rule(platform, 0.01) is None
    assert (
        compatibility.compatibility_rule_for(
            platform, "tpch", INFO, include_release_gate_runtime_envelopes=True, scale=1.0
        )
        is None
    )


def test_emptying_the_pruned_scales_restores_the_cells(monkeypatch):
    monkeypatch.setattr(compatibility, "_BTS_OUTAGE_PRUNED_SCALES", ())

    assert _rule("duckdb", 0.1) is None


@pytest.mark.parametrize("platform", ["sqlite", "clickhouse-server", "pandas-df"])
def test_a_cell_with_a_permanent_runtime_envelope_keeps_its_own_reason(platform, monkeypatch):
    permanent = _rule(platform, 1.0)
    assert permanent is not None and permanent.rule_id.endswith(".release_gate_runtime_envelope")

    monkeypatch.setattr(compatibility, "_BTS_OUTAGE_PRUNED_SCALES", ())

    assert _rule(platform, 1.0) == permanent
