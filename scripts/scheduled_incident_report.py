from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

OWNER = "joeharris76"
HELPERS = {
    "throughput": "throughput-signal",
    "drift": "drift-gate",
    "fullspec-cedardb": "mirror-cedardb",
    "throughput-cedardb": "mirror-cedardb",
}
REQUIRED = {
    "docker-integration": {
        "validate-input",
        "mirror-clickhouse",
        "mirror-clickhouse-server",
        "mirror-trino",
        "mirror-presto",
        "mirror-postgres",
        "mirror-postgres17",
        "mirror-cedardb",
        "postgres",
        "postgres17",
        "clickhouse",
        "trino",
        "presto",
        "singlestore",
        "cedardb",
        "firebolt",
        "gizmosql",
        "hardcharger",
    },
    "trunk-uat": {"plan", "admit", "bts-cache", "images", "uat-stage1", "uat-stage2", "uat-stage3", "gate", "record"},
    "tpcds-official-qualification": {"qualification-report"},
}
LIVE_PLATFORM_JOBS = {"gizmosql", "hardcharger"}
LIVE_PLATFORM_REPORT = ("Scheduled Docker integration live platforms", "docker-integration-live")
MANUAL_RECOVERY = {"trunk-uat", "tpcds-official-qualification"}
REPORTS = {
    "docker-integration": ("Scheduled Docker integration", "docker-integration"),
    "trunk-uat": ("Scheduled Trunk UAT", "trunk-uat"),
    "tpcds-official-qualification": ("TPC-DS official qualification report", "tpcds-qualification"),
}
DISPLAY_NAMES = {
    "gate": "trunk UAT gate",
    "record": "trunk UAT record",
    "drift-gate": "t3:drift | gate",
    "bts-cache": "BTS archive cache",
    "images": "UAT images",
}
MATRIX_LEGS = {
    "matrix": {
        f"t3:matrix | {system}-latest py{version}"
        for system in ("ubuntu", "windows")
        for version in ("3.11", "3.12", "3.13", "3.14")
    },
    "cross-engine": {
        f"t3:cross-engine | tpch sf0.01 duckdb x {comparison}"
        for comparison in ("datafusion", "polars-df", "clickhouse-local")
    },
    "integration-smoke": {f"t3:integration-smoke | {system}-latest py3.12" for system in ("ubuntu", "windows")},
    "integration": {"t3:integration | core", "t3:integration | table-formats"},
}
Job = dict[str, Any]


def _gh(*args: str, timeout: float = 20) -> str:
    return subprocess.check_output(["gh", *args], encoding="utf-8", errors="replace", timeout=timeout).strip()


def _matches(key: str, name: str) -> bool:
    if name == key or name.startswith((key + " / ", key + " (")):
        return True
    if key in DISPLAY_NAMES:
        display = DISPLAY_NAMES[key]
        return name == display or name.startswith(display + " / ")
    if key.startswith("uat-stage"):
        return name.startswith(f"UAT stage {key[-1]} ")
    return name != DISPLAY_NAMES["drift-gate"] and (name == f"t3:{key}" or name.startswith(f"t3:{key} | "))


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _summaries(log: str, run_id: int) -> set[str]:
    failures: set[str] = set()
    cell = ""
    count = 0
    for line in log.splitlines():
        line = re.sub(r"\x1b\[[0-9;]*m", "", line)
        line = re.sub(r"^\d{4}-\d\d-\d\dT\S+Z\s+", "", line).strip()
        if line.startswith("[sweep] FAILED CELL "):
            match = re.match(
                r"\[sweep\] FAILED CELL ([\w.-]+/[\w.-]+@[\d.e+-]+)( status=[\w-]+ exit=-?\d+| not run: (?:startup failed|platform died mid-run))?",
                line,
            )
            cell = match[1] if match else ""
            if match:
                count = 0
                stop = re.findall(r" (?:phase|query_id)=[\w.-]+", line)
                failures.add(match[0] + "".join(stop))
        elif cell and (query := re.match(r"\[sweep\]\s+query ([\w.-]+) ([\w-]+):", line)):
            count += 1
            failures.add(f"{cell} query {query[1]} {query[2]}")
            if count == 50:
                failures.add(f"{cell} possibly truncated in run {run_id}")
        elif line.startswith(("FAILED tests/", "ERROR tests/")):
            node = re.match(r"((?:FAILED|ERROR) tests/[\w./:-]+)(\[.*\](?= - |$))?", line)
            if node:
                failures.add(node[1] + (f" case {_digest(node[2])}" if node[2] else ""))
        elif line.startswith(("[gate-check] HOLD:", "[gate-check] ERROR:")):
            reason = re.sub(r"\b[0-9a-f]{32,}\b|\d{4}-\d\d-\d\dT\S+|\b\d{9,}\b", "...", line)
            failures.add(f"{line.partition(':')[0]} reason {_digest(reason)}")
            if re.search(r"\(\+\d+ more\)", line):
                failures.add(f"truncated gate evidence in run {run_id}")
        elif re.fullmatch(r"qualification (polars|pandas|datafusion|preflight) (?:\d+[ab]?|engine) [a-z_]+", line):
            failures.add(line)
    return failures


