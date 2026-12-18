from __future__ import annotations

from typing import Any, Iterable, Mapping

from benchbox.utils.datagen_backend import DatagenBackendError, resolve_installed_package_version
from benchbox.utils.datagen_contract_registry import (
    BUNDLE_PURPOSES,
    ENTRIES_FIELD,
    PURPOSE_CORPUS,
    PURPOSE_FRESHNESS,
    contract_benchmark,
    current_entries,
    entries_digest,
    generation_entries,
    registry_benchmarks,
    registry_generations,
    scale_entries,
)

EVIDENCE_CLASS_FIELD = "output_evidence_class"

CLASS_COVERED = "covered"
CLASS_RELEASE_EVIDENCE = "release_evidence"
CLASS_UNCHANGED_SOURCE = "unchanged_source"
CLASS_UNVERIFIED = "unverified"
_VERIFIED_CLASSES = frozenset({CLASS_COVERED, CLASS_RELEASE_EVIDENCE, CLASS_UNCHANGED_SOURCE})
_STAMP_PURPOSES = {"tpcdi": (PURPOSE_FRESHNESS, PURPOSE_CORPUS)}


class DatagenContractError(DatagenBackendError):
    pass


class DatagenContractMismatchError(DatagenContractError):
    pass


class DatagenContractUnknownError(DatagenContractError):
    pass


def _release_evidence(benchmark: str, release: str | None, scale: float) -> bool:
    from benchbox.utils.datagen_scale_evidence import RELEASE_SCALE_EVIDENCE

    return release is not None and float(scale) in RELEASE_SCALE_EVIDENCE.get((benchmark, release), frozenset())


def _unchanged_source_evidence(benchmark: str, release: str | None, scale: float) -> bool:
    from benchbox.utils.datagen_scale_evidence import UNCHANGED_SOURCE_EVIDENCE

    rows = UNCHANGED_SOURCE_EVIDENCE.get((benchmark, release), {}) if release is not None else {}
    return float(scale) in rows or None in rows


def evidence_class_for(benchmark: str | None, scale: float | None, release: str | None) -> str:
    key = contract_benchmark(benchmark)
    if key is None or scale is None:
        return CLASS_UNVERIFIED
    if scale_entries(key, scale):
        return CLASS_COVERED
    if _release_evidence(key, release, scale):
        return CLASS_RELEASE_EVIDENCE
    if _unchanged_source_evidence(key, release, scale):
        return CLASS_UNCHANGED_SOURCE
    return CLASS_UNVERIFIED


def unverified_reason(benchmark: str | None, scale: float | None, release: str | None) -> str:
    return (
        f"benchbox-datagen {release or 'of unknown version'} has no release-gated cases and no recorded release "
        f"evidence for {contract_benchmark(benchmark)} at scale factor {scale:g}"
        if scale is not None
        else f"no scale factor to judge {contract_benchmark(benchmark)} output against"
    )


def is_verified_class(evidence_class: Any) -> bool:
    return evidence_class in _VERIFIED_CLASSES


def installed_manifest(benchmark: str) -> dict[str, str]:
    from benchbox.utils.native_datagen import load_benchbox_datagen

    module = load_benchbox_datagen()
    reader = getattr(module, "output_contract_manifest", None)
    version = resolve_installed_package_version("benchbox-datagen")
    if reader is None:
        raise DatagenContractUnknownError(
            f"benchbox-datagen {version} does not export output_contract_manifest, so its output contract for "
            f"{benchmark} is unknown; install a release in the pinned range."
        )
    try:
        return dict(reader(benchmark))
    except ValueError as exc:
        raise DatagenContractUnknownError(
            f"benchbox-datagen {version} has no output contract for {benchmark}: {exc}"
        ) from exc


def verify_installed_contract(benchmark: str | None, purposes: Iterable[str] = (PURPOSE_FRESHNESS,)) -> None:
    key = contract_benchmark(benchmark)
    if key is None or key not in registry_benchmarks():
        return
    found = installed_manifest(key)
    version = resolve_installed_package_version("benchbox-datagen")
    for purpose in purposes:
        for case, expected in sorted(current_entries(key, purpose).items()):
            if found.get(case) != expected:
                raise DatagenContractMismatchError(
                    f"benchbox-datagen {version} disagrees with the BenchBox output-contract registry for {key}: "
                    f"case {case!r} expects digest {expected}, the installed library has {found.get(case)}"
                )


def installed_contract_problem(benchmark: str | None, purposes: Iterable[str]) -> str | None:
    try:
        verify_installed_contract(benchmark, purposes)
    except DatagenContractError as exc:
        return str(exc)
    return None


