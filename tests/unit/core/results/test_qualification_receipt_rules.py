from __future__ import annotations

import copy
import json
from dataclasses import replace
from datetime import timedelta

import pytest
from jsonschema import Draft202012Validator

from benchbox.core.results import corpus_rule
from benchbox.core.results.bundle_json_schema import DEFAULT_OUTPUT
from benchbox.core.results.query_status import qualification_failed, row_evidence_roll_up
from benchbox.core.results.schema import SchemaV2ValidationError, SchemaV2Validator, build_result_payload
from benchbox.validation.bundle import (
    ValidationResult,
    _validate_compliance_section,
    _validate_execution_consistency,
    _validate_stream_checks_section,
)
from tests.fixtures.qualification_receipts import ENDED_AT, RUN_TIMESTAMP, make_receipt
from tests.fixtures.result_dict_fixtures import make_benchmark_results

pytestmark = [pytest.mark.unit, pytest.mark.fast]

FAILED_RECEIPT = make_receipt(verdicts={"3": "mismatch"})


def _payload(receipt: dict, timestamp=RUN_TIMESTAMP) -> dict:
    result = make_benchmark_results(
        benchmark_id="tpch",
        benchmark_name="TPC-H",
        execution_id="run-1",
        platform="PlatformA",
        scale_factor=1.0,
        timestamp=timestamp,
        validation_details={"qualification": receipt},
    )
    return build_result_payload(result)


def _errors(payload: dict, version: str = "2.8") -> list[str]:
    outcome = ValidationResult("test")
    _validate_stream_checks_section(payload, version, outcome)
    return outcome.errors


def test_the_writer_records_the_receipt_and_both_validators_accept_it() -> None:
    payload = _payload(make_receipt())

    SchemaV2Validator().validate(payload)
    Draft202012Validator(json.loads(DEFAULT_OUTPUT.read_text(encoding="utf-8"))).validate(payload)
    assert payload["validation"]["qualification"]["status"] == "passed"
    assert _errors(payload) == []


@pytest.mark.parametrize(
    "receipt",
    [
        pytest.param(make_receipt(run_id="another-run"), id="copied-from-another-result"),
        pytest.param(
            make_receipt(run_timestamp=RUN_TIMESTAMP + timedelta(days=2)), id="recorded-for-a-later-run-start"
        ),
        pytest.param(make_receipt(database_name="tpch_sf1"), id="database-is-not-the-qualification-database"),
        pytest.param(make_receipt(database_name="prequalification"), id="database-name-only-contains-the-word"),
        pytest.param(make_receipt(platform="Other"), id="recorded-on-another-platform"),
    ],
)
def test_the_validator_refuses_a_receipt_that_is_not_this_runs(receipt: dict) -> None:
    payload = _payload(receipt)

    assert _errors(payload)


@pytest.mark.parametrize(
    "receipt",
    [
        pytest.param(make_receipt(run_id="another-run"), id="another-run"),
        pytest.param(make_receipt("tpcds"), id="another-benchmark"),
        pytest.param(make_receipt(platform="Other"), id="another-platform"),
    ],
)
def test_the_writer_validator_refuses_a_receipt_that_belongs_to_another_result(receipt: dict) -> None:
    with pytest.raises(SchemaV2ValidationError):
        SchemaV2Validator().validate(_payload(receipt))


def test_an_mcp_export_renames_the_run_and_its_receipt_together(tmp_path) -> None:
    from benchbox.mcp.tools.benchmark import _export_and_build_payload

    result = make_benchmark_results(
        benchmark_id="tpch",
        benchmark_name="TPC-H",
        execution_id="run-1",
        platform="PlatformA",
        scale_factor=1.0,
        timestamp=RUN_TIMESTAMP,
        validation_details={"qualification": make_receipt()},
    )

    path, payload, error = _export_and_build_payload(result, "mcp_12345678", tmp_path, anonymize=False)

    assert error is None and path is not None
    assert payload["run"]["id"] == payload["validation"]["qualification"]["run"]["id"] == "mcp_12345678"


def test_the_validator_refuses_a_receipt_whose_qualification_ended_long_before_the_load_started() -> None:
    receipt = make_receipt()
    receipt["ended_at"] = (ENDED_AT - timedelta(hours=11)).isoformat()

    assert any("not recorded by this run" in error for error in _errors(_payload(receipt)))


def test_the_validator_accepts_a_result_stamped_more_than_an_hour_after_the_receipt() -> None:
    late = ENDED_AT + timedelta(hours=5)
    payload = _payload(make_receipt(run_timestamp=late), late)

    assert payload["validation"]["qualification"]["run"]["lead_seconds"] == 2.0
    assert _errors(payload) == []