def _causes(job: Job, deadline: float, run_id: int) -> set[str]:
    try:
        budget = min(8, deadline - time.monotonic())
        if budget <= 0:
            raise subprocess.TimeoutExpired("gh", 0)
        summaries = _summaries(
            _gh(
                "api",
                "--allow-escape-sequences",
                f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/jobs/{job['id']}/logs",
                timeout=budget,
            ),
            run_id,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        print(f"::warning::Could not read failure log for job {job['id']}; using failed step")
        summaries = {f"log unavailable in run {run_id}"}
    for step in job.get("steps") or []:
        if step.get("conclusion") == "failure":
            summaries.add(f"failed step {step['number']}")
    if not summaries:
        summaries.add("failure")
    return {f"{job['name']}: {summary}" for summary in summaries}


def _jobs() -> list[Job] | None:
    path = f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}/jobs?per_page=100"
    try:
        pages = json.loads(_gh("api", "--paginate", "--slurp", path))
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, json.JSONDecodeError):
        print("::warning::GitHub jobs API unavailable; cannot identify timeouts or failure causes")
        return None
    return [job for page in pages for job in page["jobs"]]


def _issue(label: str, state: str) -> str:
    rows = json.loads(
        _gh("issue", "list", "--label", label, "--state", state, "--limit", "100", "--json", "number,closedAt")
    )
    if state == "closed":
        cutoff = datetime.now(timezone.utc) - timedelta(days=14)
        rows = [row for row in rows if datetime.fromisoformat(row["closedAt"].replace("Z", "+00:00")) >= cutoff]
        rows.sort(key=lambda row: row["closedAt"], reverse=True)
    return str(rows[0]["number"]) if rows else ""


def _open(label: str, title: str, body: str) -> None:
    recent = _issue(label, "closed")
    if recent:
        _gh("issue", "reopen", recent)
        _gh("issue", "comment", recent, "--body", f"@{OWNER}\n{body}")
        try:
            _gh("issue", "edit", recent, "--add-assignee", OWNER)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            print(f"::warning::Reopened #{recent} but could not assign {OWNER}")
        return
    try:
        _gh("label", "create", label, "--color", "B60205", "--description", title)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        print(f"Label {label} may already exist; trying issue creation")
    args = ("issue", "create", "--label", label, "--title", title, "--body", f"@{OWNER}\n{body}")
    try:
        _gh(*args, "--assignee", OWNER)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        if _issue(label, "open"):
            print(f"::warning::Check assignment of {label} to {OWNER}")
        else:
            print(f"::warning::Could not create {label} with {OWNER}; creating without assignment")
            _gh(*args)


def _run_id(body: str) -> int:
    match = re.search(r"/actions/runs/(\d+)", body)
    return int(match[1]) if match else 0


def _position(body: str) -> tuple[int, int]:
    match = re.search(r"/actions/runs/\d+/attempts/(\d+)", body)
    return _run_id(body), int(match[1]) if match else 1


def _failure_record(number: str, prefix: str) -> tuple[list[str], bool, set[str]]:
    issue = json.loads(_gh("issue", "view", number, "--json", "author,body,comments"))
    entries = []
    revisions: set[str] = set()
    original = False
    for entry in [issue, *issue["comments"]]:
        if (entry.get("author") or {}).get("login") not in {
            "github-actions",
            "app/github-actions",
            "github-actions[bot]",
        }:
            continue
        text = entry["body"]
        if f"<!-- {prefix}-signature:" not in text:
            continue
        original |= entry is issue
        entries.append(text)
        if prefix == "trunk-uat":
            revisions.update(
                re.findall(
                    r"(?:- (?:Tested commit|Commit): |failed for commit |Unresolved source: )([0-9a-f]{40})\b", text
                )
            )
    return entries, original, revisions


@dataclass(frozen=True)
class Validation:
    run_id: int
    attempt: int
    sha: str
    event: str
    source: str = ""
    jobs: list[Job] | None = None

    @property
    def url(self) -> str:
        base = os.environ["RUN_URL"].split("/actions/runs/")[0]
        return f"{base}/actions/runs/{self.run_id}/attempts/{self.attempt}"


