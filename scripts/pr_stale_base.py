#!/usr/bin/env python3

from __future__ import annotations

import re
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pr_combined_tree
import pr_landing

Runner = Callable[[list[str]], tuple[int, str]]

CI_RUNS_JQ = (
    r'.workflow_runs[] | select(.display_title != "CI (text edit)") '
    r"| [.id, .status, .conclusion, .created_at, "
    r'([.referenced_workflows[]? | "\(.ref)=\(.sha)"] | unique | join(" "))] | @tsv'
)
CI_RUN_RE = re.compile(
    r"([0-9]+)\t([a-z_]+)\t([a-z_]*)\t([0-9]{4}(?:-[0-9]{2}){2}T[0-9]{2}(?::[0-9]{2}){2}Z)\t([^\t]*)"
)
SHA_RE = re.compile(r"[0-9a-f]{40}")
REOPENED_JQ = '.[] | select(.event == "reopened") | .created_at'
OTHER_RUNS_JQ = '.workflow_runs[] | select(.path | startswith(".github/workflows/ci.yml") | not) | .id'
NAMED_LIMIT = 8


class StaleBaseError(ValueError):
    pass


class CiRun(NamedTuple):
    created_at: str
    run_id: int
    status: str
    conclusion: str
    workflows: tuple[str, ...]

    @property
    def finished(self) -> bool:
        return self.status == "completed"


def _lines(run: Runner, command: list[str], what: str) -> list[str]:
    code, out = run(command)
    if code != 0:
        raise pr_landing.LandingError(f"cannot {what}: {' '.join(out.split())[:200]}")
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
        runs.append(CiRun(fields[4], int(fields[1]), fields[2], fields[3], tuple(fields[5].split())))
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


def _unproven_newest_run(
    run: Runner, repo: str, number: int, head: str, base: str, runs: Sequence[CiRun]
) -> str | None:
    newest = runs[-1]
    reopened = _lines(
        run,
        ["gh", "api", "--paginate", "--jq", REOPENED_JQ, f"repos/{repo}/issues/{number}/events?per_page=100"],
        f"list when PR #{number} was reopened",
    )
    if reopened and newest.created_at < max(reopened):
        return f"waiting for full CI run to appear after the PR was reopened at {max(reopened)}"
    if len(runs) < 2:
        return None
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


def _tested_merge(newest: CiRun, number: int) -> str:
    prefix = f"refs/pull/{number}/merge="
    merges = [item.removeprefix(prefix) for item in newest.workflows if item.startswith(prefix)]
    if len(merges) != 1 or not SHA_RE.fullmatch(merges[0]):
        raise pr_landing.LandingError(
            f"CI run {newest.run_id} names {len(merges)} usable merge commits of PR #{number} instead of one "
            f"({', '.join(merges) or 'none'}), so the commit it tested cannot be established"
        )
    return merges[0]


def _base_tip(run: Runner, repo: str, base: str) -> str:
    tip = _lines(
        run,
        ["gh", "api", "--jq", ".object.sha", f"repos/{repo}/git/ref/heads/{base}"],
        f"read the current {base} commit",
    )
    if len(tip) != 1 or not SHA_RE.fullmatch(tip[0]):
        raise pr_landing.LandingError(f"GitHub returned no single commit for {base}: {' '.join(tip)[:200]!r}")
    return tip[0]


def _fetch_missing(run: Runner, commits: Sequence[str]) -> None:
    def missing() -> list[str]:
        return [sha for sha in commits if run(["git", "cat-file", "-e", f"{sha}^{{commit}}"])[0] != 0]

    absent = missing()
    if absent:
        fetch = ["git", "-c", "gc.auto=0", "-c", "maintenance.auto=false", "fetch", "--no-tags", "--quiet", "origin"]
        _lines(run, [*fetch, *absent], f"fetch {', '.join(absent)}")
        absent = missing()
    if absent:
        raise pr_landing.LandingError(f"local Git lacks {', '.join(absent)} after a fetch from origin")


def _untested_commits(run: Runner, merge: str, head: str, base: str, tip: str) -> dict[str, list[str]]:
    _fetch_missing(run, [merge, tip])
    parents = " ".join(
        _lines(run, ["git", "rev-list", "--parents", "--max-count=1", merge], f"read the parents of {merge}")
    ).split()[1:]
    if len(parents) != 2 or parents[1] != head:
        raise pr_landing.LandingError(
            f"the tested commit {merge} is not a merge of {base} with {head}: its parents are "
            f"{' '.join(parents) or 'missing'}"
        )
    if run(["git", "merge-base", "--is-ancestor", parents[0], tip])[0] != 0:
        raise pr_landing.LandingError(
            f"local Git cannot trace {base} from {tip} back to the tested base {parents[0]}; "
            f"in a shallow clone run git fetch --unshallow origin"
        )
    code, out = run(["git", "merge-base", "--all", tip, head])
    forks = out.split() if code == 0 else []
    if len(forks) != 1:
        raise pr_landing.LandingError(
            f"local Git finds {len(forks)} commits where the PR left {base} instead of one, so the files it changes "
            f"cannot be established; in a shallow clone run git fetch --unshallow origin"
        )
    pr_files = set(
        _lines(
            run,
            ["git", "diff-tree", "-r", "--no-renames", "--name-only", forks[0], head],
            "list the files changed by the PR",
        )
    )
    log = ["git", "log", "--no-show-signature", "--no-renames", "--name-only", "--diff-merges=first-parent"]
    shared: dict[str, list[str]] = {}
    sha = ""
    for line in _lines(run, [*log, "--format=%x00%H %P", f"{merge}..{tip}"], f"list the untested {base} commits"):
        if line.startswith("\0"):
            sha, *own_parents = line[1:].split()
            if not own_parents:
                raise pr_landing.LandingError(
                    f"local Git has no history before {base} commit {sha}; run git fetch --unshallow origin"
                )
        elif line in pr_files:
            shared.setdefault(sha, []).append(line)
    return shared


def _named(items: Sequence[str], separator: str = ", ") -> str:
    more = len(items) - NAMED_LIMIT
    return separator.join(items[:NAMED_LIMIT]) + (f" and {more} more" if more > 0 else "")


def stale_base_refusals(run: Runner, repo: str, number: int, head: str, base: str) -> list[str]:
    try:
        return _guard_refusals(run, repo, number, head, base)
    except pr_landing.LandingError as exc:
        raise StaleBaseError(str(exc)) from exc


def _guard_refusals(run: Runner, repo: str, number: int, head: str, base: str) -> list[str]:
    runs = ci_runs(run, repo, head)
    if not runs:
        return [f"no CI run is recorded for {head[:9]}, so the base it was tested on cannot be established"]
    unproven = _unproven_newest_run(run, repo, number, head, base, runs)
    if unproven:
        return [unproven]
    newest = runs[-1]
    merge = _tested_merge(newest, number)
    shared = _untested_commits(run, merge, head, base, _base_tip(run, repo, base))
    if not shared:
        return []
    commits = _named([f"{sha[:10]} ({_named(files)})" for sha, files in shared.items()], "; ")
    reason = (
        f"CI run {newest.run_id} tested merge {merge[:10]}, which lacks {base} commits that change files this PR "
        f"also changes: {commits}; {pr_combined_tree.refresh_step(base)}"
    )
    return [reason if newest.finished else f"waiting for full CI run {newest.run_id} to complete: {reason}"]
