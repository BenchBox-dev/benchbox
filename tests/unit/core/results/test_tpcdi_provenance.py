from __future__ import annotations

from typing import Any

import pytest

from benchbox.core.results.corpus_rule import tpcdi_evidence_problems
from benchbox.core.tpcdi.platform_profile import profile_for
from tests.fixtures.tpcdi_result import complete_payload

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcdi]


def _defect(batch: int, attribute: str, clause: str) -> dict[str, Any]:
    return {
        "data_set": "DimCustomer",
        "batch": batch,
        "attribute": attribute,
        "clause": clause,
        "digen_value": 4,
        "recount_value": 2,
    }


def test_approved_applied_corrections_match_recounted_defects_regardless_of_order() -> None:
    payload = complete_payload()
    defects = [_defect(1, "C_TIER_INV", "4.5.4.4"), _defect(3, "C_DOB_TY", "4.6.4.5")]
    payload["benchmark"]["tpcdi"]["answer_key"] = {
        "defects": defects,
        "corrections": [dict(row, applied=True) for row in reversed(defects)],
    }
    assert tpcdi_evidence_problems(payload) == ()


@pytest.mark.parametrize(
    ("field", "value"),
    [("data_set", "DimTrade"), ("batch", 0), ("attribute", "C_UNKNOWN"), ("clause", "4.6.4.4"), ("recount_value", 4)],
)
def test_matching_rows_cannot_change_an_unapproved_target_or_report_a_noop(field: str, value: Any) -> None:
    payload = complete_payload()
    row = _defect(1, "C_TIER_INV", "4.5.4.4")
    row[field] = value
    payload["benchmark"]["tpcdi"]["answer_key"] = {"defects": [row], "corrections": [dict(row, applied=True)]}
    assert any("answer-key" in problem for problem in tpcdi_evidence_problems(payload))


@pytest.mark.parametrize("change", ["add", "omit", "duplicate", "mismatch", "unapplied"])
def test_corrections_must_match_each_defect_exactly_once(change: str) -> None:
    payload = complete_payload()
    defect = _defect(1, "C_TIER_INV", "4.5.4.4")
    correction = dict(defect, applied=True)
    defects, corrections = [defect], [correction]
    if change == "add":
        defects.clear()
    elif change == "omit":
        corrections.clear()
    elif change == "duplicate":
        defects.append(dict(defect))
        corrections.append(dict(correction))
    elif change == "mismatch":
        correction["digen_value"] += 1
    else:
        correction["applied"] = False
    payload["benchmark"]["tpcdi"]["answer_key"] = {"defects": defects, "corrections": corrections}
    assert any("answer-key" in problem for problem in tpcdi_evidence_problems(payload))


@pytest.mark.parametrize(
    ("field", "value"),
    [("base", "other-etl@1234567"), ("canonical_dialect", "sqlite"), ("sql_sha256", "f" * 64), ("departures_kept", [])],
)
def test_etl_profile_rejects_plausible_but_foreign_provenance(field: str, value: Any) -> None:
    payload = complete_payload()
    payload["benchmark"]["tpcdi"]["etl"][field] = value
    assert any("ETL provenance" in problem for problem in tpcdi_evidence_problems(payload))


@pytest.mark.parametrize("strategy", ["ingest", "xml", "apply", "boolean"])
def test_etl_profile_rejects_a_substituted_strategy(strategy: str) -> None:
    payload = complete_payload()
    payload["benchmark"]["tpcdi"]["etl"]["strategies"][strategy] = "alternate"
    assert any("ETL provenance" in problem for problem in tpcdi_evidence_problems(payload))


def _datafusion_payload(strategies: dict[str, str]) -> dict[str, Any]:
    payload = complete_payload()
    payload["platform"]["name"] = "DataFusion"
    payload["benchmark"]["tpcdi"]["etl"]["strategies"] = strategies
    return payload


def test_a_result_is_checked_against_the_strategies_of_its_own_platform() -> None:
    own = profile_for("datafusion").strategy_labels()
    assert not any("ETL provenance" in problem for problem in tpcdi_evidence_problems(_datafusion_payload(own)))


def test_a_result_claiming_another_platforms_strategies_is_rejected() -> None:
    claimed = profile_for("duckdb").strategy_labels()
    assert any("ETL provenance" in problem for problem in tpcdi_evidence_problems(_datafusion_payload(claimed)))


def test_a_result_from_a_platform_without_shipped_strategies_is_rejected() -> None:
    payload = complete_payload()
    payload["platform"]["name"] = "SomeOtherEngine"
    assert any("ETL provenance" in problem for problem in tpcdi_evidence_problems(payload))