def _history(workflow: str) -> Iterator[Job]:
    path = f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/workflows/{workflow}.yml/runs?branch=develop&per_page=100"
    page = 1
    while True:
        runs = json.loads(
            _gh(
                "api",
                f"{path}&page={page}",
                "--jq",
                ".workflow_runs | map({id,status,conclusion,event,run_attempt,head_sha,created_at,run_started_at})",
            )
        )
        for run in runs:
            if run["event"] == "schedule" or (workflow == "nightly-v2" and run["event"] == "workflow_dispatch"):
                yield run
        if len(runs) < 100:
            return
        page += 1


def _attempt_start(run_id: int, attempt: int) -> str:
    path = f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{run_id}/attempts/{attempt}"
    started = _gh("api", path, "--jq", ".run_started_at")
    if not started or started == "null":
        raise RuntimeError("Unknown attempt start")
    return started


def _attempt_jobs(run_id: int, attempt: int) -> list[Job]:
    path = f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{run_id}/attempts/{attempt}"
    pages = json.loads(_gh("api", "--paginate", "--slurp", f"{path}/jobs?per_page=100"))
    jobs = [job for page in pages for job in page["jobs"]]
    if attempt == 1:
        return jobs
    start = _attempt_start(run_id, attempt)
    return [job for job in jobs if (job.get("started_at") or job.get("created_at") or start) >= start]


REPORT_NAMES = {
    "nightly-v2": r"Report T3 results(?: \| incidents(?: drift=(?:true|false)?)?)?",
    "docker-integration": (
        r"Report scheduled Docker integration result(?: \| incidents(?: live=(?:true|false))?(?: deselected=[a-z0-9,]*)?)?"
    ),
    "tpcds-official-qualification": r"Report qualification result(?: \| incidents)?",
    "trunk-uat": (
        r"Report scheduled trunk UAT result(?: \| incidents(?: action=(?:skip|run|defer)?)?"
        r" source=(?:[a-f0-9]{40})?)?"
    ),
}


def _report_job(workflow: str, jobs: list[Job]) -> Job:
    matches = [job for job in jobs if re.fullmatch(REPORT_NAMES[workflow], job["name"])]
    return matches[0] if len(matches) == 1 else {}


def _source(report: Job) -> str:
    match = re.search(r" source=([0-9a-f]{40})\b", report.get("name", ""))
    return match[1] if match else ""


def _delivery_retry(workflow: str, jobs: list[Job]) -> bool:
    return len(jobs) == 1 and bool(_report_job(workflow, jobs))


def _unreported_attempts(workflow: str, run: Job, last: int, pending: list[Validation]) -> bool:
    for attempt in range(last, 0, -1):
        jobs = _attempt_jobs(run["id"], attempt)
        if run.get("conclusion") == "cancelled" and (
            not jobs
            or (workflow == "trunk-uat" and not any(job.get("conclusion") in {"failure", "timed_out"} for job in jobs))
        ):
            continue
        if not jobs and run.get("conclusion") == "startup_failure":
            print(f"::warning::Run {run['id']} failed before any jobs started")
            continue
        if not jobs:
            raise RuntimeError("Missing validation evidence")
        report = _report_job(workflow, jobs)
        if report.get("conclusion") == "success":
            if " | incidents" in report["name"]:
                return True
            continue
        if _delivery_retry(workflow, jobs) or (
            report.get("conclusion") == "skipped" and not _has_failures(workflow, jobs)
        ):
            continue
        pending.append(Validation(run["id"], attempt, run["head_sha"], run["event"], _source(report), jobs))
    return False


def _outside_rerun_window(run: Job, cutoff: str) -> bool:
    return datetime.fromisoformat(run["created_at"]) + timedelta(days=31) < datetime.fromisoformat(cutoff)


def _failed_attempts(current: Validation, workflow: str, pending: list[Validation]) -> bool:
    report_only = all(
        _delivery_retry(workflow, _attempt_jobs(current.run_id, n)) for n in range(2, current.attempt + 1)
    )
    seen = False
    cutoff = ""
    anchor = ""
    for run in _history(workflow):
        same = run["id"] == current.run_id
        if same:
            seen = True
            anchor = run["created_at"]
            if _unreported_attempts(workflow, run, current.attempt - 1, pending):
                cutoff = run["created_at"]
            continue
        if not seen:
            continue
        if _outside_rerun_window(run, cutoff or anchor):
            break
        if run["status"] != "completed":
            continue
        if cutoff and (run["run_attempt"] == 1 or run["run_started_at"] < cutoff):
            continue
        if _unreported_attempts(workflow, run, run["run_attempt"], pending) and not cutoff:
            cutoff = run["created_at"]
    if not seen:
        raise RuntimeError("Original validation missing from Actions history")
    return report_only


