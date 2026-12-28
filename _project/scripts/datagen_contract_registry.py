from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Callable, Mapping

import benchbox_datagen

from benchbox.utils.datagen_contract_registry import (
    PURPOSE_CORPUS,
    PURPOSE_FRESHNESS,
    PURPOSE_INTEGRITY,
    PURPOSE_QUERY_GENERATION,
    PURPOSE_REFERENCE,
    PURPOSE_VERIFIED_SCALE,
    REGISTRY_PATH,
    registry_generations,
)

_OUTPUT_PREFIXES = ("arrow_schema/", "goldens/", "option_goldens/", "dbgen/", "dsdgen/", "obt/", "digen/")
_QUERY_PREFIXES = ("query_corpus/", "query_draw/")
_REFERENCE_BENCHMARKS = ("ssb", "tpch", "tpcds", "tpcds_obt")
_SCALE_PREFIXES = {"tpch": ("dbgen/",), "tpcds": ("dsdgen/",), "tpcds_obt": ("obt/",)}
_PURPOSE_SELECTORS: Mapping[str, Callable[[str, str], bool]] = {
    PURPOSE_FRESHNESS: lambda benchmark, case: case.startswith(_OUTPUT_PREFIXES),
    PURPOSE_VERIFIED_SCALE: lambda benchmark, case: case.startswith(_SCALE_PREFIXES.get(benchmark, ("goldens/",))),
    PURPOSE_QUERY_GENERATION: lambda benchmark, case: (
        benchmark in {"tpch", "tpcds"} and case.startswith(_QUERY_PREFIXES)
    ),
    PURPOSE_REFERENCE: lambda benchmark, case: benchmark in _REFERENCE_BENCHMARKS and case.startswith(_OUTPUT_PREFIXES),
    PURPOSE_CORPUS: lambda benchmark, case: (
        case.startswith(_QUERY_PREFIXES)
        if benchmark in {"tpch", "tpcds"}
        else benchmark == "tpcdi" and case.count("/") == 2
    ),
    PURPOSE_INTEGRITY: lambda benchmark, case: benchmark == "vector_search" and case.startswith(_OUTPUT_PREFIXES),
}


def build_entries() -> dict[str, dict[str, dict[str, str]]]:
    entries: dict[str, dict[str, dict[str, str]]] = {}
    for benchmark in sorted(benchbox_datagen.output_contracts()):
        manifest = benchbox_datagen.output_contract_manifest(benchmark)
        purposes = {
            purpose: {case: manifest[case] for case in sorted(manifest) if select(benchmark, case)}
            for purpose, select in _PURPOSE_SELECTORS.items()
        }
        entries[benchmark] = {purpose: cases for purpose, cases in purposes.items() if cases}
    return entries


def _dump(generations: list[dict[str, Any]]) -> str:
    return json.dumps({"generations": generations}, indent=1) + "\n"


def append_generation() -> int:
    stored = (
        [{"generation": item.number, "entries": item.entries} for item in registry_generations()]
        if (REGISTRY_PATH.exists())
        else []
    )
    entries = build_entries()
    if stored and stored[-1]["entries"] == entries:
        print("the installed library adds nothing to the current generation")
        return 0
    if stored and not _extends(stored[-1]["entries"], entries):
        print("the installed library changes or removes a case of the current generation; adopt it as a new minor")
        return 1
    stored.append({"generation": len(stored) + 1, "entries": entries})
    REGISTRY_PATH.write_text(_dump(stored), encoding="utf-8")
    return 0


def _extends(previous: Mapping[str, Any], candidate: Mapping[str, Any]) -> bool:
    return all(
        candidate.get(benchmark, {}).get(purpose, {}).get(case) == digest
        for benchmark, purposes in previous.items()
        for purpose, cases in purposes.items()
        for case, digest in cases.items()
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Append a generation to the BenchBox output-contract registry.")
    parser.parse_args(argv)
    return append_generation()


if __name__ == "__main__":
    sys.exit(main())
