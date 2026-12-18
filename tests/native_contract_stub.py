from __future__ import annotations

from benchbox.utils.datagen_contract_registry import PURPOSES, current_entries


def registry_contract_manifest(benchmark: str) -> dict[str, str]:
    return {case: digest for purpose in PURPOSES for case, digest in current_entries(benchmark, purpose).items()}
