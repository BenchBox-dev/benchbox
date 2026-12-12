from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from typing import Any

OWNER = "joeharris76"
HELPERS = {
    "throughput": "throughput-signal",
    "drift": "drift-gate",
    "fullspec-cedardb": "mirror-cedardb",
    "throughput-cedardb": "mirror-cedardb",
}
REPORTS = {
    "docker-integration": ("Scheduled Docker integration", "docker-integration"),
    "trunk-uat": ("Scheduled Trunk UAT", "trunk-uat"),
    "tpcds-official-qualification": ("TPC-DS official qualification report", "tpcds-qualification"),
}
DISPLAY_NAMES = {"gate": "trunk UAT gate", "record": "trunk UAT record", "drift-gate": "t3:drift | gate"}
Job = dict[str, Any]


def _gh(*args: str) -> str:
    return subprocess.check_output(["gh", *args], encoding="utf-8", errors="replace").strip()


def _matches(key: str, name: str) -> bool:
    if name == key or name.startswith((key + " / ", key + " (")):
        return True
    if key in DISPLAY_NAMES:
        return name == DISPLAY_NAMES[key]
    if key.startswith("uat-stage"):
        return name.startswith(f"UAT stage {key[-1]} ")
    return name != DISPLAY_NAMES["drift-gate"] and (name == f"t3:{key}" or name.startswith(f"t3:{key} | "))


def _summary(log: str) -> str:
    error = ""
    for line in log.splitlines():
        line = re.sub(r"\x1b\[[0-9;]*m", "", line)
        line = re.sub(r"^\d{4}-\d\d-\d\dT\S+Z\s+", "", line).strip()
        if line.startswith(("[sweep] FAILED CELL ", "FAILED CELL ", "FAILED tests/", "ERROR tests/")):
            return line.partition(" log=")[0]
        if not error and line.startswith(("##[error]", "Error: ", "ERROR: ", "AssertionError:")):
            if not line.startswith("##[error]Process completed with exit code"):
                error = line.removeprefix("##[error]")
    return error


