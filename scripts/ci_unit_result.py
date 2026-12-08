#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from typing import Callable, cast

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
    "a cause from its check-run annotations. GitHub's \"exceeded the maximum\n"
    'execution time" and "not acquired by Runner" messages mean the job was not\n'
    "superseded: the unit fails and names the cause (the limit and the step it\n"
    "stopped in, or rerun advice). Everything else, or a failed lookup, stays a\n"
    "supersede cancellation. Only jobs named by a cancelled entry of ``needs`` are\n"
    "considered; ``--job-name NEED=DISPLAY`` gives the display name of a job whose\n"
    "``name:`` differs from its id (matrix suffixes in parentheses are ignored).\n"
    "\n"
    "``--warn-unacquired JOB`` names one exact job (matrix suffix included) whose\n"
    '"not acquired by Runner" cancellation is a warning instead of a failure, but\n'
    "only when the job never ran: no runner id or name and no started step, so\n"
    "code on a leg that did run cannot claim it. A need counts as passed when at\n"
    "least one leg is such a warning, at least one leg succeeded, and every leg is\n"
    "one or the other. Any other cause on that job, and that cause on any other\n"
    "job, still fails the unit.\n"
    ""
)

JOBS_PAGE_SIZE = 100
JOBS_MAX_PAGES = 10
API_TIMEOUT_SECONDS = 20

OK_WHEN_NOT_REQUIRED = {"skipped", "success"}

SUPERSEDED_EXIT_CODE = 3

CHECK_SEPARATOR = "."
CHECK_RESULTS = {"success", "failure", "skipped"}
UNRESOLVED_JOB_RESULTS = {"abandoned", "cancelled"}
JOB_RESULTS_INHERITED_BY_CHECKS = UNRESOLVED_JOB_RESULTS | {"skipped"}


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


EXCEEDED_LIMIT_PATTERN = re.compile(r"exceeded the maximum execution time of (?:(?:(\d+)h)?(\d+)m0s|(\d+) minutes)")
RUNNER_NOT_ACQUIRED_MARKER = "The job was not acquired by Runner of type hosted even after multiple attempts"


def _limit_minutes(match: re.Match[str]) -> int:
    hours, minutes, legacy_minutes = match.groups()
    if legacy_minutes is not None:
        return int(legacy_minutes)
    return int(hours or 0) * 60 + int(minutes)


def _stopped_step(job: dict) -> str | None:
    steps = job.get("steps") or []
    for step in steps:
        if step.get("status") == "in_progress":
            return str(step.get("name"))
    for step in steps:
        if step.get("conclusion") == "cancelled":
            return str(step.get("name"))
    started = [step for step in steps if step.get("started_at")]
    if started:
        return str(started[-1].get("name"))
    return None


def classify_cancelled_job(job: dict) -> tuple[str, str]:
    name = str(job.get("name", "?"))
    messages = [str(message) for message in job.get("annotation_messages") or []]
    for message in messages:
        if RUNNER_NOT_ACQUIRED_MARKER in message:
            return "runner-never-acquired", (
                f"{name}: no runner was acquired (GitHub: {RUNNER_NOT_ACQUIRED_MARKER!r}); "
                "runner capacity, not a code failure; rerun the failed jobs"
            )
    for message in messages:
        match = EXCEEDED_LIMIT_PATTERN.search(message)
        if match:
            step = _stopped_step(job)
            where = f"step {step!r}" if step else "an unrecorded step"
            return (
                "exceeded-limit",
                f"{name}: exceeded the {_limit_minutes(match)}-minute job limit and was cancelled in {where}",
            )
    return "superseded", f"{name}: cancelled (superseded)"


def _api_get(url: str, token: str) -> object:
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(request, timeout=API_TIMEOUT_SECONDS) as response:
        return json.load(response)


