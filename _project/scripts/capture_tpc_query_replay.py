from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import platform
import tempfile
from pathlib import Path
from typing import Any

from _project.scripts import capture_tpc_query_corpus as corpus

FIXTURES = corpus.CORPUS_DIR.with_name("tpc_query_replay")
MANIFEST_SHA = "e3d7f7003e8712de3d5247b96effbeaf46f88cc964c4b36da6433f22a52efe3d"
CAPTURE_SHA = "2db0dc1b917dd933a9afd5960640b5cbae364cfe0dbdfc69fa76f63e4ae44baf"
WRAPS = {
    ("16", 10): ("COUNTY", 3),
    ("27", 10): ("STATE", 3),
    ("34", 10): ("COUNTY", 3),
    ("36", 10): ("STATE", 3),
    ("46", 1): ("CITY", 2),
    ("73", 10): ("COUNTY", 3),
}


def wrap_parameters(parameters: dict[str, str], prefix: str, held: int) -> dict[str, str]:
    values = parameters.copy()
    for key in parameters:
        if key.startswith(f"{prefix}NUMBER."):
            position = (int(key.rsplit(".", 1)[1]) - 1) % held + 1
            values[key] = parameters[f"{prefix}NUMBER.{position:02d}"]
        elif key.startswith(f"{prefix}_"):
            position = (ord(key[len(prefix) + 1]) - ord("A")) % held
            values[key] = parameters[f"{prefix}_{chr(ord('A') + position)}.01"]
    return values


def validate_supplemental_keys(records: list[dict[str, Any]], manifest: dict[str, Any]) -> None:
    replay = manifest["replay"]
    replay_bytes = (corpus.CORPUS_DIR / replay["file"]).read_bytes().replace(b"\r\n", b"\n")
    if hashlib.sha256(replay_bytes).hexdigest() != replay["sha256"]:
        raise RuntimeError("Pinned archive replay index has changed")
    archived = json.loads(replay_bytes)["entries"]
    order = json.loads((FIXTURES / "order.json").read_text(encoding="utf-8"))["order"]
    existing = set()
    for name, shard in manifest["tpch"]["files"].items():
        if not name.startswith("tpch_named-"):
            continue
        digest = hashlib.sha256()
        with gzip.open(corpus.CORPUS_DIR / name, "rb") as compressed:
            for line in compressed:
                digest.update(line)
                row = json.loads(line)
                if row.get("h") and row.get("p"):
                    existing.add(("tpch", row["q"], row["seed"], row["sf"]))
        if digest.hexdigest() != shard["sha256"]:
            raise RuntimeError(f"Pinned named C shard has changed: {name}")
    required = set()
    full_workload = {
        "tpch": set(map(str, range(1, 23))),
        "tpcds": set(corpus.qualification_statements()),
    }
    for entry in archived:
        if not entry["replayable"]:
            continue
        suite, scale = entry["benchmark"], entry["scale_factor"]
        first = entry["first_stream_id"]
        seeds = entry["qgen_seeds"]
        for index in range(entry["streams"]):
            stream = first + index
            sequence = order[suite][str(stream)]
            if len(sequence) != len(full_workload[suite]) or set(sequence) != full_workload[suite]:
                raise RuntimeError(f"Incomplete or duplicate query order for {suite} stream {stream}")
            for position, query in enumerate(sequence):
                if suite == "tpcds":
                    seed = corpus.power_parameter_seed(entry["seed"], stream)
                elif entry["test_type"] == "throughput":
                    seed = seeds[index * corpus.TPCH_REPLAY_QUERY_POSITIONS + position]
                else:
                    seed = seeds[index] if seeds else None
                name = "15a" if suite == "tpch" and query == "15" else query
                required.add((suite, name, seed, scale))
    required -= existing
    actual = {(row["benchmark"], row["q"], row["seed"], row["sf"]) for row in records}
    if actual != required or len(actual) != len(records):
        raise RuntimeError(
            f"Supplemental draw coverage: missing {required - actual!r}, unexpected {actual - required!r}, "
            f"duplicates {len(records) - len(actual)}"
        )


def capture(verify_only: bool) -> list[dict[str, Any]]:
    if (platform.system(), platform.machine()) != ("Linux", "x86_64"):
        raise RuntimeError("Replay capture requires Linux x86-64")
    manifest_path = corpus.CORPUS_DIR / "manifest.json"
    if corpus.sha256_file(manifest_path) != MANIFEST_SHA or corpus.sha256_file(Path(corpus.__file__)) != CAPTURE_SHA:
        raise RuntimeError("Pinned corpus manifest or capture script has changed")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    oracle = manifest["oracle"]
    with (FIXTURES / "draws.jsonl").open(encoding="utf-8") as handle:
        next(handle)
        records = [json.loads(line) for line in handle]
    validate_supplemental_keys(records, manifest)
    wrapped = []
    with tempfile.TemporaryDirectory() as scratch:
        tpch = corpus.TpchOracle(corpus.ORACLE_PLATFORM, Path(scratch))
        tpcds = corpus.TpcdsOracle(corpus.ORACLE_PLATFORM, Path(scratch))
        tpch_inputs = corpus.tpch_oracle_manifest(corpus.ORACLE_PLATFORM, oracle["tpch"]["version"])
        tpcds_inputs = corpus.tpcds_oracle_manifest(corpus.ORACLE_PLATFORM, oracle["tpcds"]["version"])
        if tpch_inputs != oracle["tpch"] or tpcds_inputs != oracle["tpcds"]:
            raise RuntimeError("Pinned C binary, template or distribution has changed")
        for record in records:
            query, seed, scale = record["q"], record["seed"], record["sf"]
            wrap = WRAPS.get((query, scale)) if record["benchmark"] == "tpcds" else None
            if wrap is not None:
                expected = wrap_parameters(record["p"], *wrap)
                for _ in range(corpus.REPEATS):
                    draw = tpcds.single((query, seed, scale, False))
                    if draw["s"] or wrap_parameters(draw["p"], *wrap) != expected:
                        raise RuntimeError(f"Wrapped parameters differ for Q{query} seed {seed} SF{scale}")
                rendered = tpcds.explicit_repeatable((query, expected, seed, scale, None, False))
                if rendered["s"]:
                    raise RuntimeError(f"C wrapped render failed for Q{query} seed {seed} SF{scale}")
                wrapped.append(corpus.case_record(rendered, "q", "seed", "sf"))
            elif verify_only:
                if record["benchmark"] == "tpch":
                    draws = [tpch.case((query, seed, scale, True))]
                else:
                    draws = [tpcds.single((query, seed, scale, False)) for _ in range(corpus.REPEATS)]
                if any(
                    {"benchmark": record["benchmark"], **corpus.case_record(d, "q", "seed", "sf")} != record
                    for d in draws
                ):
                    raise RuntimeError(f"Seeded C capture differs for Q{query} seed {seed} SF{scale}")
    return wrapped


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Reproduce supplemental fixtures with pinned Linux x86-64 C tools, without native datagen."
    )
    parser.add_argument("--output", type=Path, help="Write wrapped C SQL hashes instead of verifying all fixtures")
    args = parser.parse_args()
    output = "".join(corpus.dumps(row) + "\n" for row in capture(verify_only=args.output is None))
    if args.output is None:
        if output != (FIXTURES / "wrapped.jsonl").read_text(encoding="utf-8"):
            raise RuntimeError("Wrapped C fixture differs")
        print(f"Verified frozen replay draws and {len(output.splitlines())} wrapped C renders")
    else:
        with args.output.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(output)


if __name__ == "__main__":
    main()