def _failed_job(job: Job) -> bool:
    return job["conclusion"] in {"failure", "timed_out"} or (
        job["conclusion"] == "cancelled" and bool(job.get("steps"))
    )


def _has_failures(workflow: str, jobs: list[Job]) -> bool:
    report = _report_job(workflow, jobs)
    return any(job is not report and _failed_job(job) for job in jobs)


def _covers(prior: str, sha: str) -> bool:
    if not all(re.fullmatch(r"[0-9a-f]{40}", value) for value in (prior, sha)):
        return False
    return prior == sha or _gh(
        "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/compare/{prior}...{sha}?per_page=1", "--jq", ".status"
    ) in {"ahead", "identical"}


def _matrix_passed(required: set[str], jobs: list[Job] | None) -> bool:
    for key in required & MATRIX_LEGS.keys():
        legs = [job for job in jobs or [] if _matches(key, job["name"])]
        if (
            len(legs) != len(MATRIX_LEGS[key])
            or {job["name"] for job in legs if job["conclusion"] == "success"} != MATRIX_LEGS[key]
        ):
            return False
    return True


def _supersedes(workflow: str, required: set[str], run: Job, jobs: list[Job], failure: Validation | None) -> bool:
    matches = {key: [job["conclusion"] for job in jobs if _matches(key, job["name"])] for key in required}
    if failure:
        if (
            run["run_attempt"] != 1
            or not _matrix_passed(required, jobs)
            or not all(set(values) == {"success"} for values in matches.values())
        ):
            return False
        report = _report_job(workflow, jobs)
        if report.get("conclusion") != "success" or " | incidents" not in report["name"]:
            return False
        return _covers(failure.sha, run["head_sha"])
    if run["event"] == "schedule":
        return True
    return any(not values or set(values) != {"skipped"} for values in matches.values())


def _original_passed(workflow: str, required: set[str], jobs: list[Job]) -> bool:
    for key in required:
        conclusions = [job["conclusion"] for job in jobs if _matches(key, job["name"])]
        if not conclusions or any(result != "success" for result in conclusions):
            return False
        if key not in MATRIX_LEGS and not key.startswith("uat-stage") and len(conclusions) != 1:
            return False
    report = _report_job(workflow, jobs)
    return bool(report) and " | incidents" in report["name"]


def _recovery_evidence(workflow: str, required: set[str], validation: Validation) -> bool:
    if validation.attempt > 1 or required & MATRIX_LEGS.keys():
        original = _attempt_jobs(validation.run_id, 1)
        if not _matrix_passed(required, original):
            raise RuntimeError("Incomplete or unsuccessful matrix recovery evidence")
        if validation.attempt > 1 and not _original_passed(workflow, required, original):
            print("::warning::Retry lacks a complete passing original validation; recovery disabled")
            return False
    return True


def _current_run(workflow: str, keys: dict[str, str], validation: Validation, *, red: bool = False) -> bool:
    required = set(keys)
    if "sql-execution-gate-obt" in required:
        required.add("mirror-postgres17")
    if "throughput" in required:
        required.add("throughput-cedardb")
    if not red and not _recovery_evidence(workflow, required, validation):
        return False
    started = _attempt_start(validation.run_id, validation.attempt if red else 1)
    seen = False
    for run in _history(workflow):
        if run["id"] == validation.run_id:
            seen = True
            if red:
                return True
            continue
        if seen and _outside_rerun_window(run, started):
            break
        if run["status"] != "completed":
            continue
        if red and run["created_at"] <= started:
            continue
        if not red and seen and (run["run_attempt"] == 1 or run["run_started_at"] < started):
            continue
        jobs = _attempt_jobs(run["id"], run["run_attempt"])
        if _supersedes(workflow, required, run, jobs, validation if red else None):
            return False
    if not seen:
        raise RuntimeError("Cannot locate validation in Actions history")
    return True


def _can_recover(number: str, prefix: str, sha: str) -> bool:
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        return False
    repo = f"repos/{os.environ['GITHUB_REPOSITORY']}"
    if _pending_reopen(number):
        return False
    entries, _, revisions = _failure_record(number, prefix)
    previous = max(reversed(entries), key=_position, default="")
    if not 0 < _run_id(previous) < int(os.environ["GITHUB_RUN_ID"]):
        return False
    reruns = {pos for entry in entries if (pos := _position(entry))[1] > 1}
    if reruns:
        started = _attempt_start(int(os.environ["GITHUB_RUN_ID"]), 1)
        if any(_attempt_start(*pos) >= started for pos in reruns):
            return False
    if prefix == "trunk-uat":
        if any("- Unverified tested source." in entry for entry in entries):
            return False
        if not revisions:
            return "- Plan failed before selecting a source commit." in previous
    else:
        recorded = re.search(r"- Commit: ([0-9a-f]{40})\b", previous)
        revisions.add(
            recorded[1] if recorded else _gh("api", f"{repo}/actions/runs/{_run_id(previous)}", "--jq", ".head_sha")
        )
    return all(_covers(prior, sha) for prior in revisions)


