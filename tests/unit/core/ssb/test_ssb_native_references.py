from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from benchbox.core.dataframe.query_validation import validate_dataframe_query_results
from benchbox.core.expected_results import register_all_providers
from benchbox.core.expected_results.registry import LoadOutcome, get_registry
from benchbox.core.expected_results.row_count_references import (
    NATIVE_REFERENCE_BACKEND,
    QUERY_IDS,
    load_row_count_reference,
    reference_path,
    reference_scales,
)
from benchbox.core.expected_results.ssb_results import ssb_expected_row_counts
from benchbox.core.validation.query_validation import QueryValidator
from benchbox.core.validation.stream_checks import run_query_backend_context
from benchbox.utils.datagen_backend import BoundDatagenBackend
from benchbox.utils.datagen_contract_registry import ENTRIES_FIELD, PURPOSE_REFERENCE, entries_current

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]

SCALES = (0.01, 0.1, 1.0, 10.0)
NATIVE = BoundDatagenBackend("native", "0.1.0")


def test_native_and_legacy_references_cover_the_same_scales() -> None:
    assert reference_scales("ssb", native=True) == SCALES
    assert reference_scales("ssb") == SCALES
    for scale in SCALES:
        assert reference_path("ssb", scale, native=True).name == f"ssb_native_row_counts_sf{scale:g}.json"


@pytest.mark.parametrize("scale", SCALES)
def test_native_reference_is_current_and_records_both_engines(scale: float) -> None:
    reference = load_row_count_reference("ssb", scale, native=True)
    assert reference.native
    assert set(reference.streams[0].row_counts) == set(QUERY_IDS["ssb"])
    assert reference.provenance["engines"].keys() == {"duckdb", "datafusion"}
    agreement = reference.provenance["agreement"]
    assert agreement["result"] == "identical"
    assert set(agreement["result_digests"]) == set(QUERY_IDS["ssb"])
    stamp = reference.provenance["generator"]["data_stamp"]
    assert stamp["generator_backend"] == NATIVE_REFERENCE_BACKEND
    assert stamp["benchmark_datagen_version"] == 2
    assert entries_current("ssb", PURPOSE_REFERENCE, stamp[ENTRIES_FIELD][PURPOSE_REFERENCE])


@pytest.mark.parametrize("scale", SCALES)
def test_legacy_reference_is_not_the_native_reference(scale: float) -> None:
    legacy = load_row_count_reference("ssb", scale)
    assert not legacy.native
    assert "generator_backend" not in legacy.provenance["generator"]["data_stamp"]
    assert ssb_expected_row_counts(scale) == dict(legacy.streams[0].row_counts)
    assert ssb_expected_row_counts(scale, native=True) == dict(
        load_row_count_reference("ssb", scale, native=True).streams[0].row_counts
    )


def test_a_native_reference_file_cannot_stand_in_for_a_legacy_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from benchbox.core.expected_results import row_count_references as module

    shutil.copy(reference_path("ssb", 0.01, native=True), tmp_path / "ssb_row_counts_sf0.01.json")
    monkeypatch.setattr(module, "REFERENCE_DIR", tmp_path)
    with pytest.raises(ValueError, match="must describe"):
        load_row_count_reference("ssb", 0.01)


def test_validator_selects_native_references_only_for_a_native_run() -> None:
    register_all_providers()
    validator = QueryValidator()
    legacy_counts = ssb_expected_row_counts(0.1)
    native_counts = ssb_expected_row_counts(0.1, native=True)
    assert legacy_counts != native_counts
    query = next(query for query in QUERY_IDS["ssb"] if legacy_counts[query] != native_counts[query])

    default = validator.validate_query_result("ssb", f"Q{query}", legacy_counts[query], 0.1)
    assert default.is_valid and default.expected_row_count == legacy_counts[query]
    with run_query_backend_context(NATIVE):
        native = validator.validate_query_result("ssb", f"Q{query}", native_counts[query], 0.1)
        assert native.is_valid and native.expected_row_count == native_counts[query]
        legacy_count_on_native = validator.validate_query_result("ssb", f"Q{query}", legacy_counts[query], 0.1)
        assert not legacy_count_on_native.is_valid
    registry = get_registry()
    assert registry.get_expected_result_detailed("ssb_native", query, 0.1)[1] is LoadOutcome.HIT


def test_dataframe_validation_uses_native_reference_for_a_native_run() -> None:
    native_counts = ssb_expected_row_counts(0.1, native=True)
    rows = [
        {"query_id": f"Q{query}", "status": "SUCCESS", "rows_returned": count, "run_type": "measurement"}
        for query, count in native_counts.items()
    ]
    with run_query_backend_context(NATIVE):
        summary = validate_dataframe_query_results(rows, benchmark_name="ssb", scale_factor=0.1)
    assert summary.status == "PASSED"
    assert summary.details["failed"] == 0
    assert summary.details["passed"] == len(native_counts)
