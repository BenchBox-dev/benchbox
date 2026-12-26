#!/usr/bin/env python3

from __future__ import annotations

import re
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pr_combined_tree
import pr_landing

try:
    import fcntl
except ImportError:
    fcntl = None

Runner = Callable[[list[str]], tuple[int, str]]

DEVELOP_COMMIT_LIMIT = 100
FILE_NAMES_JQ = ".filename, (.previous_filename // empty)"
CI_RUNS_JQ = (
    r'.workflow_runs[] | select(.display_title != "CI (text edit)") '
    r"| [.id, .status, .conclusion, .created_at] | @tsv"
)
CI_RUN_RE = re.compile(r"([0-9]+)\t([a-z_]+)\t([a-z_]*)\t([0-9]{4}(?:-[0-9]{2}){2}T[0-9]{2}(?::[0-9]{2}){2}Z)")
REOPENED_JQ = '.[] | select(.event == "reopened") | .created_at'
JOBS_JQ = r".jobs[] | [.status, .conclusion, .name] | @tsv"
OTHER_RUNS_JQ = '.workflow_runs[] | select(.path | startswith(".github/workflows/ci.yml") | not) | .id'
CI_WORKFLOW = ".github/workflows/ci.yml"


class CiRun(NamedTuple):
    created_at: str
    run_id: int
    status: str
    conclusion: str

    @property
    def finished(self) -> bool:
        return self.status == "completed"


class CiJob(NamedTuple):
    status: str
    conclusion: str
    name: str


def _lines(run: Runner, command: list[str], what: str) -> list[str]:
    code, out = run(command)
    if code != 0:
        raise pr_landing.LandingError(f"cannot {what}: {out.strip()[:200]}")
    return [line for line in out.splitlines() if line.strip()]


def ci_runs(run: Runner, repo: str, head: str) -> list[CiRun]:
    runs = []
    for line in _lines(
        run,
        [
            "gh",
            "api",
            "--paginate",
            "--jq",
            CI_RUNS_JQ,
            f"repos/{repo}/actions/workflows/ci.yml/runs?event=pull_request&head_sha={head}&per_page=100",
        ],
        f"read the CI runs of {head[:9]}",
    ):
        fields = CI_RUN_RE.fullmatch(line)
        if fields is None or (fields[2] == "completed") != bool(fields[3]):
            raise pr_landing.LandingError(f"GitHub returned an incomplete CI run for {head[:9]}: {line[:200]!r}")
        runs.append(CiRun(fields[4], int(fields[1]), fields[2], fields[3]))
    return sorted(runs)


def actions_run_id(url: object) -> int | None:
    match = pr_landing.check_suites.ACTIONS_RUN_RE.search(str(url or ""))
    return int(match.group(1)) if match else None


def current_checks(run: Runner, repo: str, head: str) -> tuple[list[dict], int | None]:
    runs = ci_runs(run, repo, head)
    replaced = {item.run_id for item in runs[:-1]}
    records = [
        record
        for record in pr_landing.live_check_runs(run, repo, head)
        if actions_run_id(record.get("details_url")) not in replaced
    ]
    return records, runs[-1].run_id if runs and not runs[-1].finished else None


def _shared_change(run: Runner, repo: str, number: int, base: str, since: str) -> str | None:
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
        return None
    if len(commits) >= DEVELOP_COMMIT_LIMIT:
        return (
            f"{base} gained at least {DEVELOP_COMMIT_LIMIT} commits after this PR's CI run began at {since}, "
            f"too many to compare"
        )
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
    files = sorted(develop_files & pr_files)
    if not files:
        return None
    named = ", ".join(files[:8]) + (f" and {len(files) - 8} more" if len(files) > 8 else "")
    return f"{base} changed files this PR also changes after its CI run began at {since}: {named}"