def _notify_recovered(target: str, prefix: str, body: str, marker: str) -> None:
    entries, _, _ = _failure_record(target, prefix)
    if not any(_position(entry) == _position(body) and marker in entry.splitlines() for entry in entries):
        _gh("issue", "comment", target, "--body", f"@{OWNER} Missed failure before a later passing validation:\n{body}")


def _report(
    label: str,
    title: str,
    prefix: str,
    result: str,
    failed: list[str],
    causes: list[str],
    outcomes: dict[str, str],
    workflow: str,
    validation: Validation,
    superseded: bool = False,
) -> None:
    print(f"{label}: {result}")
    if result == "skipped":
        return
    existing = _issue(label, "open")
    run = validation.url
    sha = validation.source or validation.sha
    if not failed:
        if (
            existing
            and result == "success"
            and _current_run(workflow, outcomes, validation)
            and _can_recover(existing, prefix, sha)
        ):
            _gh(
                "issue",
                "comment",
                existing,
                "--body",
                f"{title} passed at {sha}: {run}\n<!-- {prefix}-recovery: {sha} -->",
            )
            _gh("issue", "close", existing, "--reason", "completed")
        elif existing and prefix == "t3" and result == "cancelled":
            _gh("issue", "comment", existing, "--body", f"{title} has no verdict (cancelled or timed out): {run}")
        return
    signature = ",".join(sorted(failed))
    source = f"Commit: {sha}"
    if prefix == "trunk-uat" and not validation.source:
        source = (
            "Plan failed before selecting a source commit."
            if outcomes.get("plan") == "failure"
            and all(status == "skipped" for key, status in outcomes.items() if key != "plan")
            else "Unverified tested source."
        )
    body = f"{title} failed.\n\n- Run: {run}\n- {source}\n- Failed jobs: {signature}"
    if prefix == "t3":
        primary, *helpers = outcomes
        body += f"\n- Domain job result: {outcomes[primary]}. See {os.environ['DOC_URL']} for the response policy."
        for helper in helpers:
            body += f"\n- {helper}: {outcomes[helper]}"
        if "mirror-cedardb" in failed:
            body += "\n- CedarDB image mirror infrastructure failed."
        if "drift-gate" in failed:
            body += "\n- Drift selection (drift-gate) failed."
        if "throughput-signal" in failed:
            body += "\n- The nightly/throughput-uat commit status was not published."
    if causes:
        identities = sorted(set(causes))
        for cause in identities[:10]:
            display = cause[:500].replace("\x1b", "").replace(chr(96), "'")
            body += f"\n- `{display}`"
        if len(identities) > 10:
            body += f"\n- {len(identities) - 10} more failures in the run log."
        signature += ":" + hashlib.sha256(json.dumps(identities).encode()).hexdigest()[:16]
    marker = f"<!-- {prefix}-signature: {signature} -->"
    body += f"\n{marker}"
    if superseded and (target := existing or _issue(label, "closed")):
        _notify_recovered(target, prefix, body, marker)
        return
    if not existing:
        _open(label, f"{title} failing", body)
        return
    _notify(existing, prefix, marker, body)


def _pending_reopen(number: str) -> bool:
    path = f"repos/{os.environ['GITHUB_REPOSITORY']}/issues/{number}/timeline?per_page=100"
    pages = json.loads(_gh("api", "--paginate", "--slurp", path))
    for page in reversed(pages):
        for event in reversed(page):
            if event["event"] == "reopened":
                return True
            if (
                event["event"] == "commented"
                and (event.get("user") or {}).get("login") == "github-actions[bot]"
                and "-signature:" in event["body"]
            ):
                return False
    return False


def _notify(existing: str, prefix: str, marker: str, body: str) -> None:
    entries, original, revisions = _failure_record(existing, prefix)
    latest = max(reversed(entries), key=_position, default="")
    position = _position(body)
    if any(_position(entry) == position and marker in entry.splitlines() for entry in entries) and not _pending_reopen(
        existing
    ):
        return
    if _position(latest) > position:
        if marker in latest.splitlines() and not _pending_reopen(existing):
            return
        _gh("issue", "comment", existing, "--body", f"@{OWNER} Earlier undelivered failure:\n{body}")
        return
    if marker in latest.splitlines() and not _pending_reopen(existing):
        if original:
            history = "".join(f"\nUnresolved source: {rev}" for rev in sorted(revisions) if rev not in body)
            if (
                any("- Unverified tested source." in entry for entry in entries)
                and "- Unverified tested source." not in body
            ):
                history += "\n- Unverified tested source."
            _gh("issue", "edit", existing, "--body", body + history)
        elif prefix == "trunk-uat" or position[1] > 1:
            _gh("issue", "comment", existing, "--body", body)
        return
    _gh("issue", "comment", existing, "--body", f"@{OWNER}\n{body}")


