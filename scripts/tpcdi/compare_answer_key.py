#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from benchbox.core.tpcdi.sources.answer_key import build_answer_key, write_answer_key
from benchbox.core.tpcdi.sources.answer_key_compare import Comparison, compare_answer_key

MANIFEST = "_datagen_manifest.json"


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build the TPC-DI answer key from a staging directory's source files and diff it, row by "
        "row, against the *_audit.csv files the generator wrote."
    )
    parser.add_argument("staging", type=Path, help="TPC-DI staging directory (Batch1..Batch3 and top-level files)")
    parser.add_argument(
        "--scale-factor",
        type=float,
        help=f"Scale factor; default is read from {MANIFEST} in the staging directory",
    )
    parser.add_argument("--write-key", type=Path, help="also write the built answer key in the generator's layout here")
    parser.add_argument("--json", type=Path, help="write the full report as JSON here")
    return parser.parse_args(argv)


def scale_factor_of(staging: Path, requested: float | None) -> float:
    if requested is not None:
        return requested
    manifest = staging / MANIFEST
    try:
        recorded = json.loads(manifest.read_text(encoding="utf-8"))
        return float(recorded.get("source", {}).get("generator_audit_scale_factor", recorded["scale_factor"]))
    except (OSError, ValueError, KeyError) as error:
        raise SystemExit(f"cannot read scale_factor from {manifest}: {error}; pass --scale-factor") from None


def report(comparison: Comparison) -> None:
    for mismatch in comparison.mismatches:
        label = "APPROVED" if mismatch.approved else "MISMATCH"
        print(
            f"{label}\t{mismatch.file}\t{mismatch.data_set}\tbatch={mismatch.batch}\t{mismatch.attribute}"
            f"\tgenerated={mismatch.generated_value}\tbuilt={mismatch.built_value}"
        )
    print(
        f"files={comparison.files_compared} rows={comparison.rows_compared} "
        f"byte_identical_files={comparison.byte_identical_files} mismatches={len(comparison.mismatches)} "
        f"approved_corrections={len(comparison.approved)} unexpected={len(comparison.unexpected)}"
    )


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    key = build_answer_key(args.staging, scale_factor_of(args.staging, args.scale_factor))
    if args.write_key is not None:
        write_answer_key(key, args.write_key)
    comparison = compare_answer_key(args.staging, key)
    report(comparison)
    if args.json is not None:
        args.json.write_text(
            json.dumps(
                {
                    "staging": str(args.staging),
                    "files": comparison.files_compared,
                    "rows": comparison.rows_compared,
                    "byte_identical_files": comparison.byte_identical_files,
                    "mismatches": [mismatch.as_record() for mismatch in comparison.mismatches],
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    return 1 if comparison.unexpected else 0


if __name__ == "__main__":
    sys.exit(main())
