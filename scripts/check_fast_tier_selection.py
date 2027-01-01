from __future__ import annotations

import argparse
import json
from pathlib import Path

from scripts.fast_tier_calibration import write_head_ids

LISTED_IDS = 50


def read_ids(path: Path) -> tuple[set[str], set[str]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    return set(payload["collected"]), set(payload["deselected"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare the fast tests that ran with a collection of every test file."
    )
    parser.add_argument("--selected", type=Path, required=True)
    parser.add_argument("--full-dir", type=Path, required=True)
    parser.add_argument("--full-parts", type=int, required=True)
    args = parser.parse_args(argv)

    parts = sorted(args.full_dir.glob("*.json"))
    if len(parts) != args.full_parts or not args.selected.is_file():
        print(
            f"::error::Cannot compare the fast-tier selection: found {len(parts)} of {args.full_parts} full collection "
            f"files, and the fast run's ids {'exist' if args.selected.is_file() else 'are missing'}."
        )
        return 1

    full_selected: set[str] = set()
    full_deselected: set[str] = set()
    for part in parts:
        collected, deselected = read_ids(part)
        full_selected |= collected
        full_deselected |= deselected

    selected, run_deselected = read_ids(args.selected)
    write_head_ids(args.selected, selected, run_deselected | full_deselected)

    missing = sorted(full_selected - selected)
    unexpected = sorted(selected - full_selected)
    for label, ids in (("missing from", missing), ("only in", unexpected)):
        for nodeid in ids[:LISTED_IDS]:
            print(f"{label} the fast run: {nodeid}")
    if missing or unexpected:
        print(
            f"::error::The fast run differs from a collection of every test file: {len(missing)} test(s) missing, "
            f"{len(unexpected)} unexpected. Write the fast marker in the test file itself."
        )
        return 1
    print(f"The fast run selected the same {len(selected)} tests as a collection of every test file.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