def _missing_evidence(jobs: list[Job] | None, key: str) -> bool:
    return jobs is not None and not any(
        _matches(key, job["name"]) and job["conclusion"] in {"failure", "timed_out", "cancelled"} for job in jobs
    )


def _classify(
    results: dict[str, str], validation: Validation
) -> tuple[dict[str, set[str]], set[str], set[str], set[str]]:
    jobs = (
        validation.jobs
        if validation.jobs is not None
        else _jobs()
        if {"failure", "cancelled"}.intersection(results.values())
        else []
    )
    causes: dict[str, set[str]] = {}
    failed_keys = {key for key, outcome in results.items() if outcome == "failure"}
    timeouts = set()
    deadline = time.monotonic() + 45
    unknown = {key for key, value in results.items() if value == "cancelled"}
    for key, outcome in results.items():
        if outcome not in {"failure", "cancelled"}:
            continue
        causes[key] = set()
        if jobs is None:
            causes[key].add(f"job evidence unavailable in run {validation.run_id}")
        if outcome == "failure" and _missing_evidence(jobs, key):
            print(f"::warning::No failed job evidence matched {key}")
            causes[key].add(f"{key} evidence unavailable in run {validation.run_id}")
        for job in jobs or ():
            if not _matches(key, job["name"]):
                continue
            conclusion = job["conclusion"]
            if conclusion in {"cancelled", "timed_out", "failure"}:
                unknown.discard(key)
            if conclusion == "timed_out" or (conclusion == "cancelled" and job.get("steps")):
                timeouts.add(key)
                causes[key].add(f"timeout: {job['name']}")
                if key == "qualification-report":
                    causes[key].add(f"incomplete qualification in run {validation.run_id}")
            elif conclusion == "failure":
                failed_keys.add(key)
            if conclusion == "failure" or (
                key in timeouts and conclusion in {"timed_out", "cancelled"} and job.get("steps")
            ):
                causes[key].update(_causes(job, deadline, validation.run_id))
    return causes, failed_keys, timeouts, unknown


def _prior_results(workflow: str, keys: dict[str, Job], validation: Validation) -> dict[str, Job]:
    results = {}
    for key in keys:
        matched = [job for job in validation.jobs or [] if _matches(key, job["name"])]
        if not matched:
            continue
        states = {job["conclusion"] for job in matched}
        result = next(
            (state for state in ("failure", "timed_out", "cancelled", "skipped", "success") if state in states),
            "failure",
        )
        results[key] = {"result": "failure" if result == "timed_out" else result}
    report = _report_job(workflow, validation.jobs or [])
    if "drift-gate" in results and " drift=false" in report.get("name", ""):
        results["drift-gate"]["outputs"] = {"run": "false"}
    if "validate-input" in results:
        deselected = re.search(r" deselected=([a-z0-9,]*)", report.get("name", ""))
        if deselected:
            results["validate-input"]["outputs"] = {"deselected": deselected[1]}
        if " live=true " in report.get("name", ""):
            results["validate-input"]["live_schedule"] = True
    if "plan" in results:
        action = re.search(r" action=(skip|defer|run)\b", report.get("name", ""))
        if action:
            results["plan"]["outputs"] = {"action": action[1]}
        elif report.get("conclusion") == "skipped" and all(
            value["result"] == "skipped" for key, value in results.items() if key != "plan"
        ):
            results["plan"]["outputs"] = {"action": "skip"}
    return results


def _idle_plan(needs: dict[str, Job]) -> bool:
    plan = needs.get("plan", {})
    return (
        plan.get("result") == "success"
        and plan.get("outputs", {}).get("action") in {"skip", "defer"}
        and all(job["result"] == "skipped" for key, job in needs.items() if key != "plan")
    )


def _deselected(workflow: str, needs: dict[str, Job]) -> set[str]:
    if workflow != "docker-integration":
        return set()
    selector = needs.get("validate-input", {})
    if selector.get("live_schedule"):
        return needs.keys() - LIVE_PLATFORM_JOBS - {"validate-input"}
    names = set(selector.get("outputs", {}).get("deselected", "").split(",")) - {""}
    return {key for key in needs if key.removeprefix("mirror-").removesuffix("-server") in names}


