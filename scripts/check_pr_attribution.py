#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pr_open_rest import prohibited_attribution_line


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fail when a pull_request event's title or body carries an agent or service attribution."
    )
    parser.add_argument("event", type=Path, help="Path of the GitHub event payload (GITHUB_EVENT_PATH)")
    args = parser.parse_args(argv)
    event = json.loads(args.event.read_text(encoding="utf-8"))
    pull = event.get("pull_request") or {}
    line = prohibited_attribution_line(pull.get("title"), pull.get("body"))
    if line is None:
        print("No agent or service attribution in the pull request title or body.")
        return 0
    shown = line.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(
        "::error title=Agent attribution in pull request text::The pull request title or body carries a "
        f"prohibited agent or service attribution (AGENTS.md [COMMIT-IDENTITY-001]); remove it: {shown}"
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
