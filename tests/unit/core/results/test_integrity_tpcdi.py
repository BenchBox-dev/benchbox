from __future__ import annotations

import pytest

from benchbox.core.results import corpus_rule
from benchbox.core.results.integrity_validator import CheckStatus, ResultIntegrityValidator
from tests.fixtures.tpcdi_result import close_tpcdi_status, complete_payload

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcdi]


def _evidence_failures(payload: dict) -> list:
    report = ResultIntegrityValidator().validate(payload)
    return [check for check in report.checks if check.name == "tpcdi_evidence" and check.status == CheckStatus.FAIL]


def test_a_complete_bundle_fails_the_integrity_check_while_tpcdi_is_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    close_tpcdi_status(monkeypatch)

    failures = _evidence_failures(complete_payload())

    assert [check.message for check in failures] == [corpus_rule.TPCDI_BUNDLE_REFUSAL]


def test_a_complete_bundle_passes_the_evidence_check_while_tpcdi_is_open() -> None:
    assert _evidence_failures(complete_payload()) == []


def test_a_tpcdi_bundle_has_no_warning_for_its_untimed_load_phase() -> None:
    payload = complete_payload()
    payload["phases"]["data_loading"] = {"status": "SUCCESS", "duration_ms": 0}

    report = ResultIntegrityValidator().validate(payload)

    assert [check.status for check in report.checks if check.name == "load_time_nonzero"] == [CheckStatus.PASS]


def test_a_bundle_identified_only_by_name_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    close_tpcdi_status(monkeypatch)
    payload = complete_payload()
    payload["benchmark"]["id"] = "custom"
    payload["benchmark"]["name"] = "TPC-DI"

    assert [check.message for check in _evidence_failures(payload)][-1] == corpus_rule.TPCDI_BUNDLE_REFUSAL


def test_an_incomplete_bundle_reports_its_problems() -> None:
    payload = complete_payload()
    del payload["benchmark"]["tpcdi"]["visibility"]

    assert _evidence_failures(payload)


def _row_count_check(payload: dict) -> object:
    report = ResultIntegrityValidator().validate(payload)
    return next(check for check in report.checks if check.name == "sf1_row_counts")


@pytest.mark.parametrize(("benchmark_id", "scale"), [("tpcdi", 3), ("tpcdi", 5), ("TPC-DI", 3)])
def test_measured_reference_counts_are_checked_at_scale_three_and_five(benchmark_id: str, scale: int) -> None:
    from benchbox.core.tpcdi.reference_counts import REFERENCE_ROW_COUNTS

    payload = complete_payload(scale)
    payload["benchmark"]["id"] = benchmark_id
    payload["tables"] = {name: {"rows": rows} for name, rows in REFERENCE_ROW_COUNTS[scale].items()}

    assert _row_count_check(payload).status == CheckStatus.PASS

    payload["tables"]["DimTrade"] = {"rows": REFERENCE_ROW_COUNTS[scale]["DimTrade"] * 2}

    assert _row_count_check(payload).status == CheckStatus.FAIL
