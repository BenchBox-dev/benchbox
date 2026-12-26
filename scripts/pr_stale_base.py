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


class CiRun(NamedTuple):
    created_at: str
    run_id: int
    status: str
    conclusion: str

    @property
    def finished(self) -> bool:
        return self.status == "completed"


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


def _unfinished_refresh(run: Runner, repo: str, number: int, runs: Sequence[CiRun]) -> str | None:
    reopened = _lines(
        run,
        ["gh", "api", "--paginate", "--jq", REOPENED_JQ, f"repos/{repo}/issues/{number}/events?per_page=100"],
        f"list when PR #{number} was reopened",
    )
    if not reopened or max(reopened) <= runs[0].created_at:
        return None
    newest = runs[-1]
    if newest.created_at < max(reopened):
        return f"waiting for full CI run to appear after the reopen at {max(reopened)}"
    if newest.finished:
        return None
    return f"waiting for full CI run {newest.run_id} to complete: a refresh started it, and only one runs at a time"


def _unfinished_replacement(run: Runner, repo: str, number: int, runs: Sequence[CiRun]) -> str | None:
    if len(runs) > 1 and not runs[-1].finished:
        return (
            f"waiting for full CI run {runs[-1].run_id} to complete: an older run on this head has results, "
            f"and only the newest run may decide the merge"
        )
    return _unfinished_refresh(run, repo, number, runs)


def _failed_job(run: Runner, repo: str, runs: Sequence[CiRun], base: str) -> str | None:
    for current in runs:
        if current.finished and current is not runs[-1]:
            continue
        for line in _lines(
            run,
            [
                "gh",
                "api",
                "--paginate",
                "--jq",
                JOBS_JQ,
                f"repos/{repo}/actions/runs/{current.run_id}/jobs?per_page=100",
            ],
            f"read the jobs of CI run {current.run_id}",
        ):
            status, conclusion, name = (line.split("\t", 2) + ["", ""])[:3]
            if not status or not name or (status == "completed") != bool(conclusion):
                raise pr_landing.LandingError(
                    f"GitHub returned an incomplete job for CI run {current.run_id}: {line[:200]!r}"
                )
            if status == "completed" and conclusion not in pr_landing.check_suites.NON_BLOCKING:
                failed = f"its job {name!r} ended {conclusion}, so CI is not started again"
                if not current.finished:
                    return f"waiting for full CI run {current.run_id} to complete: {failed}"
                return f"CI run {current.run_id} has ended and {failed}; {pr_combined_tree.refresh_step(base)}"
    return None


def _refresh_blocker(run: Runner, repo: str, number: int, runs: Sequence[CiRun], base: str) -> str | None:
    return _unfinished_refresh(run, repo, number, runs) or _failed_job(run, repo, runs, base)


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
        and _refresh_blocker(run, repo, number, runs, base) is None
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
        unfinished = _unfinished_replacement(run, repo, number, runs)
        return [unfinished] if unfinished else []
    with _refresh_lock(repo, number):
        blocker = _refresh_blocker(run, repo, number, runs, base)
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
