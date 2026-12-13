from __future__ import annotations

import json
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

import duckdb
import row_count_reference_generation as gen

from benchbox.core.expected_results.row_count_references import load_row_count_reference
from benchbox.core.results.corpus_rule import RETAINED_OBT_NO_REFERENCE_DIGESTS, obt_archive_digest
from benchbox.core.results.query_status import row_evidence_roll_up
from benchbox.core.tpcds_obt.benchmark import TPCDSOBTBenchmark
from benchbox.core.tpcds_obt.schema import OBT_TABLE_NAME
from benchbox.utils.datagen_manifest import get_table_files
from benchbox.utils.query_generation import resolve_query_generator_provenance


def replay(
    bundle: dict[str, Any],
    identity: str,
    checksum: dict[str, Any],
    provenance: dict[str, Any],
    executed: dict[str, int],
) -> str:
    benchmark = bundle["benchmark"]
    if benchmark["data_generation_hash"] != identity:
        raise ValueError("The original wheel did not reproduce the archived OBT layout")
    scale = benchmark["scale_factor"]
    reference = load_row_count_reference("tpcds_obt", scale, require_current=False)
    if executed != reference.streams[0].row_counts:
        raise ValueError(f"SF {scale:g}: original SQL produced different counts from the seedless reference")
    if checksum != reference.provenance["data_checksum"]:
        raise ValueError(f"SF {scale:g}: original Parquet bytes differ from the reference")
    if bundle["config"]["query_generator"] != provenance:
        raise ValueError(f"SF {scale:g}: archived query provenance differs from the original native draws")
    rows = bundle["queries"]
    expected = Counter((stream, query) for stream in range(4) for query in reference.streams[0].row_counts)
    if Counter((row["stream"], row["id"]) for row in rows) != expected:
        raise ValueError("Expected one warm-up and three measurements of every OBT statement")
    checked = []
    for row in rows:
        if row["status"] != "SUCCESS" or row["run_type"] != ("measurement" if row["stream"] else "warmup"):
            raise ValueError(f"Unexpected query outcome for {row['id']}")
        count = executed[row["id"]]
        if row["rows"] != count:
            raise ValueError(f"Q{row['id']}: archived {row['rows']} rows, original SQL returned {count}")
        record = {"status": "PASSED", "expected": count, "actual": row["rows"], "check": "exact"}
        checked.append({"run_type": row["run_type"], "row_count_validation": record})
    return row_evidence_roll_up(checked, reference_exists=True)[0]


def archived_bundles(directory: Path) -> list[tuple[Path, dict[str, Any]]]:
    remaining = set(RETAINED_OBT_NO_REFERENCE_DIGESTS)
    bundles = []
    for path in sorted(directory.glob("tpcds_obt_*.json")):
        if path.name.endswith(".manifest.json"):
            continue
        bundle = json.loads(path.read_bytes())
        digest = obt_archive_digest(bundle)
        if digest not in RETAINED_OBT_NO_REFERENCE_DIGESTS:
            continue
        if digest not in remaining:
            raise ValueError(f"Duplicate archived OBT result: {path.name}")
        remaining.remove(digest)
        bundles.append((path, bundle))
    if remaining:
        raise ValueError(f"Missing {len(remaining)} archived OBT results")
    return bundles


def main() -> None:
    bundles = archived_bundles(Path("results-data/bundles"))
    for scale in sorted({bundle["benchmark"]["scale_factor"] for _, bundle in bundles}):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            benchmark_run = TPCDSOBTBenchmark(scale_factor=scale, output_dir=source)
            benchmark_run.generate_data()
            queries = benchmark_run.get_queries(dialect="duckdb")
            provenance = resolve_query_generator_provenance(benchmark_run)
            if not provenance or provenance["version"] != "0.4.0":
                raise SystemExit("Expected the original native query generator")
            manifest = json.loads((source / gen.MANIFEST_NAME).read_bytes())
            if manifest["generator_backend_version"] != "0.4.0":
                raise SystemExit("Install the original 0.4.0 wheel to replay these bundles")
            checksum = gen.data_checksum(source)
            files = [str(source / entry["path"]) for entry in get_table_files(manifest, OBT_TABLE_NAME, "parquet")]
            with duckdb.connect(config={"threads": 2, "memory_limit": "3GiB"}) as connection:
                connection.read_parquet(files).create_view(OBT_TABLE_NAME)
                executed = {qid: len(connection.execute(sql).fetchall()) for qid, sql in queries.items()}
            print(f"SF {scale:g}: executed {len(executed)} original statements with DuckDB")
        for path, bundle in bundles:
            if bundle["benchmark"]["scale_factor"] != scale:
                continue
            status = replay(bundle, manifest["data_generation_identity_hash"], checksum, provenance, executed)
            print(f"{path.name}: {status}")
            if status != "PASSED":
                raise SystemExit(f"{path.name}: historical count validation failed")


if __name__ == "__main__":
    main()
