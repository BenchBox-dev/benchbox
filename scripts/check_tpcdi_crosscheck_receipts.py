#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from benchbox.core.tpcdi.crosscheck import (
    GitRevision,
    WorkTree,
    admitted_receipt_engines,
    check_receipts,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Require a passing SF0.01 cross-check receipt for each admitted container engine with no CI cell "
        "whose golden-corpus TPC-DI render or image pin changed against the base"
    )
    parser.add_argument(
        "--base",
        default=os.environ.get("BASE_REF") or None,
        help="base revision, default $BASE_REF; without it every admitted container engine with no CI cell is checked",
    )
    args = parser.parse_args(argv)
    engines = admitted_receipt_engines()
    base = GitRevision(REPO_ROOT, args.base) if args.base else None
    failures = check_receipts(WorkTree(REPO_ROOT), base, engines)
    if failures:
        print("TPC-DI container cross-check receipts are missing or stale:", file=sys.stderr)
        for failure in failures:
            print(f"  {failure}", file=sys.stderr)
        return 1
    print(
        f"TPC-DI container cross-check receipts: {len(engines)} admitted container engine(s) "
        "without a CI cell checked, none missing"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
