from __future__ import annotations

import json
from typing import Any

import pytest

from benchbox.core.results import plans_companion
from benchbox.core.results.plans_companion import RAW_EXPLAIN_OMITTED_KEY, plans_companion_text
from scripts import verify_seed_intake as verifier

from .test_verify_seed_intake import FIXTURE

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.fixture
def fixture_pair() -> tuple[dict[str, Any], dict[str, Any]]:
    primary = json.loads(FIXTURE.read_bytes())
    plans = json.loads(FIXTURE.with_suffix(".plans.json").read_bytes())
    plans["queries"]["Q1#0:power"]["plan"]["raw_explain_output"] = None
    return primary, plans


def test_verifier_accepts_the_slimmed_companion(fixture_pair: tuple[dict[str, Any], dict[str, Any]]) -> None:
    primary, plans = fixture_pair
    slimmed = json.loads(plans_companion_text(plans))

    verifier.check_plans(primary, slimmed)

    assert RAW_EXPLAIN_OMITTED_KEY not in slimmed
    assert slimmed["queries"]["Q1#0:power"]["fingerprint"] == plans["queries"]["Q1#0:power"]["fingerprint"]


def test_verifier_accepts_the_over_cap_fallback_companion(
    monkeypatch: pytest.MonkeyPatch, fixture_pair: tuple[dict[str, Any], dict[str, Any]]
) -> None:
    primary, plans = fixture_pair
    monkeypatch.setattr(plans_companion, "PLANS_COMPANION_BYTE_CAP", 10)

    fallback = json.loads(plans_companion_text(plans))

    assert fallback[RAW_EXPLAIN_OMITTED_KEY] is True
    assert "raw_explain_output" not in fallback["queries"]["Q1#0:power"]["plan"]
    assert fallback["queries"]["Q1#0:power"]["plan"]["logical_root"]
    verifier.check_plans(primary, fallback)


@pytest.mark.parametrize("marker", [False, "yes", 1])
def test_verifier_refuses_a_malformed_omission_marker(
    fixture_pair: tuple[dict[str, Any], dict[str, Any]], marker: object
) -> None:
    primary, plans = fixture_pair
    plans[RAW_EXPLAIN_OMITTED_KEY] = marker
    with pytest.raises(verifier.Refusal, match=RAW_EXPLAIN_OMITTED_KEY):
        verifier.check_plans(primary, plans)


def test_power_only_capture_requires_evidence_only_for_power_rows() -> None:
    base = {"id": "Q1", "ms": 1, "status": "SUCCESS", "run_type": "measurement", "stream": 0, "iter": 1}
    rows = [
        dict(base, test_type="power", plan_capture_error="timed out"),
        dict(base, test_type="throughput", stream=1),
    ]
    payload = {"queries": {}, "errors": [{"query_id": "Q1", "error": "timed out", "test_type": "power"}]}

    verifier.check_plan_attachments(rows, payload, power_only=True)
    with pytest.raises(verifier.Refusal, match="without plan evidence"):
        verifier.check_plan_attachments(rows, payload)


def test_power_only_capture_fails_closed_for_unlabeled_rows() -> None:
    row = {"id": "Q1", "ms": 1, "status": "SUCCESS", "run_type": "measurement", "stream": 0, "iter": 1}
    payload = {"queries": {}, "errors": []}

    with pytest.raises(verifier.Refusal, match="without plan evidence"):
        verifier.check_plan_attachments([row], payload, power_only=True)


def _polars_text_pair() -> tuple[dict[str, Any], dict[str, Any]]:
    source = FIXTURE.parents[2] / "polars-df/sf0.01/tpch_sf001_polars_df_20261206_070858_07e6939d.json"
    primary = json.loads(source.read_bytes())
    plans = json.loads(source.with_suffix(".plans.json").read_bytes())
    plans["queries"] = {key: entry for key, entry in plans["queries"].items() if "fingerprint_variants" not in entry}
    plans["plans_captured"] = len({key.partition("#")[0] for key in plans["queries"]})
    selected = {verifier.normalize_query_id(key.partition("#")[0]) for key in plans["queries"]}
    primary["queries"] = [row for row in primary["queries"] if verifier.normalize_query_id(row["id"]) in selected]
    return primary, plans


def test_slimmed_text_plan_with_empty_optimization_hints_still_verifies() -> None:
    primary, plans = _polars_text_pair()
    for entry in plans["queries"].values():
        entry["plan"]["optimization_hints"] = []
    verifier.check_plans(primary, plans)

    slimmed = json.loads(plans_companion_text(plans))

    assert all(entry["plan"]["optimization_hints"] == [] for entry in slimmed["queries"].values())
    verifier.check_plans(primary, slimmed)


def test_slimming_every_fixture_companion_keeps_it_verifiable() -> None:
    primary, plans = _polars_text_pair()
    verifier.check_plans(primary, json.loads(plans_companion_text(plans)))


def test_unknown_plan_capture_scope_is_refused(fixture_pair: tuple[dict[str, Any], dict[str, Any]]) -> None:
    primary, plans = fixture_pair
    primary["config"]["plan_capture_scope"] = "throughput"
    with pytest.raises(verifier.Refusal, match="unknown plan_capture_scope"):
        verifier.check_plans(primary, plans)


@pytest.mark.parametrize("key", ["Q1#0:throughput", "Q1#1:throughput:2", "Q1#0:maintenance:2"])
def test_power_scope_refuses_non_power_entries(fixture_pair: tuple[dict[str, Any], dict[str, Any]], key: str) -> None:
    primary, plans = fixture_pair
    primary["config"]["plan_capture_scope"] = "power"
    plans["queries"][key] = plans["queries"]["Q1#0:power"]
    with pytest.raises(verifier.Refusal, match="outside the power phase"):
        verifier.check_plans(primary, plans)


def test_power_scope_exempts_only_rows_naming_a_non_power_phase() -> None:
    base = {"id": "Q1", "ms": 1, "status": "SUCCESS", "run_type": "measurement", "stream": 0, "iter": 1}
    payload = {"queries": {}, "errors": []}
    verifier.check_plan_attachments([dict(base, test_type="throughput")], payload, power_only=True)
    for label in ("warmup-ish", "power"):
        with pytest.raises(verifier.Refusal, match="without plan evidence"):
            verifier.check_plan_attachments([dict(base, test_type=label)], payload, power_only=True)


def test_power_scope_accepts_keys_without_a_phase_suffix_but_refuses_named_non_power_phases(
    fixture_pair: tuple[dict[str, Any], dict[str, Any]],
) -> None:
    primary, plans = fixture_pair
    primary["config"]["plan_capture_scope"] = "power"
    plans["queries"]["Q1#0:maintenance"] = plans["queries"]["Q1#0:power"]
    with pytest.raises(verifier.Refusal, match="outside the power phase"):
        verifier.check_plans(primary, plans)
    assert verifier._power_only_capture(primary, {"Q1#0": {}, "Q2": {}, "Q3#0:power:2": {}}) is True
