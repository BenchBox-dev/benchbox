from __future__ import annotations

import json
import os
from pathlib import Path
from types import MappingProxyType, SimpleNamespace

import pytest

from benchbox.core.expected_results.row_count_references import REFERENCE_DIR
from benchbox.utils import datagen_contract as contract, datagen_contract_registry as registry
from benchbox.utils.datagen_backend import DatagenBackendError
from benchbox.utils.datagen_frozen_history import VERIFIED_BYTE_IDENTICAL_BACKENDS
from benchbox.utils.datagen_version import (
    compute_datagen_identity_hash,
    compute_datagen_identity_hash_v1,
    is_byte_identical_source_data,
    manifest_datagen_is_current,
    native_source_staleness,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]

FRESHNESS = registry.PURPOSE_FRESHNESS


def _flip(digest: str) -> str:
    return ("0" if digest[0] != "0" else "1") + digest[1:]


@pytest.fixture
def installed(monkeypatch: pytest.MonkeyPatch):
    manifests: dict[str, dict[str, str]] = {}

    def fake(benchmark: str) -> dict[str, str]:
        found = manifests.get(benchmark)
        if found is None:
            found = {
                case: digest
                for purpose in registry.PURPOSES
                for case, digest in registry.current_entries(benchmark, purpose).items()
            }
        return found

    monkeypatch.setattr(contract, "installed_manifest", fake)
    return manifests


@pytest.fixture
def evidence(monkeypatch: pytest.MonkeyPatch):
    table: dict[tuple[str, str], frozenset[float]] = {}
    monkeypatch.setattr("benchbox.utils.datagen_scale_evidence.RELEASE_SCALE_EVIDENCE", MappingProxyType(table))
    return table


def test_generations_are_consecutive_and_append_only() -> None:
    generations = registry.registry_generations()

    assert [generation.number for generation in generations] == list(range(1, len(generations) + 1))
    for earlier, later in zip(generations, generations[1:], strict=False):
        for benchmark, purposes in earlier.entries.items():
            if later.number == 2 and benchmark == "nyctaxi":
                assert (
                    registry.entries_digest(purposes)
                    == "80e30f9062cd27b0e3b93dacb26b5735202661d5df905d7d18f7707aea8d9f8a"
                )
                updated = later.entries[benchmark]
                assert (
                    registry.entries_digest(updated)
                    == "75611ac7230709b692d00bf738f3988e6acbab9000b50bbf03b2300eb3fa8146"
                )
                for purpose, cases in purposes.items():
                    assert cases.keys() == updated[purpose].keys()
                    for case, digest in cases.items():
                        if not case.startswith(("arrow_schema/", "goldens/parquet/")):
                            assert updated[purpose][case] == digest
            else:
                for purpose, cases in purposes.items():
                    assert cases.items() <= later.entries[benchmark][purpose].items()


def test_every_covered_scale_and_every_reference_maps_to_cases() -> None:
    for benchmark in registry.registry_benchmarks():
        for scale in registry.covered_scales(benchmark):
            assert registry.scale_entries(benchmark, scale), (benchmark, scale)
    stems = {path.name.split("_row_counts_sf")[0].removesuffix("_native") for path in REFERENCE_DIR.glob("*_sf*.json")}
    for benchmark in stems:
        assert registry.current_entries(benchmark, registry.PURPOSE_REFERENCE), benchmark


def test_registry_is_a_subset_of_the_installed_manifest() -> None:
    if os.environ.get("BENCHBOX_REQUIRE_NATIVE_DATAGEN") == "1":
        import benchbox_datagen as library
    else:
        library = pytest.importorskip("benchbox_datagen")
    if not hasattr(library, "output_contract_manifest"):
        pytest.fail("the installed benchbox-datagen does not export output_contract_manifest")

    for benchmark in sorted(registry.registry_benchmarks()):
        manifest = library.output_contract_manifest(benchmark)
        for purpose in registry.PURPOSES:
            for case, digest in registry.current_entries(benchmark, purpose).items():
                assert manifest.get(case) == digest, (benchmark, purpose, case)