def ci_jobs(run: Runner, repo: str, run_id: int) -> list[CiJob]:
    jobs = []
    for line in _lines(
        run,
        ["gh", "api", "--paginate", "--jq", JOBS_JQ, f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100"],
        f"read the jobs of CI run {run_id}",
    ):
        job = CiJob(*(line.split("\t", 2) + ["", ""])[:3])
        if not job.status or not job.name or (job.status == "completed") != bool(job.conclusion):
            raise pr_landing.LandingError(f"GitHub returned an incomplete job for CI run {run_id}: {line[:200]!r}")
        jobs.append(job)
    return jobs


def _ci_contexts(run: Runner, repo: str, head: str, base: str) -> set[str]:
    others = _lines(
        run,
        ["gh", "api", "--paginate", "--jq", OTHER_RUNS_JQ, f"repos/{repo}/actions/runs?head_sha={head}&per_page=100"],
        f"list the other workflow runs of {head[:9]}",
    )
    reported = pr_landing.check_suites.suites_by_name(pr_landing.live_check_runs(run, repo, head))
    elsewhere = {name for name, suites in reported.items() if all(str(s.actions_run_id) in others for s in suites)}
    elsewhere |= pr_landing.live_commit_statuses(run, repo, head).keys() - reported.keys()
    return set(pr_landing.ruleset_required_contexts(run, repo, base)) - elsewhere


def _advisory_jobs(run: Runner, repo: str, head: str, base: str) -> set[str]:
    try:
        import release_probe_graph
        import yaml
    except ImportError:
        return set()
    code, out = run(["git", "show", f"{head}:{CI_WORKFLOW}"])
    try:
        jobs = yaml.safe_load(out)["jobs"] if code == 0 else {}
        names = {key: str(job.get("name", key)) for key, job in jobs.items()}
        ancestors = release_probe_graph.ancestors(jobs)
    except (yaml.YAMLError, KeyError, TypeError, AttributeError):
        return set()
    contexts = _ci_contexts(run, repo, head, base)
    if not contexts or not contexts <= set(names.values()):
        return set()
    required = {key for key, name in names.items() if name in contexts}
    return set(names.values()) - {names[key] for key in required.union(*(ancestors[key] for key in required))}


def _last_reopen(run: Runner, repo: str, number: int) -> str:
    return max(
        _lines(
            run,
            ["gh", "api", "--paginate", "--jq", REOPENED_JQ, f"repos/{repo}/issues/{number}/events?per_page=100"],
            f"list when PR #{number} was reopened",
        ),
        default="",
    )


def _unlisted_refresh(runs: Sequence[CiRun], reopened: str) -> str | None:
    if runs[-1].created_at < reopened:
        return f"waiting for full CI run to appear after the reopen at {reopened}"
    return None


def _unfinished_refresh(run: Runner, repo: str, number: int, runs: Sequence[CiRun]) -> str | None:
    reopened = _last_reopen(run, repo, number)
    newest = runs[-1]
    if newest.finished or reopened <= runs[0].created_at:
        return _unlisted_refresh(runs, reopened)
    return _unlisted_refresh(runs, reopened) or (
        f"waiting for full CI run {newest.run_id} to complete: a refresh started it, and only one runs at a time"
    )


def _unproven_newest_run(
    run: Runner, repo: str, number: int, head: str, base: str, runs: Sequence[CiRun]
) -> str | None:
    unlisted = _unlisted_refresh(runs, _last_reopen(run, repo, number))
    if unlisted or len(runs) < 2:
        return unlisted
    newest = runs[-1]
    records, _ = current_checks(run, repo, head)
    passed = {
        name
        for name, suites in pr_landing.check_suites.suites_by_name(records).items()
        if any(suite.actions_run_id == newest.run_id and suite.passes() for suite in suites)
    }
    lacking = ", ".join(sorted(_ci_contexts(run, repo, head, base) - passed))
    if not lacking:
        return None
    if newest.finished:
        return f"the newest CI run {newest.run_id} ended without success for {lacking}; older runs do not count"
    return f"waiting for required checks of CI run {newest.run_id}: {lacking}"


def _failed_job(run: Runner, repo: str, head: str, base: str, runs: Sequence[CiRun]) -> str | None:
    newest = runs[-1]
    failed = {
        job.name
        for job in ci_jobs(run, repo, newest.run_id)
        if job.conclusion and job.conclusion not in pr_landing.check_suites.NON_BLOCKING
    }
    named = ", ".join(sorted(failed - _advisory_jobs(run, repo, head, base))) if failed else ""
    if not named:
        return None
    if newest.finished:
        return f"CI run {newest.run_id} ended with failed jobs: {named}; {pr_combined_tree.refresh_step(base)}"
    return f"waiting for full CI run {newest.run_id} to complete: no fresh CI starts after a failed job: {named}"


def _refresh_blocker(run: Runner, repo: str, number: int, head: str, base: str, runs: Sequence[CiRun]) -> str | None:
    return _unfinished_refresh(run, repo, number, runs) or _failed_job(run, repo, head, base, runs)


@contextmanager
def _refresh_lock(repo: str, number: int) -> Iterator[None]:
    if fcntl is None:
        yield
        return
    name = pr_landing.normalize_github_repository(repo).replace("/", "-")
    path = Path.home() / ".benchbox" / "pr-arm" / f"{name}-{number}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def refresh_due(run: Runner, repo: str, number: int, head: str, base: str) -> bool:
    runs = ci_runs(run, repo, head)
    return (
        bool(runs)
        and _shared_change(run, repo, number, base, runs[-1].created_at) is not None
        and _refresh_blocker(run, repo, number, head, base, runs) is None
    )


def stale_base_refusals(
    run: Runner, repo: str, number: int, head: str, base: str, *, checks_running: bool = False
) -> list[str]:
    runs = ci_runs(run, repo, head)
    if not runs:
        if checks_running:
            return []
        return [f"no CI run is recorded for {head[:9]}, so the base it was tested on cannot be established"]
    reason = _shared_change(run, repo, number, base, runs[-1].created_at)
    if reason is None:
        unproven = _unproven_newest_run(run, repo, number, head, base, runs)
        return [unproven] if unproven else []
    with _refresh_lock(repo, number):
        blocker = _refresh_blocker(run, repo, number, head, base, runs)
        return [f"{reason}; {blocker or _start_refresh(run, repo, number)}"]


def _start_refresh(run: Runner, repo: str, number: int) -> str:
    close = ["gh", "pr", "close", str(number), "--repo", repo]
    reopen = ["gh", "pr", "reopen", str(number), "--repo", repo]
    code, out = run(close)
    if code != 0:
        return f"starting CI on a fresh merge ref failed at `gh pr close`: {out.strip()[:200]}"
    code, out = run(reopen)
    if code != 0:
        code, out = run(reopen)
    if code != 0:
        return (
            f"the PR was closed to start CI on a fresh merge ref and could not be reopened, "
            f"run gh pr reopen {number}: {out.strip()[:200]}"
        )
    return "started CI on a fresh merge ref, waiting for full CI run on it before arming"
