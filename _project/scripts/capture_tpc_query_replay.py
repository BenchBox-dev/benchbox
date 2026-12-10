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
ORDER_SHA = "984c3b706854d0d062564857e1bf31f8bac4f60a1f653bc209f2d4f991c91d38"
DRAW_SHA = "2b27c4d51c436c9ce3db71726286b8b0a21291628f6304e098fb1e627226c369"
WRAPPED_SHA = "481aaf51524d3ccd3cf3fdf73cf426d619aaaf99a6c1beb8a77bb9c3e70fd533"
WRAPS = {
    ("16", 10): ("COUNTY", 3),
    ("27", 10): ("STATE", 3),
    ("34", 10): ("COUNTY", 3),
    ("36", 10): ("STATE", 3),
    ("46", 1): ("CITY", 2),
    ("73", 10): ("COUNTY", 3),
}


class PinnedTpchOracle(corpus.TpchOracle):
    def _env(self, query: str) -> dict[str, str]:
        env = super()._env(query)
        env.update(DSS_CONFIG=".", DSS_DIST="dists.dss")
        return env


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


def read_pinned(path: Path, sha: str) -> bytes:
    data = path.read_bytes().replace(b"\r\n", b"\n")
    if hashlib.sha256(data).hexdigest() != sha:
        raise RuntimeError(f"Pinned replay input has changed: {path.name}")
    return data


def read_manifest() -> dict[str, Any]:
    read_pinned(Path(corpus.__file__), CAPTURE_SHA)
    return json.loads(read_pinned(corpus.CORPUS_DIR / "manifest.json", MANIFEST_SHA))


def read_archive(manifest: dict[str, Any]) -> dict[str, Any]:
    replay = manifest["replay"]
    return json.loads(read_pinned(corpus.CORPUS_DIR / replay["file"], replay["sha256"]))


def read_order() -> dict[str, dict[str, list[str]]]:
    return json.loads(read_pinned(FIXTURES / "order.json", ORDER_SHA))["order"]


def read_supplemental_draws() -> list[dict[str, Any]]:
    lines = read_pinned(FIXTURES / "draws.jsonl", DRAW_SHA).splitlines()
    return [json.loads(line) for line in lines[1:]]


def read_named_draws(manifest: dict[str, Any]) -> dict[tuple[str, int | None, float], dict[str, Any]]:
    expected = {}
    for name, shard in manifest["tpch"]["files"].items():
        if not name.startswith("tpch_named-"):
            continue
        with gzip.open(corpus.CORPUS_DIR / name, "rb") as compressed:
            data = compressed.read()
        if hashlib.sha256(data).hexdigest() != shard["sha256"]:
            raise RuntimeError(f"Pinned named C shard has changed: {name}")
        for line in data.splitlines():
            row = json.loads(line)
            if row.get("h") and row.get("p"):
                expected[(row["q"], row["seed"], row["sf"])] = row
    return expected


def validate_supplemental_keys(records: list[dict[str, Any]], manifest: dict[str, Any]) -> None:
    archived = read_archive(manifest)["entries"]
    order = read_order()
    existing = {("tpch", *key) for key in read_named_draws(manifest)}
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
    manifest = read_manifest()
    oracle = manifest["oracle"]
    records = read_supplemental_draws()
    validate_supplemental_keys(records, manifest)
    wrapped = []
    with tempfile.TemporaryDirectory() as scratch:
        tpch = PinnedTpchOracle(corpus.ORACLE_PLATFORM, Path(scratch))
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
        if output.encode("utf-8") != read_pinned(FIXTURES / "wrapped.jsonl", WRAPPED_SHA):
            raise RuntimeError("Wrapped C fixture differs")
        print(f"Verified frozen replay draws and {len(output.splitlines())} wrapped C renders")
    else:
        with args.output.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(output)


if __name__ == "__main__":
    main()
