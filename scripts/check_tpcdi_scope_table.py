#!/usr/bin/env python3
from __future__ import annotations

import argparse
import sys

from benchbox.core.tpcdi.scope_table import SCOPE_TABLE_PATH, render_scope_table, scope_table_drift


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Regenerate the TPC-DI scope table or fail when it has drifted")
    parser.add_argument("--write", action="store_true", help="rewrite the committed table instead of checking it")
    args = parser.parse_args(argv)
    if args.write:
        SCOPE_TABLE_PATH.write_text(render_scope_table(), encoding="utf-8")
        print(f"wrote {SCOPE_TABLE_PATH}")
        return 0
    if scope_table_drift() is not None:
        print(
            f"{SCOPE_TABLE_PATH} is out of date; run `uv run -- python scripts/check_tpcdi_scope_table.py --write`",
            file=sys.stderr,
        )
        return 1
    print("TPC-DI scope table is current")
    return 0


if __name__ == "__main__":
    sys.exit(main())
