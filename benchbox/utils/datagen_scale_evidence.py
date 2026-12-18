from __future__ import annotations

from types import MappingProxyType
from typing import Mapping

RELEASE_SCALE_EVIDENCE: Mapping[tuple[str, str], frozenset[float]] = MappingProxyType(
    {
        ("tpcds", "0.4.5"): frozenset({0.009, 0.05, 0.25, 0.5, 10.0}),
        ("tpch", "0.4.5"): frozenset({1.0, 10.0}),
    }
)

UNCHANGED_SOURCE_EVIDENCE: Mapping[tuple[str, str], Mapping[float, str]] = MappingProxyType(
    {
        ("tpcds_obt", "0.4.5"): MappingProxyType(
            {
                1.0: "generator source unchanged since 0.4.4: git diff --stat v0.4.4 v0.4.5 -- crates python changes only the output-contract export, the Python bindings and tests; the 0.4.5 publish guard passed",
                10.0: "generator source unchanged since 0.4.4: git diff --stat v0.4.4 v0.4.5 -- crates python changes only the output-contract export, the Python bindings and tests; the 0.4.5 publish guard passed",
            }
        ),
    }
)
