from __future__ import annotations

import pytest

from benchbox.core.results import corpus_rule
from benchbox.core.results.integrity_validator import CheckStatus, ResultIntegrityValidator
from tests.fixtures.tpcdi_result import complete_payload, open_tpcdi_status

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]


def _evidence_failures(payload: dict) -> list:
    report = ResultIntegrityValidator().validate(payload)
    return [check for check in report.checks if check.name == "tpcdi_evidence" and check.status == CheckStatus.FAIL]


def test_a_complete_bundle_fails_the_integrity_check_while_tpcdi_is_closed() -> None:
    failures = _evidence_failures(complete_payload())

    assert [check.message for check in failures] == [corpus_rule.TPCDI_BUNDLE_REFUSAL]


def test_a_complete_bundle_passes_the_evidence_check_once_tpcdi_is_open(monkeypatch: pytest.MonkeyPatch) -> None:
    open_tpcdi_status(monkeypatch)

    assert _evidence_failures(complete_payload()) == []


def test_a_bundle_identified_only_by_name_is_caught() -> None:
    payload = complete_payload()
    payload["benchmark"]["id"] = "custom"
    payload["benchmark"]["name"] = "TPC-DI"

    assert [check.message for check in _evidence_failures(payload)][-1] == corpus_rule.TPCDI_BUNDLE_REFUSAL


def test_an_incomplete_bundle_reports_its_problems_even_when_open(monkeypatch: pytest.MonkeyPatch) -> None:
    open_tpcdi_status(monkeypatch)
    payload = complete_payload()
    del payload["benchmark"]["tpcdi"]["visibility"]

    assert _evidence_failures(payload)
