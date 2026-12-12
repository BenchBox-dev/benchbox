from __future__ import annotations

import json
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

import row_count_reference_generation as gen

from benchbox.core.expected_results.models import row_count_validation_record
from benchbox.core.expected_results.row_count_references import load_row_count_reference
from benchbox.core.results.query_status import row_evidence_roll_up
from benchbox.core.tpcds_obt.benchmark import TPCDSOBTBenchmark
from benchbox.core.validation.stream_checks import QueryGeneration, decide_row_count
from benchbox.utils.query_generation import resolve_query_generator_provenance


def replay(bundle: dict[str, Any], identity: str, checksum: dict[str, Any], provenance: dict[str, Any]) -> str:
    benchmark = bundle["benchmark"]
    if benchmark["data_generation_hash"] != identity:
        raise ValueError("The original wheel did not reproduce the archived OBT layout")
    scale = benchmark["scale_factor"]
    reference = load_row_count_reference("tpcds_obt", scale)
    if checksum != reference.provenance["data_checksum"]:
        raise ValueError(f"SF {scale:g}: original Parquet bytes differ from the reference")
    if bundle["config"]["query_generator"] != provenance:
        raise ValueError(f"SF {scale:g}: archived query provenance differs from the original native draws")
    rows = bundle["queries"]
    expected = Counter((stream, query) for stream in range(4) for query in reference.streams[0].row_counts)
    if Counter((row["stream"], row["id"]) for row in rows) != expected:
        raise ValueError("Expected one warm-up and three measurements of every OBT statement")
    checked = []
    generation = QueryGeneration()
    for row in rows:
        if row["status"] != "SUCCESS" or row["run_type"] != ("measurement" if row["stream"] else "warmup"):
            raise ValueError(f"Unexpected query outcome for {row['id']}")
        result = decide_row_count("tpcds_obt", row["id"], row["rows"], scale, generation=generation)
        record = row_count_validation_record(result, row["rows"])
        if record["status"] != "PASSED" or result.check != "exact":
            raise ValueError(f"Q{row['id']}: {record}")
        checked.append({"run_type": row["run_type"], "row_count_validation": record})
    return row_evidence_roll_up(checked, reference_exists=True)[0]


def main() -> None:
    bundles = []
    for path in sorted(Path("results-data/bundles").glob("tpcds_obt_*.json")):
        if path.name.endswith(".manifest.json"):
            continue
        bundle = json.loads(path.read_bytes())
        benchmark = bundle["benchmark"]
        if benchmark.get("data_generator_backend_version") == "0.4.0":
            bundles.append((path, bundle))
    counts = Counter(bundle["benchmark"]["scale_factor"] for _, bundle in bundles)
    if counts != {0.01: 4, 0.1: 4, 1.0: 3}:
        raise SystemExit(f"Unexpected native OBT bundles from 0.4.0 by scale: {counts}")
    for scale in sorted(counts):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            benchmark_run = TPCDSOBTBenchmark(scale_factor=scale, output_dir=source)
            benchmark_run.generate_data()
            benchmark_run.get_queries()
            provenance = resolve_query_generator_provenance(benchmark_run)
            if not provenance or provenance["version"] != "0.4.0":
                raise SystemExit("Expected the original native query generator")
            manifest = json.loads((source / gen.MANIFEST_NAME).read_bytes())
            if manifest["generator_backend_version"] != "0.4.0":
                raise SystemExit("Install the original 0.4.0 wheel to replay these bundles")
            checksum = gen.data_checksum(source)
        for path, bundle in bundles:
            if bundle["benchmark"]["scale_factor"] != scale:
                continue
            status = replay(bundle, manifest["data_generation_identity_hash"], checksum, provenance)
            print(f"{path.name}: {status}")
            if status != "PASSED":
                raise SystemExit(f"{path.name}: historical count validation failed")


if __name__ == "__main__":
    main()