def fetch_run_jobs(api_url: str, repository: str, run_id: str, token: str, *, attempt: int | None = None) -> list[dict]:
    route = f"{api_url}/repos/{repository}/actions/runs/{run_id}"
    query = f"{route}/jobs?filter=latest&" if attempt is None else f"{route}/attempts/{attempt}/jobs?"
    jobs: list[dict] = []
    for page in range(1, JOBS_MAX_PAGES + 1):
        url = f"{query}per_page={JOBS_PAGE_SIZE}&page={page}"
        payload = _api_get(url, token)
        if not isinstance(payload, dict):
            return []
        batch = cast(dict[str, object], payload).get("jobs")
        if not isinstance(batch, list):
            return []
        jobs.extend(batch)
        if len(batch) < JOBS_PAGE_SIZE:
            break
    else:
        if attempt is not None:
            return []
    if attempt is not None and any(job.get("run_attempt") != attempt for job in jobs):
        return []
    for job in jobs:
        if job.get("conclusion") != "cancelled":
            continue
        url = f"{api_url}/repos/{repository}/check-runs/{job['id']}/annotations?per_page={JOBS_PAGE_SIZE}"
        try:
            annotations = _api_get(url, token)
        except (urllib.error.URLError, OSError, ValueError):
            continue
        if isinstance(annotations, list):
            job["annotation_messages"] = [str(item.get("message", "")) for item in annotations]
    return jobs


def jobs_from_environment(*, attempt_only: bool = False) -> list[dict] | None:
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    repository = os.environ.get("GITHUB_REPOSITORY")
    run_id = os.environ.get("GITHUB_RUN_ID")
    if not (token and repository and run_id):
        return None
    api_url = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "")
    if attempt_only and (not attempt.isdecimal() or int(attempt) < 1):
        return None
    try:
        return fetch_run_jobs(api_url, repository, run_id, token, attempt=int(attempt) if attempt_only else None)
    except (urllib.error.URLError, OSError, ValueError, KeyError, AttributeError, TypeError):
        return None


def _job_is_named(job_name: str, display: str) -> bool:
    return job_name == display or job_name.startswith((f"{display} (", f"{display} / "))


def _named_jobs(jobs: list[dict] | None, displays: list[str]) -> list[dict]:
    return [job for job in jobs or [] if any(_job_is_named(str(job.get("name", "")), display) for display in displays)]


def _cancelled_named_jobs(jobs: list[dict] | None, displays: list[str]) -> list[dict]:
    return [job for job in _named_jobs(jobs, displays) if job.get("conclusion") == "cancelled"]


def _cleared_by_warnings(jobs: list[dict] | None, display: str, warned: list[dict]) -> bool:
    own = _named_jobs(jobs, [display])
    succeeded = [job for job in own if job.get("conclusion") == "success"]
    return (
        any(job in warned for job in own) and bool(succeeded) and all(job in warned or job in succeeded for job in own)
    )


def cancellation_causes(jobs: list[dict] | None, displays: list[str]) -> list[tuple[str, str]]:
    return [classify_cancelled_job(job) for job in _cancelled_named_jobs(jobs, displays)]


def _never_ran(job: dict) -> bool:
    return (
        not job.get("runner_id")
        and not job.get("runner_name")
        and not any(step.get("started_at") for step in job.get("steps") or [])
    )


def is_warned_unacquired(job: dict, warn_unacquired: list[str]) -> bool:
    return (
        str(job.get("name", "")) in warn_unacquired
        and _never_ran(job)
        and classify_cancelled_job(job)[0] == "runner-never-acquired"
    )


def _warned_abandoned_jobs(jobs: list[dict] | None, displays: list[str], allowlist: list[str]) -> list[dict]:
    return [
        job
        for job in _cancelled_named_jobs(jobs, displays)
        if job.get("runner_id", -1) in (0, None)
        and job.get("runner_name", "?") in ("", None)
        and isinstance(job.get("steps"), list)
        and is_warned_unacquired(job, allowlist)
        and RUNNER_NOT_ACQUIRED_MARKER in (job.get("annotation_messages") or [])
    ]


def parse_job_name(text: str) -> tuple[str, str]:
    need, _, display = text.partition("=")
    if not need or not display:
        raise argparse.ArgumentTypeError(f"expected NEED=DISPLAY, got {text!r}")
    return need.strip(), display.strip()