def test_the_bundle_validator_refuses_a_failed_receipt_under_a_passed_summary() -> None:
    data = {
        "benchmark": {"id": "tpch", "scale_factor": 1.0},
        "summary": {"validation": "passed"},
        "queries": [],
        "validation": {"qualification": FAILED_RECEIPT},
    }
    outcome = ValidationResult("test")
    _validate_execution_consistency(data, outcome)

    assert any("qualification failed" in error for error in outcome.errors)


def test_the_json_schema_bounds_the_lead() -> None:
    schema = json.loads(DEFAULT_OUTPUT.read_text(encoding="utf-8"))
    payload = _payload(make_receipt())
    payload["validation"]["qualification"]["run"]["lead_seconds"] = 3601.0

    assert not Draft202012Validator(schema).is_valid(payload)


def test_a_receipt_requires_schema_2_8() -> None:
    assert any("2.8" in error for error in _errors(_payload(make_receipt()), version="2.7"))
    older = _payload(make_receipt())
    older["version"] = older["result_schema_version"] = "2.7"
    with pytest.raises(SchemaV2ValidationError, match="2.8"):
        SchemaV2Validator().validate(older)


def test_the_writer_refuses_a_malformed_receipt() -> None:
    payload = _payload(make_receipt())
    payload["validation"]["qualification"]["statements"] = []

    with pytest.raises(SchemaV2ValidationError, match="status does not follow"):
        SchemaV2Validator().validate(payload)


def _compliance_errors(version: str, validation: dict | None) -> list[str]:
    data = {
        "result_schema_version": version,
        "version": version,
        "benchmark": {"id": "tpch", "scale_factor": 1.0, "compliance_class": "official"},
        "summary": {"validation": "passed"},
    }
    if validation is not None:
        data["validation"] = validation
    outcome = ValidationResult("test")
    _validate_compliance_section(data, outcome)
    return outcome.errors


def test_official_needs_a_passing_receipt_from_schema_2_8() -> None:
    assert any("requires validation.qualification.status" in e for e in _compliance_errors("2.8", None))
    assert any(
        "requires validation.qualification.status" in e
        for e in _compliance_errors("2.8", {"qualification": FAILED_RECEIPT})
    )
    assert not any(
        "requires validation.qualification.status" in e
        for e in _compliance_errors("2.8", {"qualification": make_receipt()})
    )
    assert not any("requires validation.qualification.status" in e for e in _compliance_errors("2.7", None))


@pytest.mark.parametrize("version", ["2.12", "2.8.0", "3.0"])
def test_official_under_an_unknown_later_version_still_needs_a_passing_receipt(version: str) -> None:
    assert any("requires validation.qualification.status" in e for e in _compliance_errors(version, None))


def _facts(validation: dict | None) -> corpus_rule.Facts:
    data = {
        "benchmark": {"id": "tpch", "scale_factor": 1.0},
        "summary": {"validation": "passed"},
        "queries": [],
    }
    if validation is not None:
        data["validation"] = validation
    return replace(corpus_rule.facts_from_result(data), phases=frozenset({"power", "throughput", "refresh"}), streams=2)


def test_a_failed_receipt_is_a_validation_failure_on_the_public_and_maintainer_paths() -> None:
    facts = _facts({"qualification": FAILED_RECEIPT})

    assert facts.validation_failed
    assert corpus_rule.public_refusal_for_facts(facts) == corpus_rule.HELD_FAILED_VALIDATION
    assert not corpus_rule.derive_outcome(facts).maintainer_admission


@pytest.mark.parametrize("validation", [None, {}, {"qualification": make_receipt()}])
def test_a_missing_or_passing_receipt_changes_no_outcome(validation: dict | None) -> None:
    facts = _facts(validation)

    assert not facts.validation_failed
    assert corpus_rule.public_refusal_for_facts(facts) is None
    assert corpus_rule.derive_outcome(facts) == corpus_rule.derive_outcome(_facts(None))


def test_the_roll_up_treats_any_receipt_status_other_than_passed_as_failed() -> None:
    rows = [
        {
            "run_type": "measurement",
            "row_count_validation": {"status": "PASSED", "expected": 1, "actual": 1},
        }
    ]

    for status in ("failed", "error", "unexpected"):
        assert row_evidence_roll_up(rows, reference_exists=True, validation={"qualification": {"status": status}}) == (
            "FAILED",
            f"qualification {status}",
        )
    assert (
        row_evidence_roll_up(rows, reference_exists=True, validation={"qualification": {"status": "passed"}})[0]
        == "PASSED"
    )
    assert row_evidence_roll_up(rows, reference_exists=True)[0] == "PASSED"
    assert not qualification_failed(None)
    assert not qualification_failed({"qualification": {"status": "passed"}})
    assert qualification_failed(copy.deepcopy({"qualification": FAILED_RECEIPT}))
