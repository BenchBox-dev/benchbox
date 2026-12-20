from __future__ import annotations

from types import MappingProxyType
from typing import Mapping

RELEASE_SCALE_EVIDENCE: Mapping[tuple[str, str], frozenset[float]] = MappingProxyType(
    {
        ("tpcds", "0.4.5"): frozenset({0.009, 0.05, 0.25, 0.5, 10.0}),
        ("tpcds", "0.4.6"): frozenset({0.009, 0.05, 0.25, 0.5, 10.0}),
        ("tpch", "0.4.5"): frozenset({1.0, 10.0}),
        ("tpch", "0.4.6"): frozenset({1.0, 10.0}),
    }
)

UNCHANGED_SOURCE_EVIDENCE: Mapping[tuple[str, str], Mapping[float | None, str]] = MappingProxyType(
    {
        ("tpcds_obt", "0.4.5"): MappingProxyType(
            {
                1.0: "generator source unchanged since 0.4.4: git diff --stat v0.4.4 v0.4.5 -- crates python changes only the output-contract export, the Python bindings and tests; the 0.4.5 publish guard passed",
                10.0: "generator source unchanged since 0.4.4: git diff --stat v0.4.4 v0.4.5 -- crates python changes only the output-contract export, the Python bindings and tests; the 0.4.5 publish guard passed",
            }
        ),
        ("tpcds_obt", "0.4.6"): MappingProxyType(
            {
                1.0: "generator source unchanged since 0.4.5: git diff --stat v0.4.5 v0.4.6 -- crates python touches nothing under tpcds_obt/ or synthetic/ and changes only part selection, part_ranges, the Python bindings and tests; the 0.4.6 publish guard passed",
                10.0: "generator source unchanged since 0.4.5: git diff --stat v0.4.5 v0.4.6 -- crates python touches nothing under tpcds_obt/ or synthetic/ and changes only part selection, part_ranges, the Python bindings and tests; the 0.4.6 publish guard passed",
            }
        ),
        ("vector_search", "0.4.5"): MappingProxyType(
            {
                None: "generator source unchanged since 0.4.4, which the frozen VERIFIED_NATIVE_VECTOR_VERSIONS table verifies at every scale: git diff --stat v0.4.4 v0.4.5 -- crates python changes only the output-contract export, the Python bindings and tests; the 0.4.5 publish guard passed",
            }
        ),
        ("vector_search", "0.4.6"): MappingProxyType(
            {
                None: "generator source unchanged since 0.4.5 (itself unchanged since 0.4.4, which the frozen VERIFIED_NATIVE_VECTOR_VERSIONS table verifies at every scale): git diff --stat v0.4.5 v0.4.6 -- crates python touches nothing under synthetic/ and changes only part selection, part_ranges, the Python bindings and tests; the 0.4.6 publish guard passed",
            }
        ),
    }
)