def _unexpected_skips(
    workflow: str, validation: Validation, results: dict[str, str], needs: dict[str, Job]
) -> set[str]:
    if validation.event != "schedule":
        return set()
    skipped = {key for key, value in results.items() if value == "skipped"}
    if workflow == "nightly-v2":
        if needs.get("drift-gate", {}).get("outputs", {}).get("run") == "false":
            skipped.discard("drift")
        for domain, helper in HELPERS.items():
            if results.get(helper) in {"cancelled", "failure"}:
                skipped.discard(domain)
    elif workflow == "docker-integration":
        if results.get("validate-input") in {"cancelled", "failure"}:
            return set()
        skipped = {key for key in skipped if results.get(f"mirror-{key}") not in {"failure", "cancelled"}}
        skipped -= _deselected(workflow, needs)
    elif workflow == "trunk-uat":
        if _idle_plan(needs) or results.get("plan") in {"failure", "cancelled"}:
            return set()
        if {results.get("admit"), results.get("images")} & {"failure", "cancelled"}:
            return skipped & {"record"}
    return skipped


def _needs_reconciliation(workflow: str, validation: Validation, prior: dict[str, Job]) -> bool:
    jobs = validation.jobs or []
    report = _report_job(workflow, jobs)
    return any(
        job is not report and _failed_job(job) and not any(_matches(key, job["name"]) for key in prior) for job in jobs
    )


def _report_unmapped(workflow: str, validation: Validation, errors: list[str]) -> None:
    label = f"incident:{workflow}-unmapped"
    try:
        _report(
            label,
            f"Unmapped failure in {workflow}",
            "unmapped",
            "failure",
            [f"run-{validation.run_id}-{validation.attempt}"],
            ["Historical job no longer matches the workflow inventory; inspect the linked attempt."],
            {},
            workflow,
            validation,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError):
        errors.append(label)


def _deliver_current(workflow: str, current: Validation, needs: dict[str, Job], errors: list[str]) -> None:
    if current.attempt > 1:
        try:
            jobs = _attempt_jobs(current.run_id, current.attempt)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError) as exc:
            raise SystemExit("Could not identify validation attempt") from exc
        if not _delivery_retry(workflow, jobs):
            rerun = Validation(current.run_id, current.attempt, current.sha, current.event, current.source, jobs)
            _deliver(workflow, rerun, _prior_results(workflow, needs, rerun), False, errors)
    else:
        _deliver(workflow, current, needs, False, errors)


def _undelivered(workflow: str, validation: Validation, prior: dict[str, Job]) -> tuple[dict[str, Job], set[str]]:
    outstanding = set()
    delivered = set()
    results = {key: job["result"] for key, job in prior.items()}
    candidates = {key for key, result in results.items() if result in {"failure", "cancelled"}}
    candidates.update(_unexpected_skips(workflow, validation, results, prior))
    for label, _, prefix, _, failed, outcomes in _domains(workflow, prior, results, candidates, set()):
        if not failed:
            continue
        target = _issue(label, "open") or _issue(label, "closed")
        if target and not _pending_reopen(target):
            entries, _, _ = _failure_record(target, prefix)
            if any(f"- Run: {validation.url}" in entry.splitlines() for entry in entries):
                delivered.add(label)
                continue
        outstanding.update(outcomes)
    return {key: value for key, value in prior.items() if key in outstanding}, delivered


def main(workflow: str) -> None:
    event = os.environ["GITHUB_EVENT_NAME"]
    if os.environ["GITHUB_REF"] != "refs/heads/develop" or not (
        event == "schedule" or (workflow == "nightly-v2" and event == "workflow_dispatch")
    ):
        return
    current = Validation(
        int(os.environ["GITHUB_RUN_ID"]),
        int(os.environ.get("GITHUB_RUN_ATTEMPT", "1")),
        os.environ["GITHUB_SHA"],
        event,
        os.environ.get("SOURCE_SHA", ""),
    )
    needs = json.loads(os.environ["NEEDS_JSON"])
    if workflow == "docker-integration" and os.environ.get("LIVE_SCHEDULE") == "true":
        needs["validate-input"]["live_schedule"] = True
    errors = []
    _deliver_current(workflow, current, needs, errors)
    pending: list[Validation] = []
    try:
        report_only = _failed_attempts(current, workflow, pending)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError):
        print("::warning::Cannot verify previous incident delivery; recovery disabled")
        report_only = False
        errors.append("Actions history")
    for validation in reversed(pending):
        prior = _prior_results(workflow, needs, validation)
        if _needs_reconciliation(workflow, validation, prior):
            _report_unmapped(workflow, validation, errors)
        try:
            outstanding, delivered = _undelivered(workflow, validation, prior)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError):
            errors.append(f"delivery history {validation.url}")
            continue
        if outstanding:
            _deliver(workflow, validation, outstanding, False, errors, delivered=delivered)
    if report_only and not errors:
        _deliver(workflow, current, needs, True, errors, recovery_only=True)
    if errors:
        raise SystemExit(f"Incident delivery failed for {errors}")


