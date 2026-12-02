#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from benchbox.core.tpcdi.sources.downsample import DEFAULT_SEED, TARGET_SCALES, downsample


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Downsample verified scale factor 3 DIGen staging into a referentially closed test-scale staging "
        "directory with its own answer key."
    )
    parser.add_argument("source", type=Path, help="verified scale factor 3 DIGen staging directory")
    parser.add_argument("output", type=Path, help="new, empty output directory")
    parser.add_argument("--scale", type=float, required=True, choices=TARGET_SCALES)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    result = downsample(args.source, args.output, args.scale, args.seed)
    print(
        json.dumps(
            {
                "output_dir": str(result.output_dir),
                "target_scale": result.target_scale,
                "seed": result.seed,
                "fraction": result.fraction,
                "customers_kept": result.customers_kept,
                "coverage_customers": result.coverage_customers,
                "customers_total": result.customers_total,
                "manifest_hash": result.manifest_hash,
                "source_manifest_hash": result.source_manifest_hash,
                "file_count": result.file_count,
                "size_bytes": result.size_bytes,
                "row_counts": result.row_counts,
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
