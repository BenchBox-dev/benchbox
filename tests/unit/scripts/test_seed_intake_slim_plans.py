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
