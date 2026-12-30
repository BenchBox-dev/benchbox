from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
import traceback
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

WORKFLOW_FILE = "release-canary.yml"
SUMMARY_ARTIFACT = "release-canary-summary"
SUMMARY_MEMBER = "release-canary-summary.json"
SUMMARY_RESULT_FIELDS = (
    "collection_result",
    "non_fast_result",
    "ruleset_drift_result",
    "pypi_latest_installability_result",
)
MAX_AGE_HOURS = 48
RUN_LIMIT = 30
NO_VERDICT_CONCLUSIONS = ("cancelled", "skipped")
_SHA = re.compile(r"[0-9a-f]{40}")
_VERSION_TAG = re.compile(r"v(?P<major>[0-9]+)\.(?P<minor>[0-9]+)\.[0-9]+(?:[A-Za-z0-9.+-]*)")


def _sibling(name: str):
    path = Path(__file__).with_name(f"{name}.py")
    spec = importlib.util.spec_from_file_location(f"_release_canary_{name}", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"{path.name} cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_reuse = _sibling("release_reuse_uat_evidence")


class Verdict(NamedTuple):
    ok: bool
    reason: str
    rows: tuple[str, ...]


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _run_started(run: dict[str, Any]) -> datetime | None:
    return _parse_time(run.get("run_started_at")) or _parse_time(run.get("created_at"))


def _canary_run_problem(run: dict[str, Any], line: str) -> str | None:
    if run.get("event") not in _reuse.TRUNK_EVENTS:
        return f"event {run.get('event')!r} is not schedule or workflow_dispatch"
    if run.get("head_branch") != line:
        return f"ran on {run.get('head_branch')!r}, not {line}"
    return None


def release_line(repo_dir: Path, tag: str, tag_sha: str) -> str:
    match = _VERSION_TAG.fullmatch(tag)
    if match is None:
        return _reuse.TRUNK_BRANCH
    line = f"release/{match['major']}.{match['minor']}.x"
    ref = f"refs/remotes/origin/{line}"
    if _reuse._git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", cwd=repo_dir).returncode != 0:
        return _reuse.TRUNK_BRANCH
    return line if _reuse._is_ancestor(repo_dir, tag_sha, ref) else _reuse.TRUNK_BRANCH


def tested_commit(repository: str, run: dict[str, Any], *, require_summary: bool = False) -> tuple[str, str | None]:
    listing = _reuse._artifact_listing(repository, int(run["id"]))
    summaries = [a for a in listing if a.get("name") == SUMMARY_ARTIFACT and not a.get("expired")]
    if len(summaries) == 1:
        files = _reuse._download_artifact(repository, int(summaries[0]["id"]))
        payload = json.loads(files[SUMMARY_MEMBER]) if SUMMARY_MEMBER in files else {}
        sha = payload.get("commit_sha") if isinstance(payload, dict) else None
        if isinstance(sha, str) and _SHA.fullmatch(sha):
            if require_summary and (
                payload.get("workflow") != WORKFLOW_FILE
                or payload.get("checked_ref") != "develop"
                or payload.get("run_id") != str(run["id"])
            ):
                return "", "canary summary does not identify this develop run"
            failed = [field for field in SUMMARY_RESULT_FIELDS if payload.get(field) != "success"]
            return sha, ", ".join(f"{field}={payload.get(field)!r}" for field in failed) or None
    if require_summary:
        return "", "missing, ambiguous or invalid canary summary"
    return str(run.get("head_sha")), None


def run_url(repository: str, run_id: int) -> str:
    return f"https://github.com/{repository}/actions/runs/{run_id}"


def evaluate(
    repository: str,
    tag_sha: str,
    repo_dir: Path,
    now: datetime,
    *,
    max_age_hours: int = MAX_AGE_HOURS,
    line: str = _reuse.TRUNK_BRANCH,
) -> Verdict:
    payload = _reuse._gh_json(
        f"repos/{repository}/actions/workflows/{WORKFLOW_FILE}/runs?status=completed&per_page={RUN_LIMIT}"
    )
    runs = [run for run in payload.get("workflow_runs", []) if run.get("status") == "completed"]
    runs.sort(key=lambda run: (str(run.get("created_at")), int(run["id"])), reverse=True)
    rows: list[str] = []
    eligible: list[dict[str, Any]] = []
    for run in runs:
        problem = _canary_run_problem(run, line)
        if problem is None:
            eligible.append(run)
        else:
            rows.append(f"run {run['id']}: {problem}, not a canary run")
    runs = eligible
    if not runs:
        return Verdict(
            False,
            f"missing: no completed {WORKFLOW_FILE} run on {line} from a scheduled or manual trigger was found",
            tuple(rows),
        )
    for run in runs[:RUN_LIMIT]:
        run_id = int(run["id"])
        if run.get("conclusion") in NO_VERDICT_CONCLUSIONS:
            rows.append(f"run {run_id} ({run_url(repository, run_id)}): {run.get('conclusion')}, carries no verdict")
            continue
        sha, failed_results = tested_commit(repository, run)
        if not _reuse._is_ancestor(repo_dir, sha, tag_sha):
            rows.append(
                f"run {run_id} ({run_url(repository, run_id)}): tested {sha[:10]}, not an ancestor of {tag_sha[:10]}"
            )
            continue
        started = _run_started(run)
        if started is None:
            return Verdict(
                False, f"error: run {run_id} ({run_url(repository, run_id)}) has no readable start time", tuple(rows)
            )
        age_hours = (now - started).total_seconds() / 3600
        described = (
            f"run {run_id} (tested {sha[:10]}, started {started.strftime('%Y-%m-%dT%H:%M:%SZ')}, "
            f"{run_url(repository, run_id)})"
        )
        if run.get("conclusion") != "success" or failed_results:
            detail = failed_results or f"concluded {run.get('conclusion')!r}"
            return Verdict(
                False, f"red: the newest canary on an ancestor, {described}, is not green: {detail}", tuple(rows)
            )
        if age_hours > max_age_hours:
            return Verdict(
                False,
                f"stale: the newest canary on an ancestor, {described}, is {age_hours:.1f} h old; "
                f"the limit is {max_age_hours} h",
                tuple(rows),
            )
        return Verdict(True, f"{described} is green and {age_hours:.1f} h old", tuple(rows))
    return Verdict(
        False,
        f"non-ancestor: none of the newest {min(len(runs), RUN_LIMIT)} canary runs tested an ancestor of {tag_sha[:10]}",
        tuple(rows),
    )


def dispatch_command(repository: str, line: str) -> str:
    return f"gh workflow run {WORKFLOW_FILE} --repo {repository} --ref {line}"


def _markdown(verdict: Verdict, dispatch: str) -> str:
    lines = [
        "### Release canary freshness",
        "",
        f"Decision: **{'fresh green canary' if verdict.ok else 'release refused'}**",
        "",
        verdict.reason,
        "",
    ]
    if not verdict.ok:
        lines.extend([f"Dispatch a fresh canary with `{dispatch}`, wait for it to pass, then re-run the release.", ""])
    lines.extend(f"- {row}" for row in verdict.rows)
    return "\n".join(lines) + "\n"


def _handle_check(args: argparse.Namespace) -> int:
    line = _reuse.TRUNK_BRANCH
    try:
        repo_dir = Path(args.repo_dir)
        line = release_line(repo_dir, args.tag, args.head_sha) if args.tag else _reuse.TRUNK_BRANCH
        verdict = evaluate(args.github_repository, args.head_sha, repo_dir, datetime.now(UTC), line=line)
    except Exception as exc:
        traceback.print_exc()
        verdict = Verdict(False, f"error: {type(exc).__name__}: {exc}", ())
    for row in verdict.rows:
        print(f"[canary] skipped {row}")
    dispatch = dispatch_command(args.github_repository, line)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write(_markdown(verdict, dispatch))
    if verdict.ok:
        print(f"[canary] PASS {verdict.reason}")
        return 0
    print(
        f"::error::Release canary check failed, {verdict.reason}. Dispatch a fresh canary with: {dispatch}",
        file=sys.stderr,
    )
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=f"Require a green {WORKFLOW_FILE} run on an ancestor of the tagged commit, at most "
        f"{MAX_AGE_HOURS} hours old."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check")
    check.add_argument("--head-sha", required=True)
    check.add_argument("--github-repository", required=True)
    check.add_argument("--repo-dir", default=".")
    check.add_argument("--tag", default="")
    check.set_defaults(handler=_handle_check)
    args = parser.parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
