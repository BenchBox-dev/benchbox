#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml
from seed_addition_guard import added_globs, await_verifier, gh_runs, unread_additions

CI_WORKFLOW = ".github/workflows/ci.yml"
ATTESTING_JOB = "results-data"
GATED_BASES = ("develop",)
SEED_BRANCH = re.compile(r"chore/seed-corpus-[0-9]{8}-[1-9][0-9]*")


def attested(run: Mapping[str, Any], repository_id: int, jobs: Sequence[Mapping[str, Any]]) -> bool:
    if run.get("event") != "pull_request" or run.get("path") != CI_WORKFLOW:
        return False
    if run.get("head_repository", {}).get("id") != repository_id or len(run.get("pull_requests", [])) != 1:
        return False
    named = [job for job in jobs if job.get("name") == ATTESTING_JOB]
    return len(named) == 1 and named[0].get("conclusion") == "success" and named[0].get("head_sha") == run["head_sha"]


def current(run: Mapping[str, Any], repository_id: int, pull: Mapping[str, Any]) -> bool:
    return (
        pull.get("state") == "open"
        and pull["head"]["sha"] == run["head_sha"]
        and pull["head"]["repo"]["id"] == repository_id
        and pull["base"]["repo"]["id"] == repository_id
        and pull["base"]["ref"] in GATED_BASES
    )


ADDING_STATUSES = frozenset({"added", "renamed", "copied"})


def adds_attested_data(pull: Mapping[str, Any], files: Sequence[Mapping[str, Any]], globs: Sequence[str]) -> bool:
    if len(files) < pull.get("changed_files", len(files)):
        return True
    return bool(unread_additions([f["filename"] for f in files if f.get("status") in ADDING_STATUSES], globs))


def should_request_review(
    run: Mapping[str, Any],
    repository_id: int,
    jobs: Sequence[Mapping[str, Any]],
    pull: Mapping[str, Any],
    files: Sequence[Mapping[str, Any]],
    globs: Sequence[str],
) -> bool:
    return (
        attested(run, repository_id, jobs)
        and current(run, repository_id, pull)
        and adds_attested_data(pull, files, globs)
    )


def seed_draft_shape(pull: Mapping[str, Any], files: Sequence[Mapping[str, Any]]) -> bool:
    return (
        SEED_BRANCH.fullmatch(pull["head"]["ref"]) is not None
        and pull.get("changed_files") == len(files)
        and all(f.get("status") in ("added", "modified") for f in files)
    )


def gh_json(path: str, paginate: bool = False) -> Any:
    command = ["gh", "api", *(["--paginate", "--slurp"] if paginate else []), path]
    return json.loads(subprocess.run(command, check=True, capture_output=True, encoding="utf-8").stdout)


def flatten(pages: Sequence[Any], key: str | None = None) -> list[Any]:
    return [item for page in pages for item in (page[key] if key else page)]


def main(
    argv: Sequence[str] | None = None,
    fetch: Callable[..., Any] = gh_json,
    dispatch: Callable[[Sequence[str]], Any] = lambda command: subprocess.run(command, check=True),
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    parser = argparse.ArgumentParser(
        description="Dispatch review-verdict once results-data succeeds on a data PR head."
    )
    parser.add_argument("--event", type=Path, required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--policy", type=Path, default=Path(".github/review.yml"))
    args = parser.parse_args(argv)

    payload = json.loads(args.event.read_text(encoding="utf-8"))
    run = payload["workflow_run"]
    repository_id = payload["repository"]["id"]
    if len(run.get("pull_requests", [])) != 1:
        print("No single pull request is attached to the run.")
        return 0
    number = run["pull_requests"][0]["number"]
    repo = args.repository
    jobs = flatten(
        fetch(f"repos/{repo}/actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs", paginate=True), "jobs"
    )
    pull = fetch(f"repos/{repo}/pulls/{number}")
    files = flatten(fetch(f"repos/{repo}/pulls/{number}/files", paginate=True))
    policy = yaml.safe_load(args.policy.read_text(encoding="utf-8"))
    if not should_request_review(run, repository_id, jobs, pull, files, added_globs(policy, ATTESTING_JOB)):
        print("The run does not show results-data succeeding on the current head of an add-only data pull request.")
        return 0
    if pull.get("draft"):
        if run["pull_requests"][0].get("base", {}).get("sha") != pull["base"]["sha"]:
            print("CI did not verify the current pull request base; leaving draft untouched.")
            return 0
        if not seed_draft_shape(pull, files) or not await_verifier(
            repo,
            pull["head"]["sha"],
            pull["base"]["sha"],
            gh_runs,
            sleep,
        ):
            print(
                "The draft is not a complete seed the intake verifier passed on this head; its author marks it ready."
            )
            return 0
        fresh = fetch(f"repos/{repo}/pulls/{number}")
        if (
            not current(run, repository_id, fresh)
            or not fresh.get("draft")
            or fresh["base"]["sha"] != pull["base"]["sha"]
            or fresh["head"]["ref"] != pull["head"]["ref"]
        ):
            print("Seed pull request changed during verification; leaving it untouched.")
            return 0
        dispatch(["gh", "pr", "ready", str(number), "--repo", repo])
    dispatch(
        [
            "gh",
            "workflow",
            "run",
            "review-verdict.yml",
            "--repo",
            repo,
            "--ref",
            "develop",
            "-f",
            f"pr={number}",
            "-f",
            f"head={run['head_sha']}",
            "-f",
            "reason=results-data succeeded on the current head",
        ]
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