def _domains(workflow: str, needs: dict[str, Job], results: dict[str, str], failed_keys: set[str], timeouts: set[str]):
    nightly = workflow == "nightly-v2"
    domains = [key for key in results if key not in HELPERS.values()] if nightly else [workflow]
    if nightly:
        domains.extend(
            domain for domain, helper in HELPERS.items() if domain not in results and helper in failed_keys | timeouts
        )
    for domain in domains:
        if nightly:
            label, title, prefix = f"t3:{domain}", f"Nightly T3 {domain}", "t3"
            legs = [domain]
            if domain in HELPERS:
                legs.append(HELPERS[domain])
            result = results.get(domain, "skipped")
        else:
            title, prefix = REPORTS[workflow]
            deselected = _deselected(workflow, needs)
            legs = [key for key in results if key not in deselected]
            live_only = bool(set(legs) & LIVE_PLATFORM_JOBS) and set(legs) <= LIVE_PLATFORM_JOBS | {"validate-input"}
            if live_only:
                title, prefix = LIVE_PLATFORM_REPORT
            label = f"incident:{workflow}-{'live-' if live_only else ''}red"
            complete = (REQUIRED[workflow] - deselected) <= results.keys() and {results[key] for key in legs} == {
                "success"
            }
            result = "success" if complete else "skipped"
        outcomes = {key: results.get(key, "skipped") for key in legs}
        failed = [key for key in legs if key in failed_keys]
        failed.extend(f"timeout:{key}" for key in legs if key in timeouts)
        if failed:
            result = "failure"
        elif any(results.get(key) == "cancelled" for key in legs):
            result = "cancelled"
        elif (
            nightly
            and result == "success"
            and (
                "skipped" in outcomes.values()
                or (domain == "throughput" and results.get("throughput-cedardb") != "success")
                or (domain == "sql-execution-gate-obt" and results.get("mirror-postgres17") != "success")
            )
        ):
            result = "skipped"
        elif domain == "drift" and result == "skipped":
            selected = needs.get("drift-gate", {}).get("outputs", {}).get("run", "unknown")
            print(f"Drift not selected: drift-gate chose run={selected}.")
        yield label, title, prefix, result, failed, outcomes


def _delivery_results(
    workflow: str,
    validation: Validation,
    needs: dict[str, Job],
    results: dict[str, str],
    delivery_errors: list[str],
) -> tuple[dict[str, set[str]], set[str], set[str], set[str]]:
    causes, failed_keys, timeouts, unknown = _classify(results, validation)
    for key in _unexpected_skips(workflow, validation, results, needs):
        failed_keys.add(key)
        causes[key] = {f"required job skipped: {key}"}
        if validation.jobs is None:
            delivery_errors.append(key)
    return causes, failed_keys, timeouts, unknown


def _deliver(
    workflow: str,
    validation: Validation,
    needs: dict[str, Job],
    report_only: bool,
    delivery_errors: list[str],
    *,
    recovery_only: bool = False,
    delivered: set[str] | None = None,
) -> None:
    if workflow == "trunk-uat" and _idle_plan(needs):
        return
    results = {key: value["result"] for key, value in needs.items()}
    if recovery_only:
        causes, timeouts, unknown = {}, set(), set()
        failed_keys = {key for key, state in results.items() if state == "failure"}
    else:
        causes, failed_keys, timeouts, unknown = _delivery_results(
            workflow, validation, needs, results, delivery_errors
        )
    for label, title, prefix, result, failed, outcomes in _domains(workflow, needs, results, failed_keys, timeouts):
        if delivered and label in delivered:
            continue
        if (validation.jobs is not None and not failed) or (recovery_only and result != "success"):
            continue
        manual = workflow in MANUAL_RECOVERY
        if result == "success" and (manual or not report_only):
            continue
        try:
            superseded = bool(
                failed
                and not manual
                and validation.jobs is not None
                and not _current_run(workflow, outcomes, validation, red=True)
            )
            _report(
                label,
                title,
                prefix,
                result,
                failed,
                [cause for key in outcomes for cause in causes.get(key, set())],
                outcomes,
                workflow,
                validation,
                superseded,
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError):
            print(f"::error::Could not update {label}")
            delivery_errors.append(label)

    if unknown:
        print(f"::warning::No execution evidence for {sorted(unknown)}")
        delivery_errors.append("classify cancellations")


if __name__ == "__main__":
    main(sys.argv[1])
