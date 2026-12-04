#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime
from typing import Callable

CLI_DESCRIPTION = (
    "Aggregate one merge unit's job results into a single pass/fail.\n"
    "\n"
    "Used by the always-reporting unit result jobs in ``ci.yml``. Feed it the\n"
    "``toJson(needs)`` of the result job and one ``--expect NAME=true|false`` per\n"
    "gated job:\n"
    "\n"
    "* ``NAME=true``: the job was required; its result must be ``success``.\n"
    "* ``NAME=false``: the job was not required; its result must be ``skipped``\n"
    "  (or ``success`` when it ran anyway).\n"
    "\n"
    "A skipped required job is a failure, not a pass, so a path filter or a broken\n"
    "``if:`` can never silently green a tier. ``--always NAME`` marks jobs that\n"
    "must succeed on every run. ``--must-succeed`` is a synonym kept for\n"
    "readability. Any ``failure`` result always fails.\n"
    "\n"
    "A ``cancelled`` upstream is not a failure: it means a newer run superseded\n"
    "this one (``ci.yml`` cancels in-progress runs), so the aggregate must\n"
    "conclude cancelled rather than leave a red check on the commit. The\n"
    "``ci.yml`` aggregate steps map a cancelled-only outcome to\n"
    "``SUPERSEDED_EXIT_CODE`` and cancel their own run, which flips the aggregate\n"
    "job's conclusion from failure to cancelled. Any ``failure`` alongside a\n"
    "cancellation still fails the unit.\n"
    "\n"
    "A name written ``JOB.CHECK`` reads one check inside a job that runs several:\n"
    "its result is the job's ``CHECK`` output (``success``, ``failure`` or\n"
    "``skipped``). The job's own result is then ignored, so one check's failure\n"
    "fails only the unit that names it. A cancelled or skipped job passes that\n"
    "result to each of its checks, and an absent or unknown output is ``missing``,\n"
    "which never passes.\n"
    "\n"
    "When an upstream is cancelled and ``GITHUB_TOKEN`` (or ``GH_TOKEN``) is set,\n"
    "the run's jobs are read from the Actions API and each cancelled job is given\n"
    "a cause. A job that waited ``--job-limit-minutes`` without ever getting a\n"
    "runner, or that ran to the limit, was not superseded: the unit fails and\n"
    "names the cause (rerun advice, or the step it stopped in). Everything else\n"
    "stays a supersede cancellation.\n"
    ""
)

DEFAULT_JOB_LIMIT_MINUTES = 15
LIMIT_TOLERANCE_SECONDS = 60
JOBS_PAGE_SIZE = 100
JOBS_MAX_PAGES = 10
API_TIMEOUT_SECONDS = 20

OK_WHEN_NOT_REQUIRED = {"skipped", "success"}

SUPERSEDED_EXIT_CODE = 3

CHECK_SEPARATOR = "."
CHECK_RESULTS = {"success", "failure", "skipped"}
JOB_RESULTS_INHERITED_BY_CHECKS = {"cancelled", "skipped"}


def split_checks(needs: dict[str, dict], names: list[str]) -> dict[str, dict]:
    checked = [name for name in names if CHECK_SEPARATOR in name]
    multi_check_jobs = {name.partition(CHECK_SEPARATOR)[0] for name in checked}
    resolved = {job: info for job, info in needs.items() if job not in multi_check_jobs}
    for name in checked:
        job, _, check = name.partition(CHECK_SEPARATOR)
        if job not in needs:
            continue
        job_result = str(needs[job].get("result", ""))
        if job_result in JOB_RESULTS_INHERITED_BY_CHECKS:
            result = job_result
        else:
            reported = str((needs[job].get("outputs") or {}).get(check, ""))
            result = reported if reported in CHECK_RESULTS else "missing"
        resolved[name] = {"result": result}
    return resolved


def _parse_time(value: object) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _seconds_between(start: object, end: object) -> float | None:
    first, last = _parse_time(start), _parse_time(end)
    if first is None or last is None:
        return None
    return (last - first).total_seconds()


def _stopped_step(job: dict) -> str | None:
    steps = job.get("steps") or []
    for step in steps:
        if step.get("conclusion") == "cancelled":
            return str(step.get("name"))
    for step in steps:
        if step.get("status") == "in_progress":
            return str(step.get("name"))
    return None


def classify_cancelled_job(job: dict, limit_minutes: int) -> tuple[str, str]:
    limit_seconds = limit_minutes * 60 - LIMIT_TOLERANCE_SECONDS
    name = str(job.get("name", "?"))
    never_started = not job.get("runner_name") and not (job.get("steps") or [])
    if never_started:
        waited = _seconds_between(job.get("created_at"), job.get("completed_at"))
        if waited is not None and waited >= limit_seconds:
            return "runner-never-acquired", (
                f"{name}: no runner was assigned within {limit_minutes} minutes and the job was cancelled "
                "(runner capacity, not a code failure); rerun the failed jobs"
            )
        return "superseded", f"{name}: cancelled before a runner started (superseded)"
    ran = _seconds_between(job.get("started_at"), job.get("completed_at"))
    if ran is not None and ran >= limit_seconds:
        step = _stopped_step(job)
        where = f"step {step!r}" if step else "an unrecorded step"
        return "exceeded-limit", f"{name}: exceeded the {limit_minutes}-minute job limit and was cancelled in {where}"
    return "superseded", f"{name}: cancelled while running (superseded)"


