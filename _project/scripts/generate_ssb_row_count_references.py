#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from decimal import Decimal
from pathlib import Path

import row_count_reference_generation as gen

from benchbox.core.expected_results.row_count_references import NATIVE_REFERENCE_BACKEND, QUERY_IDS

_REPO_ROOT = Path(__file__).resolve().parents[2]

BENCHMARK = "ssb"
DEFAULT_SCALE_FACTORS = (0.01, 0.1, 1.0, 10.0)
REGENERATE = "make row-count-references-regen BENCHMARK=ssb SCALE=<scale factor> WORK_DIR=<durable directory>"
NATIVE_REGENERATE = (
    "make row-count-references-regen BENCHMARK=ssb SCALE=<scale factor> WORK_DIR=<durable directory> "
    "DATAGEN_BACKEND=native"
)


def _normalise(value: object) -> str:
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        number = Decimal(str(value))
        return str(int(number)) if number == number.to_integral_value() else format(number.normalize(), "f")
    return "" if value is None else str(value)


def _digest(rows: list[tuple[object, ...]], *, ordered: bool) -> str:
    lines = ["\x1f".join(_normalise(value) for value in row) for row in rows]
    digest = hashlib.sha256()
    for line in lines if ordered else sorted(lines):
        digest.update(line.encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def _result_evidence(
    fetchers: dict[str, gen.FetchRows],
    cache: dict[str, object],
    cache_path: Path,
    queries: dict[str, dict[str, str]],
    roots: dict[str, Path],
    data_sha256: str,
) -> dict[str, dict[str, dict[str, object]]]:
    evidence: dict[str, dict[str, dict[str, object]]] = {engine: {} for engine in gen.REFERENCE_ENGINES}
    for engine in gen.REFERENCE_ENGINES:
        load_key = f"{data_sha256}|{roots[engine].name}"
        for query_id in QUERY_IDS[BENCHMARK]:
            sql = queries[engine][f"Q{query_id}"]
            key = "result|" + gen.count_cache_key(engine, load_key, sql, "stream0", query_id)
            if key not in cache:
                rows = fetchers[engine](sql)
                cache[key] = {
                    "rows": len(rows),
                    "digest": _digest(rows, ordered=False),
                    "ordered_digest": _digest(rows, ordered=True),
                }
                cache_path.write_text(json.dumps(cache, indent=1), encoding="utf-8")
                print(f"{engine} Q{query_id}: {cache[key]}", file=sys.stderr, flush=True)
            evidence[engine][query_id] = cache[key]
    return evidence


def generate(scale_factor: float, work_dir: Path, *, native: bool = False) -> Path:
    from benchbox.core.ssb.benchmark import SSBBenchmark

    work_dir = work_dir / f"{BENCHMARK}{'-native' if native else ''}-sf{gen.scale_tag(scale_factor)}"
    work_dir.mkdir(parents=True, exist_ok=True)

    roots = {
        engine: gen.load_engine(work_dir, engine, BENCHMARK, scale_factor, backend="native" if native else "legacy")
        for engine in gen.REFERENCE_ENGINES
    }
    checksums = {engine: gen.data_checksum(gen.datagen_directory(root)) for engine, root in roots.items()}
    if len({checksum["sha256"] for checksum in checksums.values()}) != 1:
        raise SystemExit(f"ssb SF {scale_factor:g}: the engines loaded data with different checksums: {checksums}")
    checksum = next(iter(checksums.values()))
    stamp = gen.generator_stamp(gen.datagen_directory(roots[gen.REFERENCE_ENGINES[0]]))

    benchmark = SSBBenchmark(scale_factor=scale_factor, output_dir=str(work_dir / "bench"))
    queries = {engine: benchmark.get_queries(engine) for engine in gen.REFERENCE_ENGINES}
    fetchers, close = gen.open_fetchers(roots)
    cache_path = work_dir / f"results-{BENCHMARK}-sf{gen.scale_tag(scale_factor)}.json"
    cache = gen.load_cache(cache_path)
    query_ids = QUERY_IDS[BENCHMARK]
    try:
        evidence = _result_evidence(fetchers, cache, cache_path, queries, roots, checksum["sha256"])
    finally:
        close()
    by_engine = {
        engine: {query_id: int(entry["rows"]) for query_id, entry in per_query.items()}
        for engine, per_query in evidence.items()
    }
    agreed, disagreements = gen.agree("stream 0", query_ids, by_engine)
    digests = {
        query_id: {engine: evidence[engine][query_id]["digest"] for engine in gen.REFERENCE_ENGINES}
        for query_id in query_ids
    }
    disagreements += [
        f"stream 0 Q{query_id}: result digests {per_engine}"
        for query_id, per_engine in digests.items()
        if len(set(per_engine.values())) != 1
    ]
    if disagreements:
        gen.report_disagreements(
            BENCHMARK, scale_factor, disagreements, work_dir / f"disagreements-sf{scale_factor:g}.txt"
        )
    ordered_equal = {
        query_id: len({evidence[engine][query_id]["ordered_digest"] for engine in gen.REFERENCE_ENGINES}) == 1
        for query_id in query_ids
    }

    agreement = gen.agreement_record(
        BENCHMARK,
        [0],
        {
            "result_digests": {query_id: digests[query_id][gen.REFERENCE_ENGINES[0]] for query_id in query_ids},
            "result_digest_rule": (
                "sha256 over the query's result rows sorted by their canonical text; integers and decimals "
                "compare by value"
            ),
            "same_row_order": ordered_equal,
        },
    )
    payload = gen.build_payload(
        benchmark=BENCHMARK,
        scale_factor=scale_factor,
        streams={
            0: {
                "query_parameters": "SSB fixed query text (no substitution parameters)",
                "seed": None,
                "row_counts": agreed,
            }
        },
        versions=gen.engine_versions(),
        generator={
            "data_generator": (
                "benchbox-datagen SSB generator via --datagen-backend native"
                if native
                else "BenchBox SSB data generator (benchbox/core/ssb/generator.py) via the generate phase"
            ),
            "query_generator": "SSBBenchmark.get_queries, per-engine dialect translation",
            "data_stamp": stamp,
        },
        checksum=checksum,
        agreement=agreement,
        regenerate=NATIVE_REGENERATE if native else REGENERATE,
    )
    if native:
        payload["generator_backend"] = NATIVE_REFERENCE_BACKEND
    return gen.write(payload)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scale-factor", type=float, action="append", dest="scale_factors")
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--datagen-backend", choices=("legacy", "native"), default="legacy")
    args = parser.parse_args(argv)
    for scale_factor in args.scale_factors or DEFAULT_SCALE_FACTORS:
        path = generate(scale_factor, args.work_dir, native=args.datagen_backend == "native")
        print(f"Wrote {path.relative_to(_REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