def _cause(job: Job) -> str:
    try:
        summary = _summary(_gh("api", f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/jobs/{job['id']}/logs"))
    except subprocess.CalledProcessError:
        print(f"::warning::Could not read failure log for job {job['id']}; using failed step")
        summary = ""
    steps = job.get("steps") or []
    step = next((s["name"] for s in steps if s["conclusion"] == "failure"), "failure")
    return f"{job['name']}: {summary or step}"[:500].replace("`", "'").replace("\n", " ")


def _jobs() -> list[Job]:
    path = f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}/jobs?per_page=100"
    try:
        pages = json.loads(_gh("api", "--paginate", "--slurp", path))
    except (subprocess.CalledProcessError, json.JSONDecodeError):
        print("::warning::GitHub jobs API unavailable; cannot identify timeouts or failure causes")
        return []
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
        _gh("issue", "comment", recent, "--body", body)
        try:
            _gh("issue", "edit", recent, "--add-assignee", OWNER)
        except subprocess.CalledProcessError:
            print(f"::warning::Reopened #{recent} but could not assign {OWNER}")
        return
    try:
        _gh("label", "create", label, "--color", "B60205", "--description", title)
    except subprocess.CalledProcessError:
        print(f"Label {label} may already exist; trying issue creation")
    args = ("issue", "create", "--label", label, "--title", title, "--body", body)
    try:
        _gh(*args, "--assignee", OWNER)
    except subprocess.CalledProcessError:
        if _issue(label, "open"):
            print(f"::warning::Check assignment of {label} to {OWNER}")
        else:
            print(f"::warning::Could not create {label} with {OWNER}; creating without assignment")
            _gh(*args)


def _report(label: str, title: str, prefix: str, result: str, failed: list[str], causes: list[str]) -> None:
    print(f"{label}: {result}")
    if result == "skipped":
        return
    existing = _issue(label, "open")
    run = os.environ["RUN_URL"]
    sha = os.environ.get("SOURCE_SHA") or os.environ["GITHUB_SHA"]
    if not failed:
        if existing and result == "success":
            _gh("issue", "comment", existing, "--body", f"{title} passed at {sha}: {run}")
            _gh("issue", "close", existing, "--reason", "completed")
        elif existing and prefix == "t3" and result == "cancelled":
            _gh("issue", "comment", existing, "--body", f"{title} has no verdict (cancelled or timed out): {run}")
        return
    signature = ",".join(sorted(failed))
    body = f"{title} failed.\n\n- Run: {run}\n- Commit: {sha}\n- Failed jobs: {signature}"
    if prefix == "t3":
        body += f"\n- Domain job result: {result}. See {os.environ['DOC_URL']} for the response policy."
        if "mirror-cedardb" in failed:
            body += "\n- CedarDB image mirror infrastructure failed."
        if "drift-gate" in failed:
            body += "\n- Drift selection (drift-gate) failed."
        if "throughput-signal" in failed:
            body += "\n- The nightly/throughput-uat commit status was not published."
    if causes:
        detail = "\n".join(f"- `{cause}`" for cause in sorted(causes))
        body += f"\n{detail}"
        signature += ":" + hashlib.sha256(detail.encode()).hexdigest()[:16]
    marker = f"<!-- {prefix}-signature: {signature} -->"
    body += f"\n{marker}"
    if not existing:
        _open(label, f"{title} failing", body)
        return
    issue = json.loads(_gh("issue", "view", existing, "--json", "body,comments"))
    for entry in [*reversed(issue["comments"]), issue]:
        if f"<!-- {prefix}-signature:" in entry["body"]:
            if marker in entry["body"].splitlines():
                return
            break
    _gh("issue", "comment", existing, "--body", body)


def main(workflow: str) -> None:
    nightly = workflow == "nightly-v2"
    event = os.environ["GITHUB_EVENT_NAME"]
    if os.environ["GITHUB_REF"] != "refs/heads/develop" or not (
        event == "schedule" or (nightly and event == "workflow_dispatch")
    ):
        return
    needs = json.loads(os.environ["NEEDS_JSON"])
    results = {key: value["result"] for key, value in needs.items()}
    jobs = _jobs() if {"failure", "cancelled"}.intersection(results.values()) else []
    causes = {}
    for key, result in results.items():
        if result not in {"failure", "cancelled"}:
            continue
        matching = [job for job in jobs if _matches(key, job["name"])]
        if result == "cancelled" and any(j["conclusion"] == "cancelled" and j.get("steps") for j in matching):
            results[key] = "timeout"
        if result == "failure":
            causes[key] = [_cause(job) for job in matching if job["conclusion"] == "failure"]
    domains = [key for key in results if key not in HELPERS.values()] if nightly else [workflow]
    for domain in domains:
        if nightly:
            label, title, prefix = f"t3:{domain}", f"Nightly T3 {domain}", "t3"
            legs = [domain]
            if domain in HELPERS:
                legs.append(HELPERS[domain])
            result = results[domain]
        else:
            title, prefix = REPORTS[workflow]
            label = f"incident:{workflow}-red"
            legs = list(results)
            result = "success" if "success" in results.values() else "skipped"
        failed = [
            f"timeout:{key}" if results[key] == "timeout" else key
            for key in legs
            if results.get(key) in {"failure", "timeout"}
        ]
        if failed:
            result = "failure"
        elif any(results.get(key) == "cancelled" for key in legs):
            result = "cancelled"
        elif domain == "drift" and result == "skipped":
            selected = needs["drift-gate"].get("outputs", {}).get("run", "unknown")
            print(f"Drift not selected: drift-gate chose run={selected}.")
        _report(label, title, prefix, result, failed, [cause for key in legs for cause in causes.get(key, [])])


if __name__ == "__main__":
    main(sys.argv[1])