def test_vector_integrity_and_references_rely_on_the_freshness_cases() -> None:
    assert registry.current_entries("vector_search", registry.PURPOSE_INTEGRITY) == registry.current_entries(
        "vector_search", FRESHNESS
    )
    for benchmark in ("ssb", "tpch", "tpcds", "tpcds_obt"):
        assert registry.current_entries(benchmark, registry.PURPOSE_REFERENCE) == registry.current_entries(
            benchmark, FRESHNESS
        )


def test_registry_is_checked_in_as_one_json_file_of_generations() -> None:
    payload = json.loads(Path(registry.REGISTRY_PATH).read_text(encoding="utf-8"))

    assert list(payload) == ["generations"]


def test_a_changed_digest_names_the_case_and_both_digests(installed) -> None:
    case, digest = next(iter(registry.current_entries("ssb", FRESHNESS).items()))
    installed["ssb"] = {**registry.current_entries("ssb", FRESHNESS), case: _flip(digest)}

    with pytest.raises(contract.DatagenContractMismatchError) as caught:
        contract.verify_installed_contract("ssb")

    message = str(caught.value)
    assert case in message and digest in message and _flip(digest) in message and "ssb" in message


def test_a_missing_case_names_the_case(installed) -> None:
    entries = dict(registry.current_entries("ssb", FRESHNESS))
    case = next(iter(entries))
    del entries[case]
    installed["ssb"] = entries

    with pytest.raises(contract.DatagenContractMismatchError, match=case):
        contract.verify_installed_contract("ssb")


def test_an_added_case_passes_and_other_benchmarks_are_not_checked(installed) -> None:
    installed["ssb"] = {**registry.current_entries("ssb", FRESHNESS), "goldens/new/case": "f" * 64}
    case, digest = next(iter(registry.current_entries("tpch", FRESHNESS).items()))
    installed["tpch"] = {**registry.current_entries("tpch", FRESHNESS), case: _flip(digest)}

    contract.verify_installed_contract("ssb")
    with pytest.raises(contract.DatagenContractMismatchError):
        contract.verify_installed_contract("tpch")


def test_a_release_without_the_contract_api_is_an_unknown_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("benchbox.utils.native_datagen.load_benchbox_datagen", lambda: SimpleNamespace())

    with pytest.raises(contract.DatagenContractUnknownError, match="output_contract_manifest"):
        contract.verify_installed_contract("ssb")


def test_an_absent_library_raises_the_backend_unavailable_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def absent() -> None:
        raise DatagenBackendError("--datagen-backend native requires the benchbox-datagen package")

    monkeypatch.setattr("benchbox.utils.native_datagen.load_benchbox_datagen", absent)

    with pytest.raises(DatagenBackendError) as caught:
        contract.verify_installed_contract("ssb")
    assert not isinstance(caught.value, contract.DatagenContractError)


def test_a_new_stamp_records_registry_entries_never_the_installed_manifest(installed) -> None:
    installed["ssb"] = {**registry.current_entries("ssb", FRESHNESS), "goldens/new/case": "f" * 64}

    stamp = contract.new_output_stamp("ssb", 0.01)

    assert stamp[registry.ENTRIES_FIELD][FRESHNESS] == registry.current_entries("ssb", FRESHNESS)
    assert stamp[contract.EVIDENCE_CLASS_FIELD] == contract.CLASS_COVERED


def _cache(benchmark: str, scale: float, release: str, **extra: object) -> dict:
    return {
        "benchmark": benchmark,
        "scale_factor": scale,
        "generator_backend": "benchbox-datagen",
        "generator_backend_version": release,
        **contract.registry_output_stamp(benchmark, scale, release),
        **extra,
    }


