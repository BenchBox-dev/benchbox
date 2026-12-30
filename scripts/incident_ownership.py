from __future__ import annotations

import argparse
import asyncio
import os
import re
import subprocess
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from scripts.incident_response import GAP, REPOSITORY, Record, github, last_opening, overdue, timeline
from scripts.release_canary_freshness import tested_commit
from scripts.scheduled_incident_report import LIVE_PLATFORM_REPORT, MANUAL_RECOVERY, OWNER, REPORTS

REMOTE = f"https://github.com/{REPOSITORY}.git"
PREFIX = "github-incident-"
BOT_ID = 41898282
SITE_APP_ID = 340334455
REPORTERS = ("github-actions[bot]", "benchbox-site-bridge[bot]")
WORKER = "incident-ownership"
REPORTS_ONLY = {"Soundness merge digest", "Green-but-unmerged PR sweep"}
SCHEDULED_REPORTS = {f"incident:{workflow}-red": (workflow, *report) for workflow, report in REPORTS.items()}
SCHEDULED_REPORTS["incident:docker-integration-live-red"] = ("docker-integration", *LIVE_PLATFORM_REPORT)
ALERTS = {
    "Fast-tier duration is over its ceiling",
    "Normalized fast and medium duration sums are rising",
    "Comment policy nightly scan failed on develop",
    "Corpus extraction trigger: a monthly signal holds",
}


def actions(user: Record) -> bool:
    return user.get("id") == BOT_ID and user.get("type") == "Bot"


def site_app(user: Record) -> bool:
    return user.get("id") == SITE_APP_ID and user.get("type") == "Bot"


def category(issue: Record) -> str | None:
    if "pull_request" in issue:
        return None
    labels = {label["name"] for label in issue["labels"]}
    if site_app(issue["user"]):
        return "automation" if "site-bundle-undeployed" in labels else "triage"
    if not actions(issue["user"]):
        return None
    title = issue["title"]
    if GAP in labels:
        return "review"
    if title in REPORTS_ONLY or title.startswith("Soundness merge digest: release/"):
        return None
    if (
        labels & {"ci-coverage-map", "incident:release-canary-red"}
        or not labels.isdisjoint(SCHEDULED_REPORTS)
        or any(label.startswith("t3:") and title == f"Nightly T3 {label[3:]} failing" for label in labels)
    ):
        return "scheduled"
    if labels & {"site-bundle-failed", "omp-pin-bump-red"} or title in ALERTS:
        return "automation"
    if title.startswith("benchbox-datagen ") and title.endswith(" fails the contract or parity gates"):
        return "datagen"
    return "triage"


class Tracker:
    def __init__(self, session: Any) -> None:
        self.session = session

    async def connect(self) -> None:
        await self.session.initialize()
        result = await self.session.call_tool("get_instructions", {"expect_store": REPOSITORY})
        lines = result.content[0].text.splitlines()
        if result.isError or f"Remote: {REMOTE}" not in lines or "Branch: todo-state" not in lines:
            raise RuntimeError("Refusing an unexpected incident tracker")

    async def call(self, name: str, **args: Any) -> Record:
        if name not in {"list_items", "show_item"} and "operation_id" not in args:
            args["operation_id"] = uuid.uuid4().hex
        result = await self.session.call_tool(name, args)
        payload = result.structuredContent
        if payload and payload.get("code") == "E_UNKNOWN" and "operation_id" in args:
            result = await self.session.call_tool(name, args)
            payload = result.structuredContent
        if result.isError or not payload or not payload.get("ok") or payload["data"].get("stale"):
            raise RuntimeError(f"Tracker {name} failed: {(payload or {}).get('code', 'unavailable')}")
        return payload["data"]

    async def rows(self, text: str, status: str | None = None) -> list[Record]:
        rows: list[Record] = []
        cursor = None
        while True:
            page = await self.call("list_items", text=text, status=status, cursor=cursor, limit=30)
            rows.extend(page["items"])
            cursor = page.get("next_cursor")
            if not cursor:
                if len(rows) != page["total"]:
                    raise RuntimeError("Incomplete incident task inventory")
                return rows


async def linked_tasks(tracker: Tracker, number: int) -> list[Record]:
    rows = {row["id"]: row for row in await tracker.rows(f"#{number}")}
    for row in await tracker.rows(f"{PREFIX}{number}"):
        rows[row["id"]] = row
    tasks = []
    url = f"https://github.com/{REPOSITORY}/issues/{number}".lower()
    for key in rows:
        task = await tracker.call("show_item", id=key)
        if "links_continuation" in task or ("links" not in task and "sections" in task):
            raise RuntimeError("Incomplete issue links; resolve manually before importing")
        if any(link.lower().rstrip("/") == url for link in task.get("links", [])):
            tasks.append(task)
    return tasks