def evaluate(needs: dict[str, dict], expectations: dict[str, bool], always: list[str]) -> tuple[list[str], list[str]]:
    problems: list[str] = []
    unresolved: list[str] = []

    for name, info in sorted(needs.items()):
        result = str(info.get("result", ""))
        if result == "failure":
            problems.append(f"{name}=failure")
        elif result in UNRESOLVED_JOB_RESULTS:
            unresolved.append(f"{name}={result}")

    for name in always:
        result = str(needs.get(name, {}).get("result", "missing"))
        if result in UNRESOLVED_JOB_RESULTS:
            continue
        if result != "success":
            problems.append(f"{name}={result} (must succeed on every run)")

    for name, required in sorted(expectations.items()):
        if name not in needs:
            problems.append(f"{name}: not in needs (job missing from the result job's needs list)")
            continue
        result = str(needs[name].get("result", ""))
        if result in UNRESOLVED_JOB_RESULTS:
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
    return unique, unresolved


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
    parser.add_argument("--job-name", action="append", default=[], type=parse_job_name, metavar="NEED=DISPLAY")
    parser.add_argument("--warn-unacquired", action="append", default=[], metavar="JOB")
    args = parser.parse_args(argv)

    try:
        needs = json.loads(args.needs)
    except json.JSONDecodeError as exc:
        print(f"{args.unit}: needs is not valid JSON: {exc}", file=sys.stderr)
        return 1
    if not isinstance(needs, dict):
        print(f"{args.unit}: needs must be a JSON object", file=sys.stderr)
        return 1

    abandoned_needs = [name for name, info in needs.items() if info.get("result") == "abandoned"]
    cancelled_needs = [name for name, info in needs.items() if str(info.get("result", "")) == "cancelled"]
    aliases = dict(args.job_name)
    displays = [aliases.get(name, name) for name in cancelled_needs]
    names = [name for name, _ in args.expect] + list(args.always)
    needs = split_checks(needs, names)
    problems, unresolved = evaluate(needs, dict(args.expect), list(args.always))
    cancelled = [entry for entry in unresolved if entry.endswith("=cancelled")]
    if abandoned_needs:
        abandoned_displays = [aliases.get(name, name) for name in abandoned_needs]
        waived_displays: list[str] = []
        if not problems and any(
            _job_is_named(job_name, display) for job_name in args.warn_unacquired for display in abandoned_displays
        ):
            attempt_jobs = jobs_from_environment(attempt_only=True)
            warned = _warned_abandoned_jobs(attempt_jobs, abandoned_displays, args.warn_unacquired)
            waived_displays = [
                display for display in abandoned_displays if _cleared_by_warnings(attempt_jobs, display, warned)
            ]
            for job in _named_jobs(warned, waived_displays):
                print(f"::warning::{classify_cancelled_job(job)[1]}; non-blocking for this job")
        problems.extend(
            f"{name}=abandoned" for name in abandoned_needs if aliases.get(name, name) not in waived_displays
        )
    if cancelled and not problems:
        jobs = jobs_source()
        named = _cancelled_named_jobs(jobs, displays)
        warned = [job for job in named if is_warned_unacquired(job, args.warn_unacquired)]
        cleared = {need for need in cancelled_needs if _cleared_by_warnings(jobs, aliases.get(need, need), warned)}
        waived = _named_jobs(warned, [aliases.get(need, need) for need in cleared])
        blocking = [job for job in named if job not in waived]
        superseded = any(classify_cancelled_job(job)[0] == "superseded" for job in blocking)
        held = [job for job in blocking if not (superseded and job in warned)]
        problems.extend(detail for kind, detail in map(classify_cancelled_job, held) if kind != "superseded")
        for job in waived:
            print(f"::warning::{classify_cancelled_job(job)[1]}; non-blocking for this job")
        cancelled = [entry for entry in cancelled if entry.partition("=")[0] not in cleared]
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
