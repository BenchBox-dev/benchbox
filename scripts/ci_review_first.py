#!/usr/bin/env python3

from __future__ import annotations

import os
import re
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import pr_landing

GATED_BASE_RE = re.compile(r"develop|release/.+")
BLOCKED_PREFIX = "Blocked"
POLL_SECONDS = 60.0
LIMIT_SECONDS = 30 * 60.0


def start_now_reason(env: Mapping[str, str]) -> str | None:
    if env.get("REVIEW_FIRST", "").strip().lower() == "off":
        return "the repository variable CI_REVIEW_FIRST is off"
    if env.get("IS_DRAFT") == "true":
        return "the pull request is a draft"
    if env["HEAD_REPOSITORY"] != env["GITHUB_REPOSITORY"]:
        return "the pull request comes from a fork"
    if not GATED_BASE_RE.fullmatch(env["BASE_REF"]):
        return f"the review does not gate {env['BASE_REF']}"
    if "true" not in env["LONG_JOBS_NEEDED"].split():
        return "this change needs no long job"
    return None


def wait_for_review(
    read_gate: Callable[[], tuple[str, str]],
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[bool, str]:
    deadline = clock() + LIMIT_SECONDS
    while True:
        try:
            state, description = read_gate()
        except pr_landing.LandingError as exc:
            print(f"review-first: {exc}; trying again", flush=True)
            state, description = "", ""
        if state == "success":
            return True, "the review passed"
        if state == "failure" and description.startswith(BLOCKED_PREFIX):
            return False, "the review blocks this commit"
        if clock() >= deadline:
            return True, f"no review verdict within {LIMIT_SECONDS / 60:.0f} minutes"
        sleep(POLL_SECONDS)


def main(
    env: Mapping[str, str] = os.environ,
    run: pr_landing.Runner = pr_landing.live_run,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    reason = start_now_reason(env)
    if reason is not None:
        print(f"review-first: starting the long jobs: {reason}")
        return 0

    def read_gate() -> tuple[str, str]:
        return pr_landing.live_review_gate(run, env["GITHUB_REPOSITORY"], env["HEAD_SHA"])

    start, reason = wait_for_review(read_gate, sleep, clock)
    if start:
        print(f"review-first: starting the long jobs: {reason}")
        return 0
    print(
        f"::error::review-first: {reason}, so the long jobs did not run. Push a fix, or if the finding is settled "
        f"without one, run: gh run rerun {env['GITHUB_RUN_ID']} --failed --repo {env['GITHUB_REPOSITORY']}"
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