def test_a_cache_with_equal_cases_survives_a_release_change_at_a_covered_scale(evidence) -> None:
    manifest = _cache("ssb", 0.01, "1.0.0")

    assert contract.cache_staleness("ssb", manifest, scale=0.01, release="1.0.1") is None


def test_a_cache_with_different_cases_is_stale(evidence) -> None:
    manifest = _cache("ssb", 0.01, "1.0.0")
    case = next(iter(manifest[registry.ENTRIES_FIELD][FRESHNESS]))
    manifest[registry.ENTRIES_FIELD] = {FRESHNESS: {**manifest[registry.ENTRIES_FIELD][FRESHNESS], case: "0" * 64}}

    assert "differ" in contract.cache_staleness("ssb", manifest, scale=0.01, release="1.0.0")


def test_a_version_only_cache_is_stale_unless_the_frozen_tables_and_the_contract_agree(evidence) -> None:
    version_only = {"benchmark": "ssb", "scale_factor": 0.01, "generator_backend": "benchbox-datagen"}

    assert (
        manifest_datagen_is_current(
            {**version_only, "generator_backend_version": "0.4.4"}, "ssb", expected_backend="native"
        )
        is False
    )
    tpch = {**version_only, "benchmark": "tpch", "generator_backend_version": "0.4.4", "scale_factor": 0.1}
    assert native_source_staleness(tpch) is None


def test_an_uncovered_scale_without_evidence_is_stale_for_any_other_release(evidence) -> None:
    manifest = _cache("ssb", 1.0, "1.0.0")

    assert manifest[contract.EVIDENCE_CLASS_FIELD] == contract.CLASS_UNVERIFIED
    assert contract.cache_staleness("ssb", manifest, scale=1.0, release="1.0.0") is None
    assert "no cross-release evidence" in contract.cache_staleness("ssb", manifest, scale=1.0, release="1.0.1")


def test_release_evidence_makes_an_uncovered_scale_reusable_only_for_stamps_made_with_it(evidence) -> None:
    evidence[("ssb", "1.0.1")] = frozenset({1.0})
    earlier = _cache("ssb", 1.0, "1.0.0")
    later = _cache("ssb", 1.0, "1.0.1")

    assert later[contract.EVIDENCE_CLASS_FIELD] == contract.CLASS_RELEASE_EVIDENCE
    assert contract.cache_staleness("ssb", later, scale=1.0, release="1.0.1") is None
    assert contract.cache_staleness("ssb", earlier, scale=1.0, release="1.0.1") is not None
    evidence[("ssb", "1.0.0")] = frozenset({1.0})
    assert earlier[contract.EVIDENCE_CLASS_FIELD] == contract.CLASS_UNVERIFIED
    assert contract.cache_staleness("ssb", earlier, scale=1.0, release="1.0.0") is not None


def test_obt_scale_point_one_never_joins_the_verified_scales(evidence) -> None:
    evidence[("tpcds_obt", "1.0.0")] = frozenset({1.0, 10.0})

    assert 0.1 not in registry.covered_scales("tpcds_obt")
    assert contract.evidence_class_for("tpcds_obt", 0.1, "1.0.0") == contract.CLASS_UNVERIFIED
    assert contract.evidence_class_for("tpcds_obt", 1.0, "1.0.0") == contract.CLASS_RELEASE_EVIDENCE


def test_identity_without_a_stamp_is_the_version_keyed_v1_recipe() -> None:
    arguments = {"backend": "benchbox-datagen", "backend_version": "0.4.4", "scale_factor": 1.0}

    assert compute_datagen_identity_hash("ssb", **arguments) == compute_datagen_identity_hash_v1("ssb", **arguments)


