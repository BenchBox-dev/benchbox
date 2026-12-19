from __future__ import annotations

from hashlib import sha256
from typing import Any

import pytest

from benchbox.core.results.query_workload_policy import (
    VECTOR_SEARCH_COUNT_REVISION_SCALED,
    VECTOR_SEARCH_COUNT_REVISION_UNVERIFIED,
    bundle_query_workload_tag,
)
from benchbox.utils.datagen_contract import EVIDENCE_CLASS_FIELD
from benchbox.utils.datagen_contract_registry import (
    BUNDLE_FIELD,
    ENTRIES_FIELD,
    PURPOSE_FRESHNESS,
    PURPOSE_INTEGRITY,
    current_entries,
)
from benchbox.utils.datagen_version import compute_datagen_identity_hash

pytestmark = [pytest.mark.unit, pytest.mark.fast]

NATIVE = "benchbox-datagen"


def _bundle(benchmark: dict[str, Any]) -> dict[str, Any]:
    return {"benchmark": {"id": "vector_search", "scale_factor": 0.01, **benchmark}}


def _fixed_count_bundle() -> dict[str, Any]:
    return _bundle({"data_generator_backend": "legacy", "data_generation_hash": sha256(b"datagen-v1").hexdigest()})


def _native_bundle(version: str, width: int | None, *, stamped: bool = False) -> dict[str, Any]:
    benchmark: dict[str, Any] = {"data_generator_backend": NATIVE, "data_generator_backend_version": version}
    stamp = None
    if stamped:
        entries = current_entries("vector_search", PURPOSE_INTEGRITY)
        benchmark[BUNDLE_FIELD] = {"entries": {PURPOSE_INTEGRITY: entries}, EVIDENCE_CLASS_FIELD: "covered"}
        stamp = {ENTRIES_FIELD: {PURPOSE_FRESHNESS: entries}, EVIDENCE_CLASS_FIELD: "covered"}
    if width is not None:
        benchmark["dimensions"] = width
    benchmark["data_generation_hash"] = compute_datagen_identity_hash(
        "vector_search",
        {"options": {"dimensions": width}},
        backend=NATIVE,
        backend_version=version,
        scale_factor=0.01,
        output_stamp=stamp,
    )
    return _bundle(benchmark)


def test_size_scaled_count_contract_gets_its_own_revision_at_non_default_width() -> None:
    fixed = bundle_query_workload_tag(_fixed_count_bundle())
    unverified = bundle_query_workload_tag(_native_bundle("0.4.3", 1536))
    scaled = bundle_query_workload_tag(_native_bundle("0.4.4", 1536))

    assert fixed is None
    assert scaled == VECTOR_SEARCH_COUNT_REVISION_SCALED
    assert unverified == VECTOR_SEARCH_COUNT_REVISION_UNVERIFIED
    assert len({fixed, unverified, scaled}) == 3


def test_default_width_results_share_a_revision_across_count_contracts() -> None:
    tags = {
        bundle_query_workload_tag(_fixed_count_bundle()),
        bundle_query_workload_tag(_native_bundle("0.4.2", 128)),
        bundle_query_workload_tag(_native_bundle("0.4.3", 128)),
        bundle_query_workload_tag(_native_bundle("0.4.4", 128)),
        bundle_query_workload_tag(_native_bundle("0.4.5", 128, stamped=True)),
    }
    assert len(tags) == 1


def test_stamped_release_with_matching_entries_shares_the_earlier_scaled_revision() -> None:
    older = bundle_query_workload_tag(_native_bundle("0.4.4", 1536))
    newer = bundle_query_workload_tag(_native_bundle("0.4.5", 1536, stamped=True))
    assert older == newer
    assert VECTOR_SEARCH_COUNT_REVISION_SCALED in newer


def test_output_identical_benchmarks_get_no_generator_only_revision() -> None:
    def tpch(version: str) -> dict[str, Any]:
        return {
            "benchmark": {
                "id": "tpch",
                "scale_factor": 1.0,
                "data_generator_backend": NATIVE,
                "data_generator_backend_version": version,
            }
        }

    assert bundle_query_workload_tag(tpch("0.4.2")) is None
    assert bundle_query_workload_tag(tpch("0.4.5")) is None
