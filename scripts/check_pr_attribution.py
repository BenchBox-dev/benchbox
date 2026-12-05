#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import trunk_red_disarm
import trunk_revert
from pr_open_rest import prohibited_attribution_line


def main(argv: Sequence[str] | None = None, run: trunk_revert.Runner = trunk_revert.live_run) -> int:
    parser = argparse.ArgumentParser(
        description="Fail when a pull_request event's title or body carries an agent or service attribution."
    )
    parser.add_argument("event", type=Path, help="Path of the GitHub event payload (GITHUB_EVENT_PATH)")
    parser.add_argument("--disarm", action="store_true", help="Disable auto-merge of an armed pull request it fails")
    args = parser.parse_args(argv)
    event = json.loads(args.event.read_text(encoding="utf-8"))
    pull = event.get("pull_request") or {}
    line = prohibited_attribution_line(pull.get("title"), pull.get("body"))
    if line is None:
        print("No agent or service attribution in the pull request title or body.")
        return 0
    shown = line.replace("%", "%25")
    print(
        "::error title=Agent attribution in pull request text::The pull request title or body carries a "
        f"prohibited agent or service attribution (AGENTS.md [COMMIT-IDENTITY-001]); remove it: {shown}"
    )
    if args.disarm and pull.get("auto_merge"):
        repo = event["repository"]["full_name"]
        try:
            trunk_red_disarm.disable_auto_merge(run, repo, int(pull["number"]), str(pull["node_id"]))
        except trunk_revert.TrunkError as exc:
            print(f"::error title=Auto-merge still armed::{exc}")
            return 1
        print(
            f"Disabled auto-merge of PR #{pull['number']}; make pr-arm refuses to arm it again until the text is fixed."
        )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