def fetch_run_jobs(api_url: str, repository: str, run_id: str, token: str) -> list[dict]:
    jobs: list[dict] = []
    for page in range(1, JOBS_MAX_PAGES + 1):
        url = f"{api_url}/repos/{repository}/actions/runs/{run_id}/jobs?filter=latest&per_page={JOBS_PAGE_SIZE}&page={page}"
        request = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        with urllib.request.urlopen(request, timeout=API_TIMEOUT_SECONDS) as response:
            batch = json.load(response).get("jobs", [])
        jobs.extend(batch)
        if len(batch) < JOBS_PAGE_SIZE:
            break
    return jobs


def jobs_from_environment() -> list[dict] | None:
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    repository = os.environ.get("GITHUB_REPOSITORY")
    run_id = os.environ.get("GITHUB_RUN_ID")
    if not (token and repository and run_id):
        return None
    api_url = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    try:
        return fetch_run_jobs(api_url, repository, run_id, token)
    except (urllib.error.URLError, OSError, ValueError):
        return None


def cancellation_causes(jobs: list[dict] | None, limit_minutes: int) -> list[tuple[str, str]]:
    if not jobs:
        return []
    return [classify_cancelled_job(job, limit_minutes) for job in jobs if job.get("conclusion") == "cancelled"]


def evaluate(needs: dict[str, dict], expectations: dict[str, bool], always: list[str]) -> tuple[list[str], list[str]]:
    problems: list[str] = []
    cancelled: list[str] = []

    for name, info in sorted(needs.items()):
        result = str(info.get("result", ""))
        if result == "failure":
            problems.append(f"{name}=failure")
        elif result == "cancelled":
            cancelled.append(f"{name}=cancelled")

    for name in always:
        result = str(needs.get(name, {}).get("result", "missing"))
        if result == "cancelled":
            continue
        if result != "success":
            problems.append(f"{name}={result} (must succeed on every run)")

    for name, required in sorted(expectations.items()):
        if name not in needs:
            problems.append(f"{name}: not in needs (job missing from the result job's needs list)")
            continue
        result = str(needs[name].get("result", ""))
        if result == "cancelled":
            continue
        if required and result != "success":
            problems.append(f"{name}={result} (required for this change; expected success)")
        elif not required and result not in OK_WHEN_NOT_REQUIRED:
            problems.append(f"{name}={result} (not required; expected skipped or success)")

    seen = set()
    unique = []
    for problem in problems:
        if problem not in seen:
            seen.add(problem)
            unique.append(problem)
    return unique, cancelled


def parse_expectation(text: str) -> tuple[str, bool]:
    name, _, value = text.partition("=")
    value = value.strip().lower()
    if not name or value not in {"true", "false"}:
        raise argparse.ArgumentTypeError(f"expected NAME=true|false, got {text!r}")
    return name.strip(), value == "true"


def main(argv: list[str] | None = None, jobs_source: Callable[[], list[dict] | None] = jobs_from_environment) -> int:
    parser = argparse.ArgumentParser(description=CLI_DESCRIPTION)
    parser.add_argument("--unit", required=True, help="Unit name, used only in messages")
    parser.add_argument("--needs", required=True, help="toJson(needs) of the result job")
    parser.add_argument("--expect", action="append", default=[], type=parse_expectation, metavar="NAME=BOOL")
    parser.add_argument("--always", action="append", default=[], metavar="NAME")
    parser.add_argument("--job-limit-minutes", type=int, default=DEFAULT_JOB_LIMIT_MINUTES)
    args = parser.parse_args(argv)

    try:
        needs = json.loads(args.needs)
    except json.JSONDecodeError as exc:
        print(f"{args.unit}: needs is not valid JSON: {exc}", file=sys.stderr)
        return 1
    if not isinstance(needs, dict):
        print(f"{args.unit}: needs must be a JSON object", file=sys.stderr)
        return 1

    names = [name for name, _ in args.expect] + list(args.always)
    needs = split_checks(needs, names)
    problems, cancelled = evaluate(needs, dict(args.expect), list(args.always))
    if cancelled and not problems:
        causes = cancellation_causes(jobs_source(), args.job_limit_minutes)
        problems.extend(detail for kind, detail in causes if kind != "superseded")
    if problems:
        print(f"{args.unit}: FAILED")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    if cancelled:
        print(f"{args.unit}: CANCELLED (not failed): an upstream job was cancelled,")
        print("usually because a newer run superseded this one; the workflow cancels")
        print("its own run so this aggregate concludes cancelled instead of failed.")
        for name in cancelled:
            print(f"  - {name}")
        return SUPERSEDED_EXIT_CODE
    ran = sorted(name for name, info in needs.items() if info.get("result") == "success")
    print(f"{args.unit}: ok ({len(ran)} job(s) succeeded, rest skipped as expected)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
