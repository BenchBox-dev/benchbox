#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import site_inputs_parent

SHA_RE = site_inputs_parent.SHA_RE
TRUNK_BRANCH = site_inputs_parent.TRUNK_BRANCH
QUEUED_STATUSES = ("queued", "pending")
SITE_INPUTS_WORKFLOW = "site-inputs.yml"
TRUNK_COMPLETION_EVENT = "workflow_run"


def trunk_head(repo: str, api_fn: Callable[[Sequence[str]], str] = site_inputs_parent._gh) -> str:
    sha = api_fn(["api", f"repos/{repo}/commits/{TRUNK_BRANCH}", "--jq", ".sha"]).strip()
    if not SHA_RE.match(sha):
        raise site_inputs_parent.ParentResolutionError(f"cannot resolve {TRUNK_BRANCH} head")
    return sha


def queued_trunk_run_ids(repo: str, api_fn: Callable[[Sequence[str]], str] = site_inputs_parent._gh) -> list[int]:
    ids: list[int] = []
    for status in QUEUED_STATUSES:
        raw = api_fn(
            [
                "run",
                "list",
                "--repo",
                repo,
                "--workflow",
                SITE_INPUTS_WORKFLOW,
                "--event",
                TRUNK_COMPLETION_EVENT,
                "--status",
                status,
                "--json",
                "databaseId",
                "--limit",
                "100",
            ]
        )
        try:
            rows = json.loads(raw)
        except ValueError as error:
            raise site_inputs_parent.ParentResolutionError(f"cannot list {SITE_INPUTS_WORKFLOW} runs") from error
        if not isinstance(rows, list):
            raise site_inputs_parent.ParentResolutionError(f"cannot list {SITE_INPUTS_WORKFLOW} runs")
        ids.extend(int(row["databaseId"]) for row in rows if isinstance(row, dict) and "databaseId" in row)
    return ids


def head_will_build(
    repo: str, head: str, trunk_runs_fn: Callable[..., list[dict]] = site_inputs_parent.recent_trunk_runs
) -> bool:
    return any(row.get("headSha") == head for row in trunk_runs_fn(repo, commit=head))


def newer_queued_run(run_id: int, queued_ids: Sequence[int]) -> int | None:
    newer = [queued for queued in queued_ids if queued > run_id]
    return max(newer) if newer else None


def decide_skip(
    core_sha: str, run_id: int, head: str, queued_ids: Sequence[int], head_builds: bool = True
) -> str | None:
    if head == core_sha or not head_builds:
        return None
    newer = newer_queued_run(run_id, queued_ids)
    if newer is None:
        return None
    return (
        f"Skipping site-inputs for {core_sha}: {TRUNK_BRANCH} has moved to {head} "
        f"and newer site-inputs run {newer} is queued for it, so no bundle is built for this commit."
    )


def main(argv: Sequence[str] | None = None, environ: dict[str, str] | None = None) -> int:
    env = os.environ if environ is None else environ
    parser = argparse.ArgumentParser(description="Skip a site-inputs run superseded by a newer queued run.")
    parser.add_argument("--core-sha", required=True)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--repo", default=env.get("REPO", env.get("GITHUB_REPOSITORY", "")))
    args = parser.parse_args(argv)
    if not SHA_RE.match(args.core_sha) or not args.repo:
        print("site-inputs supersede check needs a full core SHA and a repository", file=sys.stderr)
        return 1
    try:
        head = trunk_head(args.repo)
        message = decide_skip(
            args.core_sha,
            args.run_id,
            head,
            queued_trunk_run_ids(args.repo),
            head_will_build(args.repo, head),
        )
    except site_inputs_parent.ParentResolutionError as error:
        print(str(error), file=sys.stderr)
        return 1
    skip = message is not None
    print(message or f"Building site-inputs for {args.core_sha}: no newer queued run supersedes it.")
    output = env.get("GITHUB_OUTPUT", "")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(f"skip={'true' if skip else 'false'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
