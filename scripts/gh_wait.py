#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gh_conditional
import gh_transient
import pr_arm
import pr_landing
import trunk_revert

CLI_DESCRIPTION = "Wait until a pull request is merged or closed, or a trunk run on a commit has completed."

PR_STATES = ("merged", "closed")
TRUNK_STATES = ("completed",)
REPOSITORY_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
SHA_RE = re.compile(r"[0-9a-f]{40}")
DEFAULT_WAIT_MINUTES = 30
REACHED_EXIT = 0
ERROR_EXIT = 1
TIMEOUT_EXIT = 2
TRANSIENT_EXIT = 4
PENDING = "pending"
TIMEOUT = "timeout"
ERROR = "error"
TRANSIENT = "transient"
NOT_LISTED = "not-listed"

Runner = Callable[[list[str]], tuple[int, str]]


class Observation(NamedTuple):
    state: str
    sha: str = ""
    conclusion: str = ""
    done: bool = False
    ok: bool = True


class WaitError(Exception):
    pass


def result_line(state: str, target: str, sha: str = "", conclusion: str = "") -> str:
    return f"gh-wait: state={state} target={target} sha={sha} conclusion={conclusion}"


def _read_json(run: Runner, endpoint: str, what: str) -> object:
    code, out = run(["gh", "api", endpoint])
    if code != 0:
        raise WaitError(f"{what} could not be read: {out.strip()}")
    try:
        return json.loads(out)
    except ValueError as exc:
        raise WaitError(f"{what} is unreadable: {exc}") from exc


def observe_pull_request(run: Runner, repo: str, number: str, wanted: str) -> Observation:
    body = _read_json(run, f"repos/{repo}/pulls/{number}", f"PR #{number}")
    if not isinstance(body, dict) or not isinstance(body.get("state"), str):
        raise WaitError(f"PR #{number} is unreadable: no state")
    if body.get("merged"):
        return Observation("merged", str(body.get("merge_commit_sha") or ""), "merged", True)
    if body["state"] == "closed":
        return Observation("closed", "", "unmerged", True, wanted == "closed")
    return Observation(body["state"])


def observe_trunk(run: Runner, repo: str, sha: str) -> Observation:
    endpoint = (
        f"repos/{repo}/actions/workflows/{trunk_revert.TRUNK_WORKFLOW}/runs"
        f"?branch={trunk_revert.BASE_BRANCH}&head_sha={sha}&per_page=100"
    )
    body = _read_json(run, endpoint, f"{trunk_revert.TRUNK_WORKFLOW} runs for {sha[:9]}")
    runs = body.get("workflow_runs") if isinstance(body, dict) else None
    if not isinstance(runs, list):
        raise WaitError(f"{trunk_revert.TRUNK_WORKFLOW} runs for {sha[:9]} are unreadable")
    if not runs:
        return Observation(NOT_LISTED, sha)
    newest = max(runs, key=lambda item: (str(item.get("created_at") or ""), int(item.get("id") or 0)))
    status = str(newest.get("status") or "")
    if status == "completed":
        return Observation("completed", sha, str(newest.get("conclusion") or ""), True)
    return Observation(status or PENDING, sha)


def wait(
    observe: Callable[[], Observation],
    target: str,
    budget: gh_transient.Budget,
    interval: float = pr_arm.WAIT_INTERVAL_SECONDS,
) -> tuple[int, str]:
    last = Observation(PENDING)
    problem = ""
    while True:
        try:
            last, problem = observe(), ""
        except WaitError as exc:
            reason = str(exc)
            if not gh_transient.is_transient(reason) and not gh_transient.waiting_on(reason):
                return ERROR_EXIT, result_line(ERROR, target, conclusion=_one_line(reason))
            problem = reason
        if last.done and not problem:
            return (REACHED_EXIT if last.ok else ERROR_EXIT), result_line(last.state, target, last.sha, last.conclusion)
        if budget.remaining() <= 0:
            if problem:
                return TRANSIENT_EXIT, result_line(TRANSIENT, target, last.sha, _one_line(problem))
            return TIMEOUT_EXIT, result_line(TIMEOUT, target, last.sha, last.state)
        budget.sleep(min(interval, budget.remaining()))


def _one_line(text: str) -> str:
    return " ".join(text.split())[:160].replace(" ", "_")


def _environment_selection(env: Mapping[str, str]) -> dict[str, str | None]:
    return {
        "pr": env.get("GH_WAIT_PR") or None,
        "trunk_sha": env.get("GH_WAIT_TRUNK_SHA") or None,
        "for": env.get("GH_WAIT_FOR") or None,
        "repo": env.get("GH_WAIT_REPO") or None,
        "wait": env.get("GH_WAIT_WAIT") or None,
    }


def main(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    run: Runner = pr_landing.live_run,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    selected = _environment_selection(os.environ if env is None else env)
    parser = argparse.ArgumentParser(description=CLI_DESCRIPTION)
    parser.add_argument("--pr", default=selected["pr"], help="pull request number")
    parser.add_argument(
        "--trunk-sha", default=selected["trunk_sha"], help="full commit SHA whose trunk run to wait for"
    )
    parser.add_argument("--for", dest="wanted", default=selected["for"])
    parser.add_argument("--repo", default=selected["repo"] or pr_arm.REPOSITORY)
    parser.add_argument(
        "--wait-minutes",
        default=selected["wait"],
        help=f"stop waiting after this many minutes (1-{pr_arm.WAIT_MAX_MINUTES}); default {DEFAULT_WAIT_MINUTES}",
    )
    args = parser.parse_args(argv)
    try:
        if not REPOSITORY_RE.fullmatch(args.repo):
            raise ValueError(f"REPO must be owner/name, got {args.repo!r}")
        if (args.pr is None) == (args.trunk_sha is None):
            raise ValueError("name exactly one of PR=<number> or SHA=<40-hex sha>")
        if args.pr is not None and (not re.fullmatch(r"[1-9][0-9]*", args.pr) or args.wanted not in PR_STATES):
            raise ValueError("PR=<number> needs a whole PR number and FOR=merged or FOR=closed")
        if args.trunk_sha is not None and (not SHA_RE.fullmatch(args.trunk_sha) or args.wanted not in TRUNK_STATES):
            raise ValueError("SHA=<sha> needs a full 40-hex commit SHA and FOR=completed")
        minutes = pr_arm.wait_minutes(args.wait_minutes) or DEFAULT_WAIT_MINUTES
    except ValueError as exc:
        print(f"gh-wait: {exc}", file=sys.stderr)
        print(result_line(ERROR, "none", conclusion=_one_line(str(exc))))
        return ERROR_EXIT
    budget = gh_transient.Budget(minutes * 60.0, clock=clock, sleep=sleep)
    reads = gh_conditional.ConditionalReads(gh_transient.RetryingRunner(run, budget))
    if args.pr is not None:
        target = f"pr:{args.pr}"

        def observe() -> Observation:
            return observe_pull_request(reads, args.repo, args.pr, args.wanted)

    else:
        target = f"trunk:{args.trunk_sha}"

        def observe() -> Observation:
            return observe_trunk(reads, args.repo, args.trunk_sha)

    code, line = wait(observe, target, budget)
    print(line)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
