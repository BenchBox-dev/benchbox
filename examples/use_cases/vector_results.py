from __future__ import annotations

import argparse
from math import isfinite
from pathlib import Path
from typing import Any

from benchbox.core.results.loader import load_result_file
from benchbox.core.results.metrics import percentile_ms
from benchbox.core.results.query_workload_policy import VECTOR_SEARCH_Q5_REVISION_HNSW, effective_query_revisions
from benchbox.core.results.schema import SchemaV2Validator


def summarize(bundle: dict[str, Any]) -> None:
    benchmark = bundle["benchmark"]
    if benchmark["id"] != "vector_search" or bundle["platform"]["name"].lower() != "duckdb":
        raise ValueError("Expected a DuckDB Vector Search result")
    print(f"DuckDB {bundle['platform'].get('engine_version')}, SF {benchmark['scale_factor']}")
    print(f"Data identity: {benchmark.get('data_generation_hash', 'unknown')}")
    times: dict[str, list[float]] = {}
    revisions, _ = effective_query_revisions(bundle)
    indexed = revisions.get("Q5") == VECTOR_SEARCH_Q5_REVISION_HNSW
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
        return
    count = ann["measurements"]
    if len(times.get("Q5", [])) != count:
        raise ValueError("Q5 measurements disagree with the query rows")
    print(
        f"{ann['operator']}, probe {ann['probe_id']}: recall@10 {ann['recall_at_10']:.1%}, "
        f"{ann['queries_per_second']:.1f} serial queries/s"
    )
    if paired and len(times.get("Q1", [])) == count and ann["latency_ms"]["p50"] > 0:
        ratio = percentile_ms(times["Q1"], 0.5) / ann["latency_ms"]["p50"]
        print(f"Q1/Q5 p50 ratio: {ratio:.2f} (one probe, lookup only)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Inspect a DuckDB Vector Search power result")
    parser.add_argument("result", type=Path)
    _, payload = load_result_file(parser.parse_args().result)
    SchemaV2Validator().validate(payload)
    summarize(payload)
