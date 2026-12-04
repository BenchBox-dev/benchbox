from __future__ import annotations

import pytest

import benchbox.validation.bundle as bundle_module
from benchbox.core.results import corpus_score
from benchbox.validation.bundle import ValidationResult
from tests.unit.core.results.tpch_two_run_fixture import STREAMS, two_run_bundle
from tests.unit.scripts.explorer_pipeline.conftest import combined_bundle

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_a_well_formed_two_run_bundle_has_no_stream_or_combined_defects() -> None:
    data = two_run_bundle()

    assert bundle_module.throughput_stream_defects(data) == []
    assert bundle_module.combined_evidence_defects(data) == []


def test_power_test_2_without_throughput_test_2_is_refused() -> None:
    data = two_run_bundle()
    del data["phases"]["throughput_test_2"]

    assert any("must be recorded together" in defect for defect in bundle_module.throughput_stream_defects(data))


def test_throughput_test_2_without_power_test_2_is_refused() -> None:
    data = two_run_bundle()
    del data["phases"]["power_test_2"]

    assert any("must be recorded together" in defect for defect in bundle_module.throughput_stream_defects(data))


def test_second_run_streams_must_continue_after_the_first_run() -> None:
    data = two_run_bundle()
    for stream in data["phases"]["throughput_test_2"]["stream_results"]:
        stream["stream_id"] -= STREAMS

    assert any("contiguous" in defect for defect in bundle_module.throughput_stream_defects(data))


def test_second_run_must_run_the_same_stream_count() -> None:
    data = two_run_bundle()
    data["phases"]["throughput_test_2"]["stream_results"].pop()

    assert any("streams but throughput_test ran" in defect for defect in bundle_module.throughput_stream_defects(data))


def test_second_run_refresh_sets_must_follow_the_first_run() -> None:
    data = two_run_bundle()
    data["phases"]["power_test_2"]["refresh_first_set"] = 1

    assert any("refresh sets that follow" in defect for defect in bundle_module.throughput_stream_defects(data))


def test_an_unclean_second_run_fails_the_combined_evidence() -> None:
    data = two_run_bundle()
    data["phases"]["throughput_test_2"]["refresh_stream"]["pairs"][0]["status"] = "FAILED"

    assert bundle_module.COMBINED_REFRESH_NOT_CLEAN in bundle_module.combined_evidence_defects(data)

    data = two_run_bundle()
    data["phases"]["throughput_test_2"]["stream_results"][0]["success"] = False
    assert bundle_module.COMBINED_THROUGHPUT_NOT_CLEAN in bundle_module.combined_evidence_defects(data)


def test_a_one_run_bundle_needs_no_second_run() -> None:
    data = combined_bundle(benchmark="tpch")

    assert bundle_module.combined_evidence_defects(data) == []
    assert bundle_module.throughput_stream_defects(data) == []


@pytest.mark.parametrize(
    ("compliance_class", "policy", "refused"),
    [
        ("official", "spec-sequence", True),
        ("official", "fixed-stream-0", False),
        ("unofficial_nonstandard", "spec-sequence", False),
    ],
)
def test_only_an_official_spec_sequence_result_must_record_the_second_run(
    compliance_class: str, policy: str, refused: bool
) -> None:
    data = combined_bundle(benchmark="tpch")
    data["benchmark"]["compliance_class"] = compliance_class
    data["benchmark"]["power_stream_policy"] = policy

    defects = bundle_module.throughput_stream_defects(data)

    assert any("must record phases.power_test_2" in defect for defect in defects) is refused


def test_the_two_run_fields_are_refused_below_schema_2_9() -> None:
    data = two_run_bundle()
    data["version"] = data["result_schema_version"] = "2.8"
    vr = ValidationResult("test")
    bundle_module._validate_capture_and_vendor_fields(data, "2.8", vr)

    assert any("requires schema version 2.9" in error for error in vr.errors)

    data["version"] = data["result_schema_version"] = "2.9"
    vr = ValidationResult("test")
    bundle_module._validate_capture_and_vendor_fields(data, "2.9", vr)
    assert not any("2.9" in error for error in vr.errors)


def test_the_composite_needs_the_second_run_sequence_the_validator_enforces() -> None:
    data = two_run_bundle()

    assert corpus_score.qphh_run_sequence_problems(data["phases"]) == []
