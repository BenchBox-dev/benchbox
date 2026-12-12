from __future__ import annotations

import argparse
import json
from pathlib import Path

import row_count_integrity_sample as sample
import row_count_reference_generation as gen

from benchbox.core.expected_results.row_count_references import QUERY_IDS
from benchbox.core.tpcds_obt.benchmark import TPCDSOBTBenchmark

BENCHMARK = "tpcds_obt"
REGENERATE = "make row-count-references-regen BENCHMARK=tpcds_obt SCALE=<scale factor> WORK_DIR=<durable directory>"


def generate(scale_factor: float, work_dir: Path) -> Path:
    work_dir = work_dir / f"{BENCHMARK}-sf{gen.scale_tag(scale_factor)}"
    benchmark = TPCDSOBTBenchmark(scale_factor=scale_factor, output_dir=work_dir / "bench")
    if set(benchmark.get_queries()) != set(QUERY_IDS[BENCHMARK]):
        raise SystemExit("OBT statement IDs differ from the reference inventory")
    roots = gen.load_engines(work_dir, BENCHMARK, scale_factor, "native")
    sources = [gen.datagen_directory(root) for root in roots.values()]
    checksums = [gen.data_checksum(source) for source in sources]
    identities = {
        json.loads((source / gen.MANIFEST_NAME).read_bytes())["data_generation_identity_hash"] for source in sources
    }
    if len(identities) != 1 or any(checksum != checksums[0] for checksum in checksums[1:]):
        raise SystemExit(f"OBT SF {scale_factor:g}: reference engines loaded different source data")
    generator = gen.generator_identity(
        BENCHMARK,
        "benchbox-datagen direct OBT, all channels, full dimensions",
        "native DSQGEN parameter log and OBT catalog statements",
        sources[0],
    )
    generator["data_stamp"]["data_generation_identity_hash"] = identities.pop()
    versions = gen.engine_versions()
    cache_path = gen.evidence_cache_path(work_dir, roots)
    counters, close = gen.open_counters(roots)
    try:
        integrity, counts, draws = sample.integrity_section(
            BENCHMARK,
            scale_factor,
            benchmark,
            counters,
            gen.load_cache(cache_path),
            cache_path,
            work_dir,
            versions=versions,
            generator=generator,
            checksum=checksums[0],
            regenerate=REGENERATE,
        )
    finally:
        close()
    exact = [draw for draw in draws if draw.group in {"seedless", "reference"}]
    streams = {
        index: {
            "query_parameters": draw.label,
            "seed": draw.seed,
            "streams_index": None,
            "row_counts": counts[draw.label],
        }
        for index, draw in enumerate(exact)
    }
    return gen.write(
        gen.build_payload(
            benchmark=BENCHMARK,
            scale_factor=scale_factor,
            streams=streams,
            versions=versions,
            generator=generator,
            checksum=checksums[0],
            agreement=gen.agreement_record(BENCHMARK, sorted(streams)),
            integrity=integrity,
            regenerate=REGENERATE,
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--scale-factor", type=float, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--datagen-backend", choices=("native",), default="native")
    args = parser.parse_args()
    print(generate(args.scale_factor, args.work_dir))
