from __future__ import annotations

from types import SimpleNamespace

import pytest

from benchbox.core.publishing.admission import publish_admission
from benchbox.core.results import corpus_rule
from benchbox.core.results.schema import recorded_compliance_class
from benchbox.core.results.submit_classification import SubmitTerminalState, classify_loaded_result
from benchbox.utils.datagen_contract_registry import ENTRIES_FIELD, PURPOSE_QUERY_GENERATION, current_entries
from benchbox.utils.datagen_frozen_history import VERIFIED_QUERY_GENERATOR_VERSIONS
from tests.unit.core.results.test_public_admission_rule import _loaded

pytestmark = [pytest.mark.unit, pytest.mark.fast]

VERIFIED = sorted(VERIFIED_QUERY_GENERATOR_VERSIONS)[0]


def _generator(version: str | None) -> dict:
    generator = {"backend": "native", "name": "benchbox-datagen", "wrapped_queries": []}
    if version is not None:
        generator["version"] = version
    return generator


def _native_result(version: str | None) -> SimpleNamespace:
    result = _loaded(1.0)
    result.execution_metadata = {"run_config": {"query_generator": _generator(version)}}
    return result


def test_the_rule_pin_matches_the_verified_versions() -> None:
    assert corpus_rule.VERIFIED_QUERY_GENERATOR_VERSIONS == VERIFIED_QUERY_GENERATOR_VERSIONS


def _contract_generator(entries: dict[str, str] | None) -> dict:
    return {
        "backend": "native",
        "name": "benchbox-datagen",
        "version": "9.9.9",
        ENTRIES_FIELD: {PURPOSE_QUERY_GENERATION: entries},
        "wrapped_queries": [],
    }


@pytest.mark.parametrize("source", ["tpch", "tpcds"])
def test_a_bundle_recording_registry_query_cases_is_verified_whatever_its_version(source: str) -> None:
    generator = _contract_generator(current_entries(source, PURPOSE_QUERY_GENERATION))

    assert not corpus_rule.unverified_native_query_generator_used(generator)


def test_a_bundle_recording_unknown_query_cases_is_unverified_even_with_a_frozen_version() -> None:
    entries = dict(current_entries("tpch", PURPOSE_QUERY_GENERATION))
    entries[next(iter(entries))] = "0" * 64
    generator = {**_contract_generator(entries), "version": VERIFIED}

    assert corpus_rule.unverified_native_query_generator_used(generator)


@pytest.mark.parametrize("version", ["0.2.0", "", None])
def test_unverified_native_generator_is_held_and_refused_publicly(version: str | None) -> None:
    result = _native_result(version)

    assert classify_loaded_result(result) is SubmitTerminalState.unofficial
    assert not publish_admission(result, "community").allowed


@pytest.mark.parametrize("version", sorted(VERIFIED_QUERY_GENERATOR_VERSIONS))
def test_verified_native_generator_stays_ranked_and_publishable(version: str) -> None:
    result = _native_result(version)

    assert classify_loaded_result(result) is SubmitTerminalState.submittable
    assert publish_admission(result, "community").allowed


@pytest.mark.parametrize(("version", "unverified"), [(VERIFIED, False), ("9.9.9", True), (None, True)])
def test_facts_carry_the_recorded_generator_version(version: str | None, unverified: bool) -> None:
    facts = corpus_rule.facts_from_result(
        {
            "benchmark": {"id": "tpch", "scale_factor": 1.0},
            "config": {"query_generator": _generator(version)},
            "phases": {},
            "queries": [],
        }
    )
    assert facts.unverified_native_query_generator is unverified


@pytest.mark.parametrize(
    ("unverified", "held"), [(False, None), (True, corpus_rule.HELD_UNVERIFIED_NATIVE_QUERY_GENERATOR)]
)
def test_only_unverified_facts_are_held_and_refused(unverified: bool, held: str | None) -> None:
    facts = corpus_rule.Facts(
        benchmark="tpch",
        scale_factor=1.0,
        phases=frozenset({"power"}),
        unverified_native_query_generator=unverified,
    )
    assert corpus_rule.derive_outcome(facts).held_reason == held
    assert corpus_rule.public_refusal_for_facts(facts) == held


def test_legacy_query_generator_is_never_held() -> None:
    assert not corpus_rule.unverified_native_query_generator_used({"backend": "legacy"})
    assert not corpus_rule.unverified_native_query_generator_used(None)


def test_unverified_generator_is_recorded_nonstandard() -> None:
    facts = corpus_rule.Facts(
        benchmark="tpch", scale_factor=1.0, phases=frozenset({"power"}), unverified_native_query_generator=True
    )
    recorded = recorded_compliance_class(
        corpus_rule.derive_outcome(facts), facts, requested_class="official", validation_status="PASSED"
    )
    assert recorded == "unofficial_nonstandard"


def _bundle_errors(version: str, **flags: object) -> list[str]:
    from benchbox.validation.bundle import ValidationResult, _validate_compliance_section
    from tests.unit.scripts.test_corpus_nonstandard_scale import _submission_bundle

    payload = _submission_bundle("tpch", 1.0)
    payload["config"] = {"query_generator": _generator(version)}
    vr = ValidationResult("test")
    _validate_compliance_section(payload, vr, **flags)
    return vr.errors


def test_bundle_validator_refuses_an_unverified_generator_for_public_submission() -> None:
    assert any("unverified benchbox-datagen" in error for error in _bundle_errors("9.9.9"))
    assert not _bundle_errors("9.9.9", internal_source=True)


def test_bundle_validator_refuses_official_class_with_an_unverified_generator() -> None:
    from benchbox.validation.bundle import ValidationResult, _validate_compliance_section
    from tests.unit.scripts.test_corpus_nonstandard_scale import _submission_bundle

    payload = _submission_bundle("tpch", 1.0, compliance_class="official")
    payload["config"] = {"query_generator": _generator("9.9.9")}
    vr = ValidationResult("test")
    _validate_compliance_section(payload, vr, internal_source=True)
    assert any("not valid with an unverified benchbox-datagen" in error for error in vr.errors)


def test_bundle_validator_accepts_the_verified_generator() -> None:
    assert not any("unverified benchbox-datagen" in error for error in _bundle_errors(VERIFIED))
