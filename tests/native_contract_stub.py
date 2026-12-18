from __future__ import annotations

from benchbox.utils.datagen_contract_registry import PURPOSES, current_entries


def registry_contract_manifest(benchmark: str) -> dict[str, str]:
    return {case: digest for purpose in PURPOSES for case, digest in current_entries(benchmark, purpose).items()}


def assert_manifest_records_registry_contract(manifest: dict, benchmark: str) -> None:
    from benchbox.utils.datagen_contract import recorded_output_stamp
    from benchbox.utils.datagen_contract_registry import ENTRIES_FIELD, PURPOSE_FRESHNESS, entries_current

    stamp = recorded_output_stamp(manifest)
    assert stamp is not None
    assert entries_current(benchmark, PURPOSE_FRESHNESS, stamp[ENTRIES_FIELD][PURPOSE_FRESHNESS])
    assert isinstance(manifest["generator_backend_version"], str) and manifest["generator_backend_version"]
