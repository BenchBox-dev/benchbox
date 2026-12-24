#!/usr/bin/env python3

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pr_landing

Runner = Callable[[list[str]], tuple[int, str]]

DEVELOP_COMMIT_LIMIT = 100
FILE_NAMES_JQ = ".filename, (.previous_filename // empty)"
LATEST_CI_RUN_JQ = r'[.workflow_runs[] | select(.display_title != "CI (text edit)") | .created_at] | max // empty'


def _lines(run: Runner, command: list[str], what: str) -> list[str]:
    code, out = run(command)
    if code != 0:
        raise pr_landing.LandingError(f"cannot {what}: {out.strip()[:200]}")
    return [line for line in out.splitlines() if line.strip()]


def tested_at(run: Runner, repo: str, head: str) -> str | None:
    stamps = _lines(
        run,
        [
            "gh",
            "api",
            "--paginate",
            "--jq",
            LATEST_CI_RUN_JQ,
            f"repos/{repo}/actions/workflows/ci.yml/runs?event=pull_request&head_sha={head}&per_page=100",
        ],
        f"read the CI runs of {head[:9]}",
    )
    return max(stamps) if stamps else None


def shared_develop_changes(
    run: Runner, repo: str, number: int, head: str, base: str
) -> tuple[str | None, list[str], list[str]]:
    since = tested_at(run, repo, head)
    if since is None:
        return None, [], []
    commits = _lines(
        run,
        [
            "gh",
            "api",
            "--jq",
            ".[].sha",
            f"repos/{repo}/commits?sha={base}&since={since}&per_page={DEVELOP_COMMIT_LIMIT}",
        ],
        f"list the {base} commits after {since}",
    )
    if not commits:
        return since, [], []
    if len(commits) >= DEVELOP_COMMIT_LIMIT:
        return since, [], [f"at least {DEVELOP_COMMIT_LIMIT} commits"]
    pr_files = set(
        _lines(
            run,
            ["gh", "api", "--paginate", "--jq", f".[] | {FILE_NAMES_JQ}", f"repos/{repo}/pulls/{number}/files"],
            f"list the files changed by PR #{number}",
        )
    )
    develop_files: set[str] = set()
    for sha in commits:
        develop_files.update(
            _lines(
                run,
                ["gh", "api", "--paginate", "--jq", f".files[] | {FILE_NAMES_JQ}", f"repos/{repo}/commits/{sha}"],
                f"list the files of {base} commit {sha[:9]}",
            )
        )
    return since, sorted(develop_files & pr_files), []


def stale_base_refusals(run: Runner, repo: str, number: int, head: str, base: str) -> list[str]:
    since, files, unbounded = shared_develop_changes(run, repo, number, head, base)
    if since is None:
        return [f"no CI run is recorded for {head[:9]}, so the base it was tested on cannot be established"]
    if not files and not unbounded:
        return []
    if files:
        named = ", ".join(files[:8]) + (f" and {len(files) - 8} more" if len(files) > 8 else "")
        reason = f"{base} changed files this PR also changes after its CI run began at {since}: {named}"
    else:
        reason = f"{base} gained {unbounded[0]} after this PR's CI run began at {since}, too many to compare"
    close = ["gh", "pr", "close", str(number), "--repo", repo]
    reopen = ["gh", "pr", "reopen", str(number), "--repo", repo]
    code, out = run(close)
    if code != 0:
        return [f"{reason}; starting CI on a fresh merge ref failed at `gh pr close`: {out.strip()[:200]}"]
    code, out = run(reopen)
    if code != 0:
        code, out = run(reopen)
    if code != 0:
        return [
            f"{reason}; the PR was closed to start CI on a fresh merge ref and could not be reopened, "
            f"run gh pr reopen {number}: {out.strip()[:200]}"
        ]
    return [f"{reason}; started CI on a fresh merge ref, waiting for full CI run on it before arming"]