async def ensure_task(tracker: Tracker, issue: Record, events: list[Record], kind: str, apply: bool) -> None:
    number = int(issue["number"])
    tasks = await linked_tasks(tracker, number)
    active = [task for task in tasks if task["status"] not in {"done", "dropped"}]
    if len(active) > 1:
        raise RuntimeError(f"Multiple active tasks for #{number}; reconcile them before creating another")
    if active:
        print(f"#{number}: retained {active[0]['id']}")
        return
    key = f"{PREFIX}{number}"
    opening = last_opening(issue, events)
    if opening is not issue:
        key += f"-{int(opening['id'])}"
    elif tasks:
        raise RuntimeError(f"#{number} still open with terminal work; manual reconciliation required")
    if any(task["id"] == key for task in tasks):
        raise RuntimeError(f"#{number} already has a terminal task for this opening")
    print(f"#{number}: create {key} ({kind})")
    if apply:
        await tracker.call("create_item", **_task_scope(issue, key, kind, tasks))


def _task_scope(issue: Record, key: str, kind: str, tasks: list[Record]) -> Record:
    owners = ", ".join(user["login"] for user in issue["assignees"]) or OWNER
    number = int(issue["number"])
    prior = ", ".join(sorted(task["id"] for task in tasks if task["id"] != key))
    producer = ""
    if kind == "scheduled":
        labels = issue["labels"]
        producer = labels[0]["name"] if len(labels) == 1 else "ambiguous"
        if not re.fullmatch(r"[a-z0-9:_-]+", producer):
            producer = "unrecognized"
    return {
        "id": key,
        "title": f"Investigate {kind} incident #{number}",
        "priority": "high",
        "description": (
            f"Response owner: {owners}. Respond on #{number} within 24 hours of opening or reopening. "
            "Inspect the linked producer evidence and isolate the cause. No threshold changes, blanket skips or "
            "unverified closure. Review gaps require a linked disposition under merge-and-trunk governance."
            + (f" Producer: {producer}." if producer else "")
            + (f" Previous tasks: {prior}." if prior else "")
        ),
        "links": [f"https://github.com/{REPOSITORY}/issues/{number}"],
        "acceptance": [
            "Identify the failing run or finding, affected revision and owner. Keep unverifiable evidence open.",
            "Link a verified recovery or reviewed correction with regression evidence. A deferral is not a pass.",
        ],
    }


def recovery(issue: Record, events: list[Record]) -> str | None:
    if (
        category(issue) != "scheduled"
        or issue["state"] != "closed"
        or issue["state_reason"] != "completed"
        or len(issue["labels"]) != 1
        or len(events) < 2
    ):
        return None
    receipt, closure = events[-2:]
    if (
        closure["event"] != "closed"
        or not actions(closure["actor"])
        or receipt["event"] != "commented"
        or not actions(receipt["user"])
        or receipt["updated_at"] != receipt["created_at"]
        or receipt["created_at"] < last_opening(issue, events)["created_at"]
    ):
        return None
    label = issue["labels"][0]["name"]
    if label == "ci-coverage-map":
        marker = "Coverage map is healthy: newest coverage map is current and recent map-producing trunk-coverage runs pass. "
        workflow = "trunk-coverage"
        pattern = re.escape(marker) + r"(?P<url>\S+)"
    elif label == "incident:release-canary-red":
        workflow = "release-canary"
        pattern = r"Release canary is green again at `(?P<sha>[0-9a-f]{9,40})`: (?P<url>\S+)\n\nClosing this incident\."
    else:
        if label.startswith("t3:"):
            workflow, prefix, title = "nightly-v2", "t3", f"Nightly T3 {label[3:]}"
        else:
            workflow, title, prefix = SCHEDULED_REPORTS[label]
            if workflow in MANUAL_RECOVERY:
                return None
        pattern = (
            rf"{re.escape(title)} passed at (?P<sha>[0-9a-f]{{40}}): (?P<url>\S+)\n<!-- {prefix}-recovery: (?P=sha) -->"
        )
    match = re.fullmatch(pattern, receipt["body"].strip())
    if not match:
        return None
    url = match["url"]
    sha = match.groupdict().get("sha")
    target = re.fullmatch(r"https://github.com/benchbox-dev/benchbox/actions/runs/(\d+)(?:/attempts/(\d+))?", url, re.I)
    if not target:
        return None
    run = github(f"actions/runs/{target[1]}")
    attempt = int(target[2] or 1)
    if not (
        run["path"] == f".github/workflows/{workflow}.yml"
        and run["event"] == "schedule"
        and run["head_branch"] == "develop"
        and run["status"] == "completed"
        and run["conclusion"] == "success"
        and run["run_attempt"] == attempt
        and last_opening(issue, events)["created_at"] <= run["created_at"] <= receipt["created_at"]
    ):
        return None
    if workflow == "release-canary":
        checked, problem = tested_commit(REPOSITORY, run, require_summary=True)
        if problem or not sha or not checked.startswith(sha):
            return None
    elif sha is not None and not run["head_sha"].startswith(sha):
        return None
    return url


