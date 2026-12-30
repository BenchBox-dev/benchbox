#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

CHECKOUT_ROOT = Path(__file__).resolve().parents[2]
DATA_PATH = "benchbox/core/results/corpus_rule_data.json"
BUNDLE_ROOT = "results-data/bundles"
ACCEPT_COMMAND = "uv run -- python scripts/generate_corpus_rule_data.py --accept"

Accepted = Mapping[str, list[str]]


def accepted_digests(text: str) -> Accepted:
    try:
        accepted = json.loads(text)["tpcdi_etl"]["accepted_sql_sha256"]
    except (json.JSONDecodeError, KeyError, TypeError) as error:
        raise ValueError(f"{DATA_PATH} is malformed: {error!r}") from error
    if not isinstance(accepted, dict) or not all(
        isinstance(digests, list) and all(isinstance(digest, str) for digest in digests)
        for digests in accepted.values()
    ):
        raise ValueError(f"{DATA_PATH} is malformed: accepted_sql_sha256 does not map each key to a list of digests")
    return accepted


def head_accepted(root: Path) -> Accepted:
    return accepted_digests((root / DATA_PATH).read_text(encoding="utf-8"))


def base_accepted(root: Path, base: str) -> Accepted:
    shown = subprocess.run(
        ["git", "-C", str(root), "show", f"{base}:{DATA_PATH}"], capture_output=True, encoding="utf-8", check=True
    )
    return accepted_digests(shown.stdout)


def added_digests(before: Accepted, after: Accepted) -> dict[str, list[str]]:
    added = {key: [digest for digest in digests if digest not in before.get(key, [])] for key, digests in after.items()}
    return {key: digests for key, digests in added.items() if digests}


def published_digests(root: Path) -> set[str]:
    used = set()
    for path in (root / BUNDLE_ROOT).rglob("*.json"):
        data = json.loads(path.read_bytes())
        benchmark = data.get("benchmark") if isinstance(data, dict) else None
        block = benchmark.get("tpcdi") if isinstance(benchmark, dict) else None
        if isinstance(block, dict):
            used.add((block.get("etl") or {}).get("sql_sha256"))
    return used - {None}


def current_digests() -> dict[str, str]:
    if str(CHECKOUT_ROOT) not in sys.path:
        sys.path.insert(0, str(CHECKOUT_ROOT))
    from benchbox.core.results.corpus_rule import tpcdi_evidence_key
    from benchbox.core.tpcdi.platform_profile import admitted_keys, profile_for
    from benchbox.core.tpcdi.result_block import _etl_evidence

    return {tpcdi_evidence_key(*key): _etl_evidence(profile_for(*key))["sql_sha256"] for key in admitted_keys()}


def review_problems(before: Accepted, after: Accepted, current: Mapping[str, str], published: set[str]) -> list[str]:
    problems = [
        f"{key}: added digest {digest} is not the digest of this tree ({current.get(key, 'not admitted')})"
        for key, digests in added_digests(before, after).items()
        for digest in digests
        if digest != current.get(key)
    ]
    problems += [
        f"{key}: digest {digest} is used by a published bundle and cannot be removed"
        for key, digests in before.items()
        for digest in digests
        if digest not in after.get(key, []) and digest in published
    ]
    return problems


def release_problems(after: Accepted, current: Mapping[str, str]) -> list[str]:
    problems = []
    for key, digest in current.items():
        platform, _, mode = key.partition(":")
        if digest not in after.get(key, []):
            problems.append(
                f"TPC-DI ETL digest of {platform} in {mode} mode is not accepted ({digest}); run `{ACCEPT_COMMAND}` "
                "in a pull request and let its scale factor 3 evidence pass"
            )
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Guard the accepted TPC-DI ETL digests.")
    parser.add_argument("--root", type=Path, default=CHECKOUT_ROOT, help=argparse.SUPPRESS)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--added", metavar="BASE", help="Print whether the tree adds a digest to BASE.")
    mode.add_argument("--review", metavar="BASE", help="Fail on a digest added or removed against the rules.")
    mode.add_argument("--release", action="store_true", help="Fail if a current digest is not accepted.")
    args = parser.parse_args(argv)
    after = head_accepted(args.root)
    if args.added:
        print("true" if added_digests(base_accepted(args.root, args.added), after) else "false")
        return 0
    if args.release:
        problems = release_problems(after, current_digests())
    else:
        before = base_accepted(args.root, args.review)
        problems = review_problems(before, after, current_digests(), published_digests(args.root))
    for problem in problems:
        print(f"FAIL: {problem}", file=sys.stderr)
    if not problems:
        print("OK: accepted TPC-DI ETL digests")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
