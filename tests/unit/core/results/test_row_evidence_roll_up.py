from __future__ import annotations

import random

import pytest

from benchbox.core.results.builder import BenchmarkInfoInput, ResultBuilder
from benchbox.core.results.platform_info import PlatformInfoInput
from benchbox.core.results.query_normalizer import normalize_query_result
from benchbox.core.results.query_status import (
    has_failed_query_validation,
    maintenance_row_count_validation,
    row_counts_checked,
    row_evidence_roll_up,
)
from benchbox.core.results.schema import build_result_payload
from benchbox.validation.bundle import ValidationResult, _validate_execution_consistency

pytestmark = [pytest.mark.unit, pytest.mark.fast]

ROW_KINDS = ("PASSED", "SKIPPED_DOCUMENTED", "SKIPPED_UNDOCUMENTED", "UNVALIDATED", "FAILED", "MISSING")
RUN_TYPES = ("measurement", "warmup")


def _query(index: int, kind: str, run_type: str, test_type: str = "power") -> dict:
    evidence: dict = {"expected": 4 if kind == "PASSED" else None, "actual": 4}
    if kind == "PASSED":
        evidence["status"] = "PASSED"
    elif kind == "SKIPPED_DOCUMENTED":
        evidence.update(status="SKIPPED", warning="data refreshed: base-data answers do not apply")
    elif kind == "SKIPPED_UNDOCUMENTED":
        evidence["status"] = "SKIPPED"
    elif kind == "UNVALIDATED":
        evidence["status"] = "UNVALIDATED"
    elif kind != "MISSING":
        evidence.update(status="FAILED", expected=7)
    return {
        "query_id": str(index),
        "status": "SUCCESS",
        "run_type": run_type,
        "test_type": test_type,
        "iteration": 0 if run_type == "warmup" else 1,
        "execution_time_seconds": 0.5,
        "rows_returned": 4,
        **({"row_count_validation": evidence} if kind != "MISSING" else {}),
    }


def _mixes(count: int) -> list[list[tuple[str, str]]]:
    rng = random.Random(20261125)
    return [[(rng.choice(ROW_KINDS), rng.choice(RUN_TYPES)) for _ in range(rng.randint(1, 6))] for _ in range(count)]


def _write(mix: list[tuple[str, str] | tuple[str, str, str]], scale_factor: float):
    builder = ResultBuilder(
        benchmark=BenchmarkInfoInput(name="TPC-H", scale_factor=scale_factor),
        platform=PlatformInfoInput(name="duckdb", platform_version="1.3.2"),
    )
    builder.set_system_profile({"cpu_model": "Test CPU", "cpu_vendor": "Test vendor"})
    builder.add_query_results([normalize_query_result(_query(index, *row)) for index, row in enumerate(mix, 1)])
    return builder.build()


def _accepts(payload: dict, claim: str) -> bool:
    claimed = {**payload, "summary": {**payload["summary"], "validation": claim}}
    validation = ValidationResult("test")
    _validate_execution_consistency(claimed, validation)
    return not validation.errors


@pytest.mark.parametrize("scale_factor", [1.0, 10.0])
def test_validator_accepts_exactly_what_the_writer_records_as_passed_or_no_reference(scale_factor):
    outcomes = set()
    for mix in _mixes(400):
        result = _write(mix, scale_factor)
        payload = build_result_payload(result)
        recorded = payload["summary"]["validation"]
        outcomes.add(recorded)
        for claim in ("passed", "no_reference"):
            assert _accepts(payload, claim) is (recorded == claim), (mix, recorded, claim)
    assert {"passed", "failed"} <= outcomes or {"no_reference", "failed"} <= outcomes


def test_missing_measurement_evidence_prevents_a_pass_in_the_writer_and_validator():
    payload = build_result_payload(_write([("PASSED", "measurement"), ("MISSING", "measurement")], 1.0))

    assert payload["summary"]["validation"] == "not_validated"
    assert not _accepts(payload, "passed")


def test_a_warmup_without_evidence_does_not_invalidate_checked_measurements():
    payload = build_result_payload(_write([("PASSED", "measurement"), ("MISSING", "warmup")], 1.0))

    assert payload["summary"]["validation"] == "passed"
    assert _accepts(payload, "passed")


def test_maintenance_rows_do_not_require_counts_but_failed_evidence_still_refuses_the_run():
    def payload_with_maintenance(kind: str) -> dict:
        return build_result_payload(_write([("PASSED", "measurement"), (kind, "measurement", "maintenance")], 1.0))

    missing = payload_with_maintenance("MISSING")
    assert missing["summary"]["validation"] == "passed"
    assert _accepts(missing, "passed")

    failed = payload_with_maintenance("FAILED")
    assert failed["summary"]["validation"] == "failed"
    assert not _accepts(failed, "passed")


def test_failed_evidence_on_a_metadata_row_cannot_be_hidden_from_validation():
    payload = build_result_payload(_write([("PASSED", "measurement"), ("FAILED", "metadata")], 1.0))

    assert payload["summary"]["validation"] == "failed"
    assert has_failed_query_validation(payload["queries"])
    assert not _accepts(payload, "passed")


