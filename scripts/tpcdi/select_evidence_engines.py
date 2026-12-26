#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from benchbox.core.results.corpus_rule import tpcdi_evidence_key
from benchbox.core.tpcdi.ci_cells import admitted_ci_cells
from benchbox.core.tpcdi.platform_profile import EXECUTION_DATAFRAME
from scripts.publication.check_tpcdi_digest_acceptance import (
    CHECKOUT_ROOT,
    DATA_PATH,
    added_digests,
    base_accepted,
    current_digests,
    head_accepted,
    published_digests,
    review_problems,
)
from scripts.tpcdi.compare_cross_engine import compared_engines


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, encoding="utf-8").stdout


def _split_digests(text: str) -> tuple[dict[str, list[str]], str]:
    try:
        data = json.loads(text)
        accepted = data["tpcdi_etl"].pop("accepted_sql_sha256")
        for key, digests in accepted.items():
            if not isinstance(digests, list) or not all(isinstance(digest, str) for digest in digests):
                raise ValueError(f"{DATA_PATH}: {key} is not a list of digests")
    except (json.JSONDecodeError, KeyError, TypeError, AttributeError) as error:
        raise ValueError(f"{DATA_PATH} is malformed: {error!r}") from error
    return accepted, json.dumps(data, sort_keys=True)


def digest_only_engines(before_text: str, after_text: str) -> list[str] | None:
    before, before_rest = _split_digests(before_text)
    after, after_rest = _split_digests(after_text)
    engines = {tpcdi_evidence_key(*cell.key): (cell.run_platform, cell.execution_mode) for cell in admitted_ci_cells()}
    changed = [key for key in after if after[key] != before.get(key)]
    unknown = sorted(set(changed) - set(engines))
    if unknown:
        raise ValueError(f"{DATA_PATH}: no admitted TPC-DI engine for {', '.join(unknown)}")
    if before_rest != after_rest or set(before) - set(after):
        return None
    current = current_digests()
    for key in changed:
        accepted = before.get(key)
        if (
            accepted is None
            or engines[key][1] != EXECUTION_DATAFRAME
            or current[key] in accepted
            or after[key] != [*accepted, current[key]]
        ):
            return None
    selected = [engines[key][0] for key in changed]
    if not selected:
        raise ValueError(f"{DATA_PATH} changed, but it adds no digest, so no engine is selected")
    return selected


def required_ci_runs_it(root: Path, base: str) -> bool:
    before, after = base_accepted(root, base), head_accepted(root)
    if not added_digests(before, after):
        return False
    problems = review_problems(before, after, current_digests(), published_digests(root))
    if problems:
        raise ValueError("; ".join(problems))
    return True


def evidence_engines(root: Path, base: str | None, advisory: bool = False) -> list[str]:
    if not base:
        return compared_engines()
    if advisory and required_ci_runs_it(root, base):
        print("This pull request adds a digest, so required CI runs its evidence.", file=sys.stderr)
        return []
    changed = _git(root, "diff", "--no-renames", "--name-only", "-z", base, "HEAD").split("\0")
    changed = [path for path in changed if path]
    if DATA_PATH not in changed:
        return compared_engines()
    selected = digest_only_engines(
        _git(root, "show", f"{base}:{DATA_PATH}"), (root / DATA_PATH).read_text(encoding="utf-8")
    )
    return selected if selected is not None and changed == [DATA_PATH] else compared_engines()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="List the engines that TPC-DI evidence runs against DuckDB.")
    parser.add_argument("--base", help="Commit the pull request was merged onto; without it every engine runs.")
    parser.add_argument(
        "--advisory", action="store_true", help="Select nothing when required CI runs this pull request's evidence."
    )
    parser.add_argument("--root", type=Path, default=CHECKOUT_ROOT, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        selected = evidence_engines(args.root, args.base, args.advisory)
    except ValueError as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1
    print(json.dumps(selected))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
