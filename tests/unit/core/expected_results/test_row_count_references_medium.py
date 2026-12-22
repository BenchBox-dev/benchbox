from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchbox.core.expected_results import row_count_references as references
from benchbox.core.expected_results.registry import LoadOutcome, get_registry
from benchbox.core.validation.query_validation import QueryValidator
from benchbox.core.validation.stream_checks import QueryGeneration, query_generation_context

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.fixture(autouse=True)
def _fresh_registry():
    get_registry().clear_cache()
    yield
    get_registry().clear_cache()


@pytest.mark.parametrize("scale", [0.01, 0.1])
def test_fresh_obt_generation_qualifies_for_row_count_validation(tmp_path: Path, scale: float) -> None:
    from benchbox.core.expected_results.query_generation import current_query_generation_hash
    from benchbox.core.tpcds_obt.benchmark import TPCDSOBTBenchmark

    benchmark = TPCDSOBTBenchmark(scale_factor=scale, output_dir=tmp_path)
    benchmark.generate_data()
    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_bytes())
    reference = references.load_row_count_reference("tpcds_obt", scale)
    assert not reference.inapplicable_reason(
        manifest["data_generation_identity_hash"], current_query_generation_hash("tpcds_obt")
    )


@pytest.mark.parametrize("scale", [0.01, 0.1, 1.0])
def test_obt_counts_are_bound_to_their_own_layout_and_parameters(scale: float) -> None:
    from benchbox.core.validation.stream_checks import run_data_stamp_context, run_query_backend_context
    from benchbox.utils.datagen_backend import BoundDatagenBackend

    reference = references.load_row_count_reference("tpcds_obt", scale)
    stamp = reference.provenance["generator"]["data_stamp"]["data_generation_identity_hash"]
    native_version = reference.provenance["generator"]["query_generation"]["native_generator_version"]
    assert reference.data_stamp == stamp
    assert reference.inapplicable_reason(None, reference.query_generation_hash)
    assert reference.inapplicable_reason(stamp, "different-generator")
    validator = QueryValidator()
    registry = get_registry()
    for query_id, count in reference.streams[0].row_counts.items():
        expected, outcome = registry.get_expected_result_detailed("tpcds_obt", query_id, scale)
        assert outcome is LoadOutcome.HIT and expected.expected_row_count == count
    with run_data_stamp_context(stamp):
        missing_backend = validator.validate_query_result("tpcds_obt", "14a", 0, scale_factor=scale)
        assert missing_backend.warning_message and missing_backend.warning_message.startswith("reference data differs")
        with (
            run_query_backend_context(BoundDatagenBackend("native", native_version)),
            pytest.MonkeyPatch.context() as patch,
        ):
            patch.setattr(
                "benchbox.core.validation.stream_checks.unverified_native_query_generator",
                lambda: "installed output contract differs",
            )
            wrong_contract = validator.validate_query_result("tpcds_obt", "14a", 0, scale_factor=scale)
        assert wrong_contract.warning_message and wrong_contract.warning_message.startswith("reference data differs")
        with run_query_backend_context(BoundDatagenBackend("native", native_version)):
            for stream in reference.streams.values():
                with query_generation_context(QueryGeneration(seed=stream.seed)):
                    for query_id, count in stream.row_counts.items():
                        passed = validator.validate_query_result("tpcds_obt", query_id, count, scale_factor=scale)
                        failed = validator.validate_query_result("tpcds_obt", query_id, count + 1, scale_factor=scale)
                        assert passed.is_valid and passed.check == "exact" and passed.expected_row_count == count
                        assert not failed.is_valid
                        if failed.check == "structural":
                            assert failed.bound and failed.actual_row_count == count + 1
                        else:
                            assert failed.check == "exact" and failed.expected_row_count == count
    with (
        run_data_stamp_context("0" * 64),
        run_query_backend_context(BoundDatagenBackend("native", native_version)),
    ):
        skipped = validator.validate_query_result("tpcds_obt", "14a", 0, scale_factor=scale)
    assert skipped.warning_message.startswith("reference data differs")


def test_obt_reference_scales_follow_the_shared_loader() -> None:
    from benchbox.core.expected_results import has_row_count_reference
    from benchbox.core.results import corpus_rule

    for scale in (0.01, 0.1, 0.5, 1.0, 3.0, 10.0, 100.0):
        assert corpus_rule.row_count_reference_exists("tpcds_obt", scale) == has_row_count_reference("tpcds_obt", scale)