@pytest.mark.parametrize("reference_exists", [False, True])
def test_an_empty_run_is_not_validated_at_any_scale(reference_exists):
    assert row_evidence_roll_up([], reference_exists=reference_exists)[0] == "NOT_VALIDATED"


@pytest.mark.parametrize("scale_factor", [1.0, 10.0])
def test_roll_up_judges_warmup_and_measurement_rows_alike_for_failures(scale_factor):
    rows = [_query(1, "PASSED", "measurement"), _query(2, "FAILED", "warmup")]

    status, _ = row_evidence_roll_up(rows, reference_exists=scale_factor == 1.0)

    assert status == "FAILED"


def test_passed_needs_a_measurement_row_and_a_warmup_pass_does_not_count():
    rows = [_query(1, "PASSED", "warmup"), _query(2, "SKIPPED_DOCUMENTED", "measurement")]

    assert row_evidence_roll_up(rows, reference_exists=True)[0] == "NOT_VALIDATED"
    assert row_evidence_roll_up(rows, reference_exists=False)[0] == "NO_REFERENCE"
    assert not row_counts_checked(rows)


def test_undocumented_skip_blocks_passed_on_warmup_rows_too():
    rows = [_query(1, "PASSED", "measurement"), _query(2, "SKIPPED_UNDOCUMENTED", "warmup")]

    assert row_evidence_roll_up(rows, reference_exists=True)[0] == "NOT_VALIDATED"


def test_failed_queries_without_failed_evidence_keep_partial():
    rows = [_query(1, "PASSED", "measurement")]

    assert row_evidence_roll_up(rows, reference_exists=True, failed_queries=1)[0] == "PARTIAL"


def _maintenance_row(function: str, rows: int) -> dict:
    return {
        "query_id": function,
        "status": "SUCCESS",
        "run_type": "measurement",
        "iteration": 1,
        "execution_time_seconds": 0.5,
        "rows_returned": rows,
        "test_type": "maintenance",
        "row_count_validation": maintenance_row_count_validation(rows),
    }


def test_maintenance_rows_with_their_not_applicable_record_keep_the_run_passed():
    builder = ResultBuilder(
        benchmark=BenchmarkInfoInput(name="TPC-DS", scale_factor=1.0),
        platform=PlatformInfoInput(name="duckdb", platform_version="1.3.2"),
    )
    builder.set_system_profile({"cpu_model": "Test CPU", "cpu_vendor": "Test vendor"})
    rows = [_query(1, "PASSED", "measurement"), _maintenance_row("DF_SS", 157), _maintenance_row("LF_SS", 144)]
    builder.add_query_results([normalize_query_result(row) for row in rows])
    payload = build_result_payload(builder.build())

    assert payload["summary"]["validation"] == "passed"
    assert _accepts(payload, "passed")


def _maintenance(operation: str, status: str = "SUCCESS") -> dict:
    return {
        "query_id": operation,
        "status": status,
        "execution_time_seconds": 0.1,
        "rows_returned": 10,
        "test_type": "maintenance",
    }


def test_evidence_free_maintenance_rows_do_not_block_a_pass():
    rows = [_query(1, "PASSED", "measurement"), _maintenance("RF1"), _maintenance("RF2")]

    assert row_counts_checked(rows)
    assert row_evidence_roll_up(rows, reference_exists=True)[0] == "PASSED"


def test_a_tpch_shaped_bundle_with_maintenance_rows_records_passed():
    queries = [normalize_query_result(_query(index, "PASSED", "measurement")) for index in range(1, 4)]
    queries += [normalize_query_result(_maintenance(operation)) for operation in ("INSERT", "DELETE")]
    builder = ResultBuilder(
        benchmark=BenchmarkInfoInput(name="TPC-H", scale_factor=1.0),
        platform=PlatformInfoInput(name="duckdb", platform_version="1.3.2"),
    )
    builder.set_system_profile({"cpu_model": "Test CPU", "cpu_vendor": "Test vendor"})
    builder.add_query_results(queries)

    payload = build_result_payload(builder.build())

    assert payload["summary"]["validation"] == "passed"


@pytest.mark.parametrize(("test_type", "expected"), [("maintenance", "PASSED"), ("power", "NOT_VALIDATED")])
def test_the_not_applicable_reason_documents_a_skip_only_on_a_maintenance_row(test_type, expected):
    skipped = {
        **_query(2, "PASSED", "measurement", test_type),
        "row_count_validation": maintenance_row_count_validation(4),
    }
    rows = [_query(1, "PASSED", "measurement"), skipped]

    assert row_evidence_roll_up(rows, reference_exists=True)[0] == expected


def test_a_failed_maintenance_row_still_fails_the_roll_up():
    rows = [_query(1, "PASSED", "measurement"), _maintenance("RF1", "FAILED")]

    assert row_evidence_roll_up(rows, reference_exists=True, failed_queries=1)[0] == "PARTIAL"
