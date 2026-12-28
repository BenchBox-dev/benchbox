from __future__ import annotations

from types import MappingProxyType
from typing import Mapping

VERIFIED_BYTE_IDENTICAL_BACKENDS: Mapping[tuple[str, str], frozenset[float]] = MappingProxyType(
    {
        ("tpch", "0.1.0"): frozenset({0.01, 0.1, 1.0, 10.0}),
        ("tpcds", "0.1.0"): frozenset({0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 10.0}),
        ("tpch", "0.3.0"): frozenset({0.01, 0.1, 1.0, 10.0}),
        ("tpcds", "0.3.0"): frozenset({0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 10.0}),
        ("tpch", "0.4.0"): frozenset({0.01, 0.1, 1.0, 10.0}),
        ("tpcds", "0.4.0"): frozenset({0.009, 0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 10.0}),
        ("tpch", "0.4.1"): frozenset({0.01, 0.1, 1.0, 10.0}),
        ("tpcds", "0.4.1"): frozenset({0.009, 0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 10.0}),
        ("tpch", "0.4.2"): frozenset({0.01, 0.1, 1.0, 10.0}),
        ("tpcds", "0.4.2"): frozenset({0.009, 0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 10.0}),
        ("tpch", "0.4.4"): frozenset({0.01, 0.1, 1.0, 10.0}),
        ("tpcds", "0.4.4"): frozenset({0.009, 0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 10.0}),
    }
)

VERIFIED_OBT_OUTPUT_SCALES: Mapping[str, frozenset[float]] = MappingProxyType(
    {
        "0.4.0": frozenset({0.01, 1.0, 10.0}),
        "0.4.1": frozenset({0.01, 1.0, 10.0}),
        "0.4.2": frozenset({0.01, 1.0, 10.0}),
        "0.4.4": frozenset({0.01, 1.0, 10.0}),
    }
)

VERIFIED_QUERY_GENERATOR_VERSIONS: frozenset[str] = frozenset({"0.1.0", "0.3.0", "0.4.0", "0.4.1", "0.4.2", "0.4.4"})

TPCDI_VERIFIED_NATIVE_VERSIONS = frozenset({"0.3.0", "0.4.0", "0.4.1", "0.4.2", "0.4.4"})

VERIFIED_NATIVE_VECTOR_VERSIONS = frozenset({"0.4.4"})

_BASE_ERA_NATIVE_VERSIONS = frozenset({"0.1.0", "0.2.0", "0.3.0", "0.4.0", "0.4.1", "0.4.2", "0.4.3"})