def registry_output_stamp(benchmark: str | None, scale: float | None, release: str | None) -> dict[str, Any]:
    key = contract_benchmark(benchmark)
    if key is None or key not in registry_benchmarks():
        return {}
    purposes = _STAMP_PURPOSES.get(key, (PURPOSE_FRESHNESS,))
    return {
        ENTRIES_FIELD: {purpose: current_entries(key, purpose, scale) for purpose in purposes},
        EVIDENCE_CLASS_FIELD: evidence_class_for(key, scale, release),
    }


def new_output_stamp(benchmark: str | None, scale: float | None) -> dict[str, Any]:
    key = contract_benchmark(benchmark)
    if key is None or key not in registry_benchmarks():
        return {}
    verify_installed_contract(key, _STAMP_PURPOSES.get(key, (PURPOSE_FRESHNESS,)))
    return registry_output_stamp(key, scale, resolve_installed_package_version("benchbox-datagen"))


def bundle_contract_record(
    benchmark: str | None, record: Mapping[str, Any] | None, scale: float | int | None = None
) -> dict[str, Any]:
    stamp = recorded_output_stamp(record)
    key = contract_benchmark(benchmark)
    if stamp is None or key is None:
        return {}
    recorded = stamp[ENTRIES_FIELD].get(PURPOSE_FRESHNESS)
    for generation in reversed(registry_generations()):
        if recorded == generation_entries(generation, key, PURPOSE_FRESHNESS, scale):
            entries = {
                purpose: found
                for purpose in BUNDLE_PURPOSES
                if (found := generation_entries(generation, key, purpose, scale))
            }
            return {"entries": entries, EVIDENCE_CLASS_FIELD: stamp[EVIDENCE_CLASS_FIELD]} if entries else {}
    return {}


def recorded_output_stamp(record: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(record, Mapping):
        return None
    entries = record.get(ENTRIES_FIELD)
    evidence_class = record.get(EVIDENCE_CLASS_FIELD)
    if not isinstance(entries, Mapping) or not isinstance(evidence_class, str):
        return None
    return {ENTRIES_FIELD: entries, EVIDENCE_CLASS_FIELD: evidence_class}


def stamp_identity(stamp: Mapping[str, Any]) -> str:
    return entries_digest(stamp[ENTRIES_FIELD])


def stamp_is_verified(stamp: Mapping[str, Any]) -> bool:
    return is_verified_class(stamp.get(EVIDENCE_CLASS_FIELD))


def stamp_covers_scale(benchmark: str | None, stamp: Mapping[str, Any], scale: float | None) -> bool:
    if scale is None or stamp.get(EVIDENCE_CLASS_FIELD) != CLASS_COVERED:
        return False
    recorded = stamp[ENTRIES_FIELD].get(PURPOSE_FRESHNESS)
    return any(
        recorded == generation_entries(generation, benchmark, PURPOSE_FRESHNESS, None)
        and bool(scale_entries(benchmark, scale, generation=generation))
        for generation in registry_generations()
    )


def stamp_verified_at_scale(benchmark: str | None, stamp: Mapping[str, Any], scale: float | None) -> bool:
    evidence_class = stamp.get(EVIDENCE_CLASS_FIELD)
    if evidence_class == CLASS_COVERED:
        return stamp_covers_scale(benchmark, stamp, scale)
    return evidence_class in (CLASS_RELEASE_EVIDENCE, CLASS_UNCHANGED_SOURCE)


def freshness_token(entries: Any, evidence_class: Any, release: Any) -> str:
    verified = is_verified_class(evidence_class)
    return entries_digest({"entries": entries, "verified": verified, "release": None if verified else release})


def cache_staleness(
    benchmark: str | None,
    manifest: Mapping[str, Any],
    *,
    scale: float | None,
    release: str | None,
) -> str | None:
    recorded = recorded_output_stamp(manifest)
    if recorded is None:
        return "cached dataset predates output-contract stamping; it regenerates once to record the cases it relies on"
    recorded_entries = recorded[ENTRIES_FIELD].get(PURPOSE_FRESHNESS)
    expected_entries = current_entries(benchmark, PURPOSE_FRESHNESS, scale)
    if recorded_entries != expected_entries:
        return "cached dataset was generated against output cases that differ from the current output contract"
    current_class = evidence_class_for(benchmark, scale, release)
    if freshness_token(
        recorded_entries, recorded[EVIDENCE_CLASS_FIELD], manifest.get("generator_backend_version")
    ) == freshness_token(expected_entries, current_class, release):
        return None
    return (
        f"cached dataset output has no cross-release evidence: {unverified_reason(benchmark, scale, release)}; "
        "regenerate it"
    )
