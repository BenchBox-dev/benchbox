#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

from benchbox.core.results.corpus_rule import tpcdi_evidence_key
from benchbox.core.tpcdi.ci_cells import CiCell, admitted_ci_cells
from benchbox.core.tpcdi.platform_profile import EXECUTION_DATAFRAME
from scripts.publication.check_tpcdi_digest_acceptance import (
    CHECKOUT_ROOT,
    DATA_PATH,
    accepted_digests,
    added_digests,
    current_digests,
    published_digests,
    review_problems,
)
from scripts.tpcdi.compare_cross_engine import compared_engines
from scripts.tpcdi.evidence_rules import changed_paths, engines_for_paths


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, encoding="utf-8").stdout


def _without_digests(text: str) -> str:
    data = json.loads(text)
    del data["tpcdi_etl"]["accepted_sql_sha256"]
    return json.dumps(data, sort_keys=True)


def digest_only_engines(
    before_text: str, after_text: str, current: Mapping[str, str], cells: list[CiCell]
) -> list[str] | None:
    before, after = accepted_digests(before_text), accepted_digests(after_text)
    engines = {tpcdi_evidence_key(*cell.key): cell for cell in cells}
    changed = [key for key in after if after[key] != before.get(key)]
    unknown = sorted(set(changed) - set(engines))
    if unknown:
        raise ValueError(f"{DATA_PATH}: no admitted TPC-DI engine for {', '.join(unknown)}")
    if _without_digests(before_text) != _without_digests(after_text) or set(before) - set(after):
        return None
    for key in changed:
        accepted = before.get(key)
        if (
            accepted is None
            or engines[key].execution_mode != EXECUTION_DATAFRAME
            or current[key] in accepted
            or after[key] != [*accepted, current[key]]
        ):
            return None
    selected = [engines[key].run_platform for key in changed]
    if not selected:
        raise ValueError(f"{DATA_PATH} changed, but it adds no digest, so no engine is selected")
    return selected


def required_ci_runs_it(before_text: str, after_text: str, current: Mapping[str, str], published: set[str]) -> bool:
    before, after = accepted_digests(before_text), accepted_digests(after_text)
    if not added_digests(before, after):
        return False
    problems = review_problems(before, after, current, published)
    if problems:
        raise ValueError("; ".join(problems))
    return True


def select_engines(
    changed: list[str] | None,
    catalogue: tuple[str, str] | None,
    *,
    advisory: bool,
    cells: list[CiCell],
    current: Mapping[str, str],
    published: set[str],
) -> list[str]:
    platforms = [cell.run_platform for cell in cells]
    shared = sorted({platform for platform in platforms if platforms.count(platform) > 1})
    if shared:
        raise ValueError(f"two admitted cells share the run platform {', '.join(shared)}, so one mode would be lost")
    everything = compared_engines(cells)
    if changed is None:
        return everything
    if advisory:
        if catalogue and required_ci_runs_it(*catalogue, current, published):
            print("This pull request adds a digest, so required CI runs its evidence.", file=sys.stderr)
            return []
        return engines_for_paths(changed, everything)
    if catalogue is None or changed != [DATA_PATH]:
        return everything
    selected = digest_only_engines(*catalogue, current, cells)
    return everything if selected is None else selected


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="List the engines that TPC-DI evidence runs against DuckDB.")
    parser.add_argument("--base", help="Commit the pull request was merged onto; without it every engine runs.")
    parser.add_argument(
        "--advisory", action="store_true", help="Select nothing when required CI runs this pull request's evidence."
    )
    parser.add_argument("--root", type=Path, default=CHECKOUT_ROOT, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        changed: list[str] | None = None
        catalogue = None
        if args.base:
            changed = changed_paths(args.base, str(args.root))
            if DATA_PATH in changed:
                before = _git(args.root, "show", f"{args.base}:{DATA_PATH}")
                catalogue = (before, (args.root / DATA_PATH).read_text(encoding="utf-8"))
        selected = select_engines(
            changed,
            catalogue,
            advisory=args.advisory,
            cells=admitted_ci_cells(),
            current=current_digests() if catalogue else {},
            published=published_digests(args.root) if catalogue and args.advisory else set(),
        )
    except ValueError as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1
    print(json.dumps(selected))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
