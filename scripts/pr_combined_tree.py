#!/usr/bin/env python3

from __future__ import annotations

import json
import re
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pr_landing

Runner = Callable[[list[str]], tuple[int, str]]

TRIGGER_RE = re.compile(
    r"^(benchbox/core/expected_results/(reference_row_counts/|query_generation\.py$)"
    r"|benchbox/utils/datagen_(contract|contract_registry|frozen_history|scale_evidence)\.(py|json)$"
    r"|benchbox/core/tpcds/c_tools\.py$"
    r"|benchbox/core/tpcds_obt/catalog/"
    r"|benchbox/_binaries/)"
)
PIN_FILES = frozenset({"pyproject.toml", "uv.lock"})
PIN_NAME = "benchbox-datagen"
ARTIFACT_PREFIX = "datagen-combined-tree-base"
RECORD_FILE = "merged-base.json"
COMPARE_FILE_LIMIT = 300
FILES_JQ = (
    f'.[] | [.filename, (.previous_filename // ""), ((.patch == null) or (.patch | contains("{PIN_NAME}")))] | @tsv'
)
COMPARE_FILES_JQ = FILES_JQ.replace(".[]", ".files[]", 1)
REFRESH = "run make pr-refresh to merge the current {base} and start CI on the new head"


def is_trigger_path(path: str) -> bool:
    return bool(TRIGGER_RE.match(path))


def _trigger_paths(run: Runner, endpoint: str, jq: str, what: str) -> list[str]:
    code, out = run(["gh", "api", "--paginate", "--jq", jq, endpoint])
    if code != 0:
        raise pr_landing.LandingError(f"cannot {what}: {out.strip()[:200]}")
    rows = [line.split("\t") for line in out.splitlines() if line.strip()]
    if len(rows) >= COMPARE_FILE_LIMIT and "/compare/" in endpoint:
        return [f"at least {COMPARE_FILE_LIMIT} files"]
    found: set[str] = set()
    for row in rows:
        names = [name for name in row[:2] if name]
        pin_moved = len(row) > 2 and row[2] == "true"
        for name in names:
            if is_trigger_path(name) or (name in PIN_FILES and pin_moved):
                found.add(name)
    return sorted(found)


def _recorded_base(run: Runner, repo: str, number: int, head: str) -> tuple[dict | None, str | None]:
    name = f"{ARTIFACT_PREFIX}-{number}-{head}"
    code, out = run(
        [
            "gh",
            "api",
            "--jq",
            r'[.artifacts[] | select(.expired | not)][0] | if . == null then "" '
            r'else "\(.workflow_run.id) \(.workflow_run.head_sha)" end',
            f"repos/{repo}/actions/artifacts?name={name}&per_page=5",
        ]
    )
    if code != 0:
        raise pr_landing.LandingError(f"cannot look up the merged-base record of {head[:9]}: {out.strip()[:200]}")
    fields = out.split()
    if len(fields) != 2 or not fields[0].isdigit() or fields[1] != head:
        return None, None
    with tempfile.TemporaryDirectory(prefix="pr-arm-combined-tree-") as scratch:
        code, out = run(["gh", "run", "download", fields[0], "--repo", repo, "-n", name, "-D", scratch])
        path = Path(scratch) / RECORD_FILE
        if code != 0 or not path.is_file():
            raise pr_landing.LandingError(f"cannot download the merged-base record of {head[:9]}: {out.strip()[:200]}")
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None, f"the merged-base record of {head[:9]} is unreadable"
    if not isinstance(record, dict):
        return None, f"the merged-base record of {head[:9]} is unreadable"
    return record, None


def combined_tree_refusals(run: Runner, repo: str, number: int, head: str, base: str) -> list[str]:
    touched = _trigger_paths(
        run, f"repos/{repo}/pulls/{number}/files", FILES_JQ, f"list the files changed by PR #{number}"
    )
    if not touched:
        return []
    refresh = REFRESH.format(base=base)
    record, problem = _recorded_base(run, repo, number, head)
    sha = str(record.get("base_sha")) if record else ""
    if problem or not record or record.get("base_ref") != base or not re.fullmatch(r"[0-9a-f]{40}", sha):
        return [
            problem
            or f"no datagen-combined-tree merge of {base} is recorded for {head[:9]}, and this PR changes "
            f"{', '.join(touched[:4])}; {refresh}"
        ]
    moved = _trigger_paths(
        run,
        f"repos/{repo}/compare/{sha}...{base}",
        COMPARE_FILES_JQ,
        f"compare {base} with the merged base {sha[:9]}",
    )
    if not moved:
        return []
    named = ", ".join(moved[:8]) + (f" and {len(moved) - 8} more" if len(moved) > 8 else "")
    return [
        f"{base} changed datagen reference, contract or pin paths after the combined-tree check merged it at "
        f"{sha[:9]}: {named}; this PR changes {', '.join(touched[:4])}, so the check no longer covers the "
        f"combination; {refresh}"
    ]


def main(argv: list[str]) -> int:
    if argv != ["paths"]:
        print("usage: pr_combined_tree.py paths < changed-files", file=sys.stderr)
        return 2
    return 0 if any(is_trigger_path(line.strip()) for line in sys.stdin) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