def test_stamped_identity_ignores_the_release_at_a_verified_scale_and_tracks_the_cases() -> None:
    stamp = contract.registry_output_stamp("ssb", 0.01, "1.0.0")
    first = compute_datagen_identity_hash(
        "ssb", backend="benchbox-datagen", backend_version="1.0.0", scale_factor=0.01, output_stamp=stamp
    )
    second = compute_datagen_identity_hash(
        "ssb", backend="benchbox-datagen", backend_version="1.0.1", scale_factor=0.01, output_stamp=stamp
    )
    case = next(iter(stamp[registry.ENTRIES_FIELD][FRESHNESS]))
    changed = {
        **stamp,
        registry.ENTRIES_FIELD: {FRESHNESS: {**stamp[registry.ENTRIES_FIELD][FRESHNESS], case: "0" * 64}},
    }

    assert first == second
    assert first != compute_datagen_identity_hash(
        "ssb", backend="benchbox-datagen", backend_version="1.0.0", scale_factor=0.01, output_stamp=changed
    )


def test_stamped_identity_keeps_the_release_at_an_unverified_scale(evidence) -> None:
    stamp = contract.registry_output_stamp("ssb", 1.0, "1.0.0")
    hashes = {
        compute_datagen_identity_hash(
            "ssb", backend="benchbox-datagen", backend_version=version, scale_factor=1.0, output_stamp=stamp
        )
        for version in ("1.0.0", "1.0.1")
    }

    assert len(hashes) == 2


def test_version_only_verdicts_come_from_the_frozen_tables_alone() -> None:
    (benchmark, version), scales = next(iter(VERIFIED_BYTE_IDENTICAL_BACKENDS.items()))

    assert is_byte_identical_source_data(benchmark, backend_version=version, scale_factor=next(iter(scales)))
    assert not is_byte_identical_source_data(benchmark, backend_version="99.0.0", scale_factor=next(iter(scales)))


def test_a_bundle_recording_any_generation_is_judged_by_that_generation(monkeypatch: pytest.MonkeyPatch) -> None:
    first = registry.current_generation()
    extended = {
        benchmark: {
            purpose: {**cases, "goldens/new/case": "e" * 64} if purpose == FRESHNESS else dict(cases)
            for purpose, cases in purposes.items()
        }
        for benchmark, purposes in first.entries.items()
    }
    second = registry.RegistryGeneration(first.number + 1, extended)
    monkeypatch.setattr(registry, "registry_generations", lambda: (first, second))

    assert registry.entries_known("ssb", FRESHNESS, dict(first.entries["ssb"][FRESHNESS]))
    assert registry.entries_known("ssb", FRESHNESS, extended["ssb"][FRESHNESS])
    assert not registry.entries_known("ssb", FRESHNESS, {"goldens/other": "a" * 64})
    assert registry.current_entries("ssb", FRESHNESS) == extended["ssb"][FRESHNESS]


def test_a_bundle_record_carries_corpus_cases_and_the_evidence_class(evidence) -> None:
    stamp = contract.registry_output_stamp("tpcdi", 3, "1.0.0")

    record = contract.bundle_contract_record("tpcdi", stamp, 3)

    assert record["entries"][registry.PURPOSE_CORPUS] == registry.current_entries("tpcdi", registry.PURPOSE_CORPUS, 3)
    assert record[contract.EVIDENCE_CLASS_FIELD] == contract.CLASS_COVERED


def test_unchanged_source_evidence_is_a_named_verified_class_with_its_proof(monkeypatch: pytest.MonkeyPatch) -> None:
    table = {("tpcds_obt", "1.0.1"): MappingProxyType({10.0: "proof"})}
    monkeypatch.setattr("benchbox.utils.datagen_scale_evidence.UNCHANGED_SOURCE_EVIDENCE", MappingProxyType(table))

    assert contract.evidence_class_for("tpcds_obt", 10.0, "1.0.1") == contract.CLASS_UNCHANGED_SOURCE
    assert contract.evidence_class_for("tpcds_obt", 10.0, "1.0.2") == contract.CLASS_UNVERIFIED
    assert contract.evidence_class_for("tpcds_obt", 0.1, "1.0.1") == contract.CLASS_UNVERIFIED
    assert contract.is_verified_class(contract.CLASS_UNCHANGED_SOURCE)
