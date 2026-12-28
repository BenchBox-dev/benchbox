from __future__ import annotations

from types import MappingProxyType
from typing import Mapping

RELEASE_SCALE_EVIDENCE: Mapping[tuple[str, str], frozenset[float]] = MappingProxyType(
    {
        ("tpcds", "0.4.10"): frozenset({0.009, 0.05, 0.25, 0.5, 10.0}),
        ("tpcds", "0.4.11"): frozenset({0.009, 0.05, 0.25, 0.5, 10.0}),
        ("tpcds", "0.4.5"): frozenset({0.009, 0.05, 0.25, 0.5, 10.0}),
        ("tpcds", "0.4.6"): frozenset({0.009, 0.05, 0.25, 0.5, 10.0}),
        ("tpcds", "0.4.7"): frozenset({0.009, 0.05, 0.25, 0.5, 10.0}),
        ("tpcds", "0.4.9"): frozenset({0.009, 0.05, 0.25, 0.5, 10.0}),
        ("tpcds", "0.5.0"): frozenset({0.009, 0.05, 0.25, 0.5, 10.0}),
        ("tpch", "0.4.10"): frozenset({1.0, 10.0}),
        ("tpch", "0.4.11"): frozenset({1.0, 10.0}),
        ("tpch", "0.4.5"): frozenset({1.0, 10.0}),
        ("tpch", "0.4.6"): frozenset({1.0, 10.0}),
        ("tpch", "0.4.7"): frozenset({1.0, 10.0}),
        ("tpch", "0.4.9"): frozenset({1.0, 10.0}),
        ("tpch", "0.5.0"): frozenset({1.0, 10.0}),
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
        ("tpcds_obt", "0.4.7"): MappingProxyType(
            {
                1.0: "generator source unchanged since 0.4.6: git diff --stat v0.4.6 v0.4.7 -- crates python touches nothing under tpcds_obt/ and adds only opt-in layout sorting, clustering, writers options, Python bindings and tests; the 0.4.7 publish guard and output-contract-guard passed",
                10.0: "generator source unchanged since 0.4.6: git diff --stat v0.4.6 v0.4.7 -- crates python touches nothing under tpcds_obt/ and adds only opt-in layout sorting, clustering, writers options, Python bindings and tests; the 0.4.7 publish guard and output-contract-guard passed",
            }
        ),
        ("tpcds_obt", "0.4.9"): MappingProxyType(
            {
                1.0: "row-generating source unchanged since 0.4.7: git diff v0.4.7 v0.4.9 -- crates/benchbox-datagen-core/src/tpcds_obt changes only the job index width, on-demand slice iteration and the worker-start error; the released obt/full and obt/minimal output digests are identical and the 0.4.9 publish guard passed",
                10.0: "row-generating source unchanged since 0.4.7: git diff v0.4.7 v0.4.9 -- crates/benchbox-datagen-core/src/tpcds_obt changes only the job index width, on-demand slice iteration and the worker-start error; the released obt/full and obt/minimal output digests are identical and the 0.4.9 publish guard passed",
            }
        ),
        ("tpcds_obt", "0.4.10"): MappingProxyType(
            {
                1.0: "row-generating source unchanged since 0.4.9: git diff v0.4.9 v0.4.10 -- crates/benchbox-datagen-core/src/tpcds_obt is empty; the released obt/full and obt/minimal output digests are identical",
                10.0: "row-generating source unchanged since 0.4.9: git diff v0.4.9 v0.4.10 -- crates/benchbox-datagen-core/src/tpcds_obt is empty; the released obt/full and obt/minimal output digests are identical",
            }
        ),
        ("tpcds_obt", "0.4.11"): MappingProxyType(
            {
                1.0: "row-generating source unchanged since 0.4.10: git diff v0.4.10 v0.4.11 -- crates/benchbox-datagen-core/src/tpcds_obt changes only how encoder threads are created; the shared Parquet writer changed, the released obt/full and obt/minimal output digests are identical and the 0.4.11 publish guard passed",
                10.0: "row-generating source unchanged since 0.4.10: git diff v0.4.10 v0.4.11 -- crates/benchbox-datagen-core/src/tpcds_obt changes only how encoder threads are created; the shared Parquet writer changed, the released obt/full and obt/minimal output digests are identical and the 0.4.11 publish guard passed",
            }
        ),
        ("tpcds_obt", "0.5.0"): MappingProxyType(
            {
                1.0: "The TPC-DS OBT generator is unchanged between v0.4.11 and v0.5.0. The full and minimal output digests match despite the shared writer changes.",
                10.0: "The TPC-DS OBT generator is unchanged between v0.4.11 and v0.5.0. The full and minimal output digests match despite the shared writer changes.",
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
        ("vector_search", "0.4.7"): MappingProxyType(
            {
                None: "generator source unchanged since 0.4.6 (itself unchanged since 0.4.4, which the frozen VERIFIED_NATIVE_VECTOR_VERSIONS table verifies at every scale): git diff --stat v0.4.6 v0.4.7 -- crates python touches no vector_search generator code and adds only opt-in layout sorting, clustering, writers options, Python bindings and tests; the 0.4.7 publish guard and output-contract-guard passed",
            }
        ),
        ("vector_search", "0.4.9"): MappingProxyType(
            {
                None: "generator source unchanged since 0.4.7 (itself unchanged since 0.4.4, which the frozen VERIFIED_NATIVE_VECTOR_VERSIONS table verifies at every scale): git diff v0.4.7 v0.4.9 -- crates/benchbox-datagen-core/src/synthetic/vector_search.rs is empty; all 23 released vector_search output digests are identical and the 0.4.9 publish guard passed",
            }
        ),
        ("vector_search", "0.4.10"): MappingProxyType(
            {
                None: "generator source unchanged since 0.4.9 (and since 0.4.4, which the frozen VERIFIED_NATIVE_VECTOR_VERSIONS table verifies at every scale): git diff v0.4.9 v0.4.10 -- crates/benchbox-datagen-core/src/synthetic is empty; all 23 released vector_search output digests are identical",
            }
        ),
        ("vector_search", "0.4.11"): MappingProxyType(
            {
                None: "generator source unchanged since 0.4.10 (and since 0.4.4, which the frozen VERIFIED_NATIVE_VECTOR_VERSIONS table verifies at every scale): git diff v0.4.10 v0.4.11 -- crates/benchbox-datagen-core/src/synthetic changes only test code; the shared Parquet writer changed, all 23 released vector_search output digests are identical and the 0.4.11 publish guard passed",
            }
        ),
        ("vector_search", "0.5.0"): MappingProxyType(
            {
                None: "The Vector Search row generator is unchanged between v0.4.11 and v0.5.0. The shared text and Parquet writers changed, but all registered Vector Search output cases match and the v0.5.0 publish guard passed.",
            }
        ),
    }
)
