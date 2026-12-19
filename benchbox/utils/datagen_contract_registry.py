from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

REGISTRY_PATH = Path(__file__).with_name("datagen_contract_registry.json")

PURPOSE_REFERENCE = "reference"
PURPOSE_FRESHNESS = "freshness"
PURPOSE_VERIFIED_SCALE = "verified_scale"
PURPOSE_QUERY_GENERATION = "query_generation"
PURPOSE_CORPUS = "corpus"
PURPOSE_INTEGRITY = "integrity"
PURPOSES = (
    PURPOSE_REFERENCE,
    PURPOSE_FRESHNESS,
    PURPOSE_VERIFIED_SCALE,
    PURPOSE_QUERY_GENERATION,
    PURPOSE_CORPUS,
    PURPOSE_INTEGRITY,
)
BUNDLE_PURPOSES = (PURPOSE_CORPUS, PURPOSE_INTEGRITY)

ENTRIES_FIELD = "output_contract_entries"
BUNDLE_FIELD = "data_generator_output_contract"

CONTRACT_SOURCE_BENCHMARKS: Mapping[str, str] = MappingProxyType(
    {
        "tpchavoc": "tpch",
        "read_primitives": "tpch",
        "write_primitives": "tpch",
        "transaction_primitives": "tpch",
        "ai_primitives": "tpch",
        "datavault": "tpch",
    }
)

OBT_CONTRACT_SCALE = 0.01
QUERY_GENERATION_BENCHMARKS = ("tpch", "tpcds")


@dataclass(frozen=True)
class RegistryGeneration:
    number: int
    entries: Mapping[str, Mapping[str, Mapping[str, str]]]


def contract_benchmark(benchmark: str | None) -> str | None:
    if not benchmark:
        return None
    key = str(benchmark).strip().lower()
    return CONTRACT_SOURCE_BENCHMARKS.get(key, key)


@lru_cache(maxsize=1)
def registry_generations() -> tuple[RegistryGeneration, ...]:
    payload = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    generations = tuple(RegistryGeneration(int(item["generation"]), item["entries"]) for item in payload["generations"])
    if [generation.number for generation in generations] != list(range(1, len(generations) + 1)):
        raise ValueError(f"{REGISTRY_PATH.name} generations must be numbered consecutively from 1")
    return generations


def current_generation() -> RegistryGeneration:
    return registry_generations()[-1]


def registry_benchmarks() -> frozenset[str]:
    return frozenset(current_generation().entries)


def scope_entries(benchmark: str, entries: Mapping[str, str], scale: float | int | None) -> dict[str, str]:
    if benchmark == "tpcdi" and scale is not None:
        prefix = f"digen/{int(scale)}/"
        return {case: digest for case, digest in entries.items() if case.startswith(prefix)}
    return dict(entries)


def generation_entries(
    generation: RegistryGeneration, benchmark: str | None, purpose: str, scale: float | int | None = None
) -> dict[str, str]:
    key = contract_benchmark(benchmark)
    if key is None:
        return {}
    return scope_entries(key, generation.entries.get(key, {}).get(purpose, {}), scale)


def current_entries(benchmark: str | None, purpose: str, scale: float | int | None = None) -> dict[str, str]:
    return generation_entries(current_generation(), benchmark, purpose, scale)


def entries_known(benchmark: str | None, purpose: str, recorded: Any, scale: float | int | None = None) -> bool:
    if not isinstance(recorded, Mapping) or not recorded:
        return False
    return any(
        recorded == generation_entries(generation, benchmark, purpose, scale) for generation in registry_generations()
    )


def entries_current(benchmark: str | None, purpose: str, recorded: Any, scale: float | int | None = None) -> bool:
    expected = current_entries(benchmark, purpose, scale)
    return bool(expected) and recorded == expected


def entries_digest(entries: Mapping[str, Any]) -> str:
    encoded = json.dumps(entries, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def scale_purpose(benchmark: str) -> str:
    return PURPOSE_FRESHNESS if benchmark == "tpcdi" else PURPOSE_VERIFIED_SCALE


def case_scale(case: str) -> float | None:
    parts = case.split("/")
    index = {"dbgen": 1, "dsdgen": 1, "digen": 1, "goldens": 2}.get(parts[0])
    if index is None or len(parts) <= index:
        return None
    try:
        return float(parts[index])
    except ValueError:
        return None


def covered_scales(benchmark: str | None) -> frozenset[float]:
    key = contract_benchmark(benchmark)
    if key is None:
        return frozenset()
    if key == "tpcds_obt":
        return frozenset({OBT_CONTRACT_SCALE}) if current_entries(key, PURPOSE_VERIFIED_SCALE) else frozenset()
    scales = (case_scale(case) for case in current_entries(key, scale_purpose(key)))
    return frozenset(scale for scale in scales if scale is not None)


def scale_entries(
    benchmark: str | None, scale: float, *, generation: RegistryGeneration | None = None
) -> dict[str, str]:
    key = contract_benchmark(benchmark)
    if key is None:
        return {}
    entries = generation_entries(generation or current_generation(), key, scale_purpose(key), None)
    if key == "tpcds_obt":
        return entries if float(scale) == OBT_CONTRACT_SCALE else {}
    return {case: digest for case, digest in entries.items() if case_scale(case) == float(scale)}


def query_generator_entries_known(recorded: Any) -> bool:
    return isinstance(recorded, Mapping) and any(
        entries_known(benchmark, PURPOSE_QUERY_GENERATION, recorded) for benchmark in QUERY_GENERATION_BENCHMARKS
    )


def bundle_entries_known(
    benchmark: str | None, bundle: Mapping[str, Any], purpose: str, scale: float | int | None = None
) -> bool | None:
    recorded = bundle.get(BUNDLE_FIELD)
    if not isinstance(recorded, Mapping) or not isinstance(recorded.get("entries"), Mapping):
        return None
    return entries_known(benchmark, purpose, recorded["entries"].get(purpose), scale)