def _untouched(task: Record, scope: Record, claim_id: str | None = None) -> bool:
    history = task.get("sessions", {})
    last = history.get("last", {})
    return (
        history.get("total") == (2 if claim_id else 1)
        and last.get("actor") == WORKER
        and last.get("op") == ("take" if claim_id else "create")
        and (not claim_id or last.get("op_id") == claim_id)
        and all(task.get(field) == value for field, value in scope.items())
        and not task.get("needs", {}).get("total")
        and not any(
            task.get(field)
            for field in (
                "context",
                "context_continuation",
                "decisions",
                "decisions_continuation",
                "open_deferrals",
                "acceptance_met",
                "not_before",
                "batch",
            )
        )
    )


async def close_recovered(tracker: Tracker, row: Record, number: int, apply: bool) -> None:
    key = row["id"]
    if row["title"] != f"Investigate scheduled incident #{number}" or not row["ready"]:
        return
    issue = github(f"issues/{number}")
    tasks = await linked_tasks(tracker, number)
    active = [task for task in tasks if task["status"] not in {"done", "dropped"}]
    scope = _task_scope(issue, key, "scheduled", tasks)
    if len(active) != 1 or active[0].get("claim") or not _untouched(active[0], scope):
        return
    events = timeline(number)
    proof = recovery(issue, events)
    if not proof or any(event["event"] == "commented" and not actions(event["user"]) for event in events):
        print(f"::warning::No unattended verified recovery for {key}; retaining task")
        return
    print(f"{key}: verified recovery {proof}")
    if not apply:
        return
    claim_id = uuid.uuid4().hex
    claim = await tracker.call("take", id=key, operation_id=claim_id)
    args = {"id": key, "generation": claim["claim"]["generation"]}
    finished = False
    try:
        current = github(f"issues/{number}")
        if current["state"] != "closed" or current["updated_at"] != issue["updated_at"]:
            raise RuntimeError(f"Issue #{number} changed during recovery")
        if not _untouched(await tracker.call("show_item", id=key), scope, claim_id):
            raise RuntimeError(f"Task {key} changed during recovery")
        await tracker.call(
            "finish", **args, closing_note=f"Scheduled producer confirmed recovery of #{number}: {proof}"
        )
        finished = True
    finally:
        if not finished:
            await tracker.call("release", **args)


@contextmanager
def _record_failure(number: int, failures: list[str]) -> Iterator[None]:
    try:
        yield
    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
        failures.append(f"#{number}: {error}")


async def reconcile(tracker: Tracker, *, apply: bool) -> None:
    issues = [
        issue
        for reporter in REPORTERS
        for issue in github(f"issues?state=open&creator={quote(reporter)}&per_page=100", pages=True)
    ]
    opened = {int(issue["number"]) for issue in issues}
    failures: list[str] = []
    for issue in issues:
        number = int(issue["number"])
        with _record_failure(number, failures):
            kind = category(issue)
            if not kind:
                continue
            events = timeline(number)
            if kind == "triage":
                print(f"::warning::Unrecognized automation issue #{number} needs triage")
            if overdue(issue, events, datetime.now(UTC)):
                print(f"::warning::First response overdue for #{number}")
            if apply and not issue["assignees"]:
                issue = github(f"issues/{number}")
                if issue["state"] != "open" or category(issue) != kind:
                    continue
                if not issue["assignees"]:
                    issue = github(f"issues/{number}/assignees", assign=OWNER)
                    if OWNER not in {user["login"] for user in issue["assignees"]}:
                        raise RuntimeError(f"Could not assign #{number}")
            await ensure_task(tracker, issue, events, kind, apply)
    for row in await tracker.rows(PREFIX, status="open"):
        match = re.fullmatch(r"github-incident-(\d+)(?:-\d+)?", row["id"])
        if match and int(match[1]) not in opened:
            with _record_failure(int(match[1]), failures):
                await close_recovered(tracker, row, int(match[1]), apply)
    if failures:
        raise RuntimeError("Incident reconciliation incomplete: " + "; ".join(failures))


async def main() -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.apply and (
        os.environ.get("GITHUB_REPOSITORY", "").lower() != REPOSITORY.lower()
        or os.environ.get("GITHUB_REF") != "refs/heads/develop"
        or os.environ.get("GITHUB_EVENT_NAME") not in {"schedule", "workflow_dispatch"}
    ):
        parser.error("Only a trusted develop workflow may apply incident changes")
    server = StdioServerParameters(
        command="tractable-mcp",
        args=["--state-remote", REMOTE, "--state-branch", "todo-state", "--actor", WORKER],
        env={key: os.environ[key] for key in ("GH_TOKEN",) if key in os.environ},
    )
    async with stdio_client(server) as streams, ClientSession(*streams) as session:
        tracker = Tracker(session)
        await tracker.connect()
        await reconcile(tracker, apply=args.apply)


if __name__ == "__main__":
    asyncio.run(main())
