from __future__ import annotations

import argparse
from decimal import Decimal, InvalidOperation
from math import isfinite
from pathlib import Path
from typing import Any

from benchbox.core.results.comparison_modes import bundle_mode_differences
from benchbox.core.results.integrity_validator import vector_count_contract
from benchbox.core.results.loader import ResultLoadError, load_result_file
from benchbox.core.results.metrics import percentile_ms
from benchbox.core.results.query_workload_policy import (
    VECTOR_SEARCH_Q5_REVISION_HNSW,
    ann_engine_revision,
    effective_query_revisions,
)
from benchbox.core.results.schema import SchemaV2Validator


def summarize(bundle: dict[str, Any]) -> Decimal | None:
    benchmark = bundle["benchmark"]
    if benchmark["id"] != "vector_search" or bundle["platform"]["name"].lower() != "duckdb":
        raise ValueError("Expected a DuckDB Vector Search result")
    print(f"DuckDB {bundle['platform'].get('engine_version')}, SF {benchmark['scale_factor']}")
    print(f"Data identity: {benchmark.get('data_generation_hash', 'unknown')}")
    times: dict[str, list[float]] = {}
    revisions, _ = effective_query_revisions(bundle)
    indexed = ann_engine_revision(revisions.get("Q5")) == VECTOR_SEARCH_Q5_REVISION_HNSW
    paired = True
    for row in bundle["queries"]:
        if row.get("run_type") != "measurement":
            continue
        query = "Q" + str(row["id"]).removeprefix("Q")
        if row["status"] != "SUCCESS":
            print(f"{query}: {row['status']}")
            if query in {"Q1", "Q5"}:
                paired = False
            continue
        if not isfinite(row["ms"]) or row["ms"] <= 0:
            raise ValueError(f"Invalid {query} latency")
        times.setdefault(query, []).append(row["ms"])
    for query, samples in sorted(times.items()):
        print(f"{query}: {len(samples)} measurements, p50 {percentile_ms(samples, 0.5):.3f} ms")

    ann = benchmark.get("vector_search")
    if not indexed or not ann:
        print("No verified, revision-stamped Q5 evidence; do not infer recall or speedup.")
        return None
    count = ann["measurements"]
    if len(times.get("Q5", [])) != count:
        raise ValueError("Q5 measurements disagree with the query rows")
    probes = ann.get("recall_probes", 1)
    print(
        f"{ann['operator']} ({revisions['Q5']}): mean recall@10 {ann['recall_at_10']:.1%} over {probes} probe(s), "
        f"{ann['queries_per_second']:.1f} serial queries/s"
    )
    if "recall_probes" in ann:
        print(
            f"Lowest probe recall {ann['min_recall_at_10']:.1%}; table copy {ann['table_copy_ms']:.1f} ms, "
            f"index build {ann['index_build_ms']:.1f} ms"
        )
    if paired and len(times.get("Q1", [])) == count and ann["latency_ms"]["p50"] > 0:
        ratio = percentile_ms(times["Q1"], 0.5) / ann["latency_ms"]["p50"]
        print(f"Q1/Q5 p50 ratio: {ratio:.2f} (one probe, lookup only)")
        if count >= 10 and count == bundle.get("run", {}).get("iterations"):
            return Decimal(str(ann["recall_at_10"]))
    return None


def _identity(bundle: dict[str, Any]) -> tuple[Any, ...]:
    benchmark = bundle["benchmark"]
    platform = bundle["platform"]
    if not platform.get("engine_version") or benchmark.get("test_type") != "power":
        raise ValueError("Expected a versioned DuckDB power run")
    if vector_count_contract(benchmark) != "scaled":
        raise ValueError("Expected a verified size-scaled vector dataset")
    expected = set(range(1, bundle["run"]["iterations"] + 1))
    for query in ("1", "5"):
        iterations = {
            row.get("iter")
            for row in bundle["queries"]
            if row["run_type"] == "measurement" and str(row["id"]).removeprefix("Q") == query
        }
        if iterations != expected:
            raise ValueError(f"Incomplete Q{query} iteration coverage")
    fields = (
        (benchmark, ("data_generation_hash", "data_generation_version", "dimensions", "scale_factor")),
        (platform.get("config", {}), ("thread_limit", "memory_limit", "result_cache_enabled")),
        (bundle.get("environment", {}), ("cpu_model", "arch", "os", "memory_gb")),
        (bundle.get("config", {}), ("mode", "phases")),
        (bundle.get("execution", {}), ("tuning_mode",)),
        (bundle.get("run", {}), ("iterations", "timing_method", "streams")),
        (bundle.get("export", {}), ("benchbox_version",)),
    )
    values = tuple(section.get(key) for section, keys in fields for key in keys)
    if None in values:
        raise ValueError("Missing run provenance")
    return (
        *values,
        benchmark["vector_search"].get("recall_probes", 1),
        benchmark.get("data_generation_seed"),
        bundle["execution"].get("seed"),
        bundle["config"].get("seed"),
        effective_query_revisions(bundle)[0],
    )


def compare_recall(baseline: dict[str, Any], candidate: dict[str, Any], tolerance: Decimal) -> int:
    before = summarize(baseline)
    after = summarize(candidate)
    if before is None or after is None:
        print("Unavailable: need at least ten complete paired Q1/Q5 measurements per run.")
        return 4
    if bundle_mode_differences(baseline, candidate) or _identity(baseline) != _identity(candidate):
        print("Incomparable: check data, workload, resources and run configuration.")
        return 4
    loss = before - after
    print(f"Recall@10 loss: {loss:+.2%} (maximum {tolerance:.2%})")
    return 3 if loss > tolerance else 0


def _load(path: Path) -> dict[str, Any]:
    _, payload = load_result_file(path)
    SchemaV2Validator().validate(payload)
    return payload


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Inspect a DuckDB Vector Search power result")
    parser.add_argument("result", type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--max-recall-loss", help="Absolute loss allowed, from 0 to 1")
    args = parser.parse_args()
    if (args.baseline is None) != (args.max_recall_loss is None):
        parser.error("Supply --baseline and --max-recall-loss together")
    try:
        candidate = _load(args.result)
        if args.baseline is None:
            summarize(candidate)
        else:
            tolerance = Decimal(args.max_recall_loss)
            if not tolerance.is_finite() or not 0 <= tolerance <= 1:
                parser.error("Expected a finite loss between 0 and 1")
            raise SystemExit(compare_recall(_load(args.baseline), candidate, tolerance))
    except InvalidOperation:
        parser.error("Expected a decimal recall loss")
    except (OSError, ResultLoadError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
