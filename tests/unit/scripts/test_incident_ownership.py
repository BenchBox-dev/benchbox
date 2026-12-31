from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from scripts import incident_ownership as ownership, incident_response as response, release_blocker_check as release

pytestmark = [pytest.mark.unit, pytest.mark.fast]
BOT = {"type": "Bot", "id": 41898282, "login": "github-actions[bot]"}
OPENED = "2026-12-23T03:54:50Z"
CLOSED = "2026-12-24T04:37:31Z"
SHA = "8" * 40
URL = "https://github.com/BenchBox-dev/benchbox/actions/runs/121/attempts/1"


def incident():
    return {
        "number": 7,
        "created_at": OPENED,
        "updated_at": CLOSED,
        "state": "open",
        "user": BOT,
        "labels": [{"name": "t3:security"}],
        "assignees": [{"login": "maintainer"}],
        "title": "Nightly T3 security failing",
    }


def recovery_evidence():
    issue = dict(incident(), state="closed", state_reason="completed")
    receipt = {
        "event": "commented",
        "user": BOT,
        "created_at": CLOSED,
        "updated_at": CLOSED,
        "body": f"Nightly T3 security passed at {SHA}: {URL}\n<!-- t3-recovery: {SHA} -->",
    }
    run = {
        "event": "schedule",
        "path": ".github/workflows/nightly-v2.yml",
        "head_branch": "develop",
        "head_sha": SHA,
        "status": "completed",
        "conclusion": "success",
        "run_attempt": 1,
        "created_at": "2026-12-24T01:00:00Z",
    }
    return issue, [receipt, {"event": "closed", "actor": BOT}], run


def test_only_actions_incidents_are_imported():
    issue = incident()
    assert ownership.category(issue) == "scheduled"
    assert ownership.category(dict(issue, user={"type": "User", "id": 12, "login": BOT["login"]})) is None
    assert ownership.category(dict(issue, pull_request={})) is None
    assert ownership.category(dict(issue, labels=[], title="Green-but-unmerged PR sweep")) is None
    assert ownership.category(dict(issue, labels=[], title="Soundness merge digest: release/0.5.x")) is None
    assert ownership.category(dict(issue, labels=[], title="new alarm")) == "triage"
    assert ownership.category(dict(issue, labels=[*issue["labels"], {"name": "soundness-review-gap"}])) == "review"


def test_the_website_app_reports_incidents_but_cannot_prove_recovery():
    site_app = {"type": "Bot", "id": 340334455, "login": "benchbox-site-bridge[bot]"}
    undeployed = dict(
        incident(),
        user=site_app,
        labels=[{"name": "site-bundle-undeployed"}],
        title="Site could not deploy a core bundle",
    )
    assert ownership.category(undeployed) == "automation"
    assert ownership.category(dict(undeployed, labels=[])) == "triage"
    assert ownership.category(dict(incident(), user=site_app)) == "triage"
    assert ownership.category(dict(undeployed, user=dict(site_app, id=12))) is None
    assert ownership.category(dict(undeployed, user=dict(site_app, type="User"))) is None
    assert not ownership.actions(site_app)


def test_reconcile_gives_website_incidents_an_owner_and_a_task(monkeypatch):
    issue = dict(
        incident(),
        number=9,
        user={"type": "Bot", "id": 340334455, "login": "benchbox-site-bridge[bot]"},
        labels=[{"name": "site-bundle-undeployed"}],
        assignees=[],
        title="Site could not deploy a core bundle",
    )
    assigned = []

    def github(path, *, pages=False, assign=None):
        if assign:
            assigned.append((path, assign))
            issue["assignees"] = [{"login": assign}]
            return issue
        if pages:
            return [issue] if "creator=benchbox-site-bridge%5Bbot%5D&" in path else []
        return issue

    monkeypatch.setattr(ownership, "github", github)
    monkeypatch.setattr(ownership, "timeline", lambda number: [])
    store = Store()

    asyncio.run(ownership.reconcile(store, apply=True))

    assert assigned == [("issues/9/assignees", ownership.OWNER)]
    assert store.tasks["github-incident-9"]["status"] == "open"


def test_first_response_window_ignores_bots_and_resets_on_reopen():
    issue = incident()
    deadline = datetime.fromisoformat(OPENED) + timedelta(hours=24)
    assert not response.overdue(issue, [], deadline - timedelta(seconds=1))
    assert response.overdue(issue, [], deadline)
    comment = {"event": "commented", "user": BOT, "created_at": OPENED, "author_association": "MEMBER"}
    assert response.overdue(issue, [comment], deadline)
    comment.update(user={"type": "User", "login": "maintainer"}, author_association="NONE")
    assert not response.overdue(issue, [comment], deadline)
    events = [comment, {"event": "reopened", "created_at": CLOSED}]
    assert response.overdue(issue, events, datetime.fromisoformat(CLOSED) + timedelta(days=1))
    comment["created_at"] = CLOSED
    deadline = datetime.fromisoformat(CLOSED) + timedelta(days=1)
    assert response.overdue(issue, events, deadline)
    assert not response.overdue(issue, events + [comment], deadline)


@pytest.mark.parametrize(
    "change",
    [
        {"event": "workflow_dispatch"},
        {"run_attempt": 2},
        {"head_sha": "9" * 40},
        {"path": ".github/workflows/release-canary.yml"},
        {"conclusion": "cancelled"},
        {"created_at": "2026-12-22T00:00:00Z"},
    ],
)
def test_recovery_requires_the_actual_successful_attempt(monkeypatch, change):
    issue, events, run = recovery_evidence()
    monkeypatch.setattr(ownership, "github", lambda path: run)
    assert ownership.recovery(issue, events) == URL
    run.update(change)
    assert ownership.recovery(issue, events) is None


@pytest.mark.parametrize(
    ("name", "label", "title", "marker"),
    [
        (
            "docker-integration",
            "docker-integration-live",
            "Scheduled Docker integration live platforms",
            "docker-integration-live",
        ),
        ("docker-integration", "docker-integration", "Scheduled Docker integration", "docker-integration"),
    ],
)
def test_companion_reports_verify_the_actual_workflow(monkeypatch, name, label, title, marker):
    issue, events, run = recovery_evidence()
    issue["labels"] = [{"name": f"incident:{label}-red"}]
    events[0]["body"] = f"{title} passed at {SHA}: {URL}\n<!-- {marker}-recovery: {SHA} -->"
    monkeypatch.setattr(ownership, "github", lambda path: run)
    assert ownership.category(issue) == "scheduled"
    assert ownership.recovery(issue, events) is None
    run["path"] = f".github/workflows/{name}.yml"
    assert ownership.recovery(issue, events) == URL


@pytest.mark.parametrize(
    ("name", "title", "marker"),
    [
        ("trunk-uat", "Scheduled Trunk UAT", "trunk-uat"),
        ("tpcds-official-qualification", "TPC-DS official qualification report", "tpcds-qualification"),
    ],
)
def test_manual_only_producers_never_auto_finish(monkeypatch, name, title, marker):
    issue, events, run = recovery_evidence()
    issue["labels"] = [{"name": f"incident:{name}-red"}]
    events[0]["body"] = f"{title} passed at {SHA}: {URL}\n<!-- {marker}-recovery: {SHA} -->"
    run["path"] = f".github/workflows/{name}.yml"
    monkeypatch.setattr(ownership, "github", lambda path: run)
    assert ownership.category(issue) == "scheduled"
    assert ownership.recovery(issue, events) is None


def test_canary_requires_matching_checked_revision_not_the_trigger_head(monkeypatch):
    from scripts import release_canary_freshness as canary

    issue, events, run = recovery_evidence()
    issue["labels"] = [{"name": "incident:release-canary-red"}]
    events[0]["body"] = f"Release canary is green again at `{SHA[:9]}`: {URL}\n\nClosing this incident."
    run.update(id=121, path=".github/workflows/release-canary.yml", head_sha="9" * 40)
    monkeypatch.setattr(ownership, "github", lambda path: run)
    listing = [{"id": 44, "name": "release-canary-summary", "expired": False}]
    payload = dict.fromkeys(canary.SUMMARY_RESULT_FIELDS, "success")
    payload.update(commit_sha=SHA, checked_ref="develop", workflow="release-canary.yml", run_id="121")
    monkeypatch.setattr(canary._reuse, "_artifact_listing", lambda repo, run_id: listing)
    monkeypatch.setattr(
        canary._reuse, "_download_artifact", lambda repo, key: {canary.SUMMARY_MEMBER: json.dumps(payload).encode()}
    )
    assert ownership.recovery(issue, events) == URL
    payload["commit_sha"] = run["head_sha"]
    assert ownership.recovery(issue, events) is None
    run["head_sha"] = payload["commit_sha"] = SHA
    payload["run_id"] = "122"
    assert ownership.recovery(issue, events) is None
    payload["run_id"] = "121"
    listing.append(dict(listing[0], id=45))
    assert ownership.recovery(issue, events) is None
    listing.clear()
    assert ownership.recovery(issue, events) is None


def test_staleness_check_requires_its_own_specific_healthy_receipt(monkeypatch):
    issue, events, run = recovery_evidence()
    issue["labels"] = [{"name": "ci-coverage-map"}]
    monkeypatch.setattr(ownership, "github", lambda path: run)
    events[0]["body"] = (
        "Coverage map is healthy: newest coverage map is current and recent map-producing trunk-coverage runs pass. "
        + URL
    )
    assert ownership.recovery(issue, events) is None
    run["path"] = ".github/workflows/trunk-coverage.yml"
    assert ownership.recovery(issue, events) == URL
    events[0]["body"] = "Coverage map check has no verdict: " + URL
    assert ownership.recovery(issue, events) is None


def test_recovery_refuses_manual_or_disputed_closures_and_deferred_evidence():
    issue, events, _ = recovery_evidence()
    assert ownership.recovery(issue, []) is None
    assert ownership.recovery(issue, [events[0], {"event": "closed", "actor": {"type": "User"}}]) is None
    assert ownership.recovery(dict(issue, labels=[{"name": "soundness-review-gap"}]), events) is None
    assert ownership.recovery(dict(issue, labels=[*issue["labels"], {"name": "release-blocking"}]), events) is None
    events[0]["body"] = f"Trunk UAT deferred: {URL}"
    assert ownership.recovery(dict(issue, labels=[{"name": "incident:trunk-uat-red"}]), events) is None


def test_github_reads_all_pages_and_rejects_malformed_page(monkeypatch):
    pages = [[incident()], [dict(incident(), number=8)]]
    monkeypatch.setattr(response, "_gh_output", lambda command: json.dumps(pages))
    assert [issue["number"] for issue in response.github("issues", pages=True)] == [7, 8]
    pages.append({"message": "Forbidden"})
    with pytest.raises(ValueError, match="pagination"):
        response.github("issues", pages=True)


class Store:
    def __init__(self):
        self.tasks = {}
        self.writes = []

    async def rows(self, text, status=None):
        return [
            task
            for key, task in self.tasks.items()
            if (text in key or text in task["title"]) and (status is None or status == task["status"])
        ]

    async def call(self, name, **args):
        key = args["id"]
        if name == "show_item":
            return self.tasks[key]
        self.writes.append(name)
        if name == "create_item":
            assert key not in self.tasks
            sessions = {"total": 1, "last": {"actor": ownership.WORKER, "op": "create"}}
            self.tasks[key] = dict(args, status="open", ready=True, sessions=sessions)
        if name == "take":
            self.tasks[key]["sessions"] = {
                "total": 2,
                "last": {"actor": ownership.WORKER, "op": "take", "op_id": args["operation_id"]},
            }
            return {"claim": {"generation": "generation"}}
        if name == "finish":
            self.tasks[key]["status"] = "done"


@pytest.mark.parametrize("status", ["done", "dropped"])
def test_first_import_after_reopen_cannot_recreate_terminal_work(status):
    store = Store()
    events = [{"event": "reopened", "id": 123, "created_at": CLOSED}]
    asyncio.run(ownership.ensure_task(store, incident(), events, "scheduled", True))
    store.tasks["github-incident-7-123"]["status"] = status
    with pytest.raises(RuntimeError, match="terminal task for this opening"):
        asyncio.run(ownership.ensure_task(store, incident(), events, "scheduled", True))
    assert store.writes == ["create_item"]
    events.append({"event": "reopened", "id": 456, "created_at": "2026-12-26T00:00:00Z"})
    asyncio.run(ownership.ensure_task(store, incident(), events, "scheduled", True))
    assert "github-incident-7-123" in store.tasks["github-incident-7-456"]["description"]


def test_one_episode_preserves_owner_reuses_manual_work_and_links_recurrences():
    store = Store()
    issue = dict(incident(), title="untrusted $(command)")
    asyncio.run(ownership.ensure_task(store, issue, [], "scheduled", True))
    task = store.tasks.pop("github-incident-7")
    assert "maintainer" in task["description"] and "untrusted" not in str(task)
    task.update(status="active", id="existing-work")
    store.tasks[task["id"]] = task
    events = [{"event": "reopened", "id": 123, "created_at": CLOSED}]
    asyncio.run(ownership.ensure_task(store, issue, events, "scheduled", True))
    assert store.writes == ["create_item"]
    task.update(status="done")
    asyncio.run(ownership.ensure_task(store, issue, events, "scheduled", True))
    asyncio.run(ownership.ensure_task(store, issue, events, "scheduled", True))
    assert "existing-work" in store.tasks["github-incident-7-123"]["description"]
    assert store.writes == ["create_item", "create_item"]


@pytest.mark.parametrize(
    "change",
    [{"description": "Check recurrence"}, {"acceptance": ["Verify three nights"]}, {"batch": {"batch_id": "release"}}],
)
def test_manually_amended_scope_survives_proven_recovery(monkeypatch, change):
    store = Store()
    asyncio.run(ownership.ensure_task(store, incident(), [], "scheduled", True))
    task = store.tasks["github-incident-7"]
    task.update(change)
    issue, events, run = recovery_evidence()
    monkeypatch.setattr(ownership, "github", lambda path: issue if path.startswith("issues/") else run)
    monkeypatch.setattr(ownership, "timeline", lambda number: events)
    asyncio.run(ownership.close_recovered(store, task, 7, True))
    assert store.writes == ["create_item"]
    assert task["status"] == "open"


@pytest.mark.parametrize(
    "sessions",
    [
        {},
        {"total": 1, "last": {"actor": "manual", "op": "create"}},
        {"total": 3, "last": {"actor": ownership.WORKER, "op": "create"}},
    ],
)
def test_missing_foreign_or_modified_history_prevents_claim(monkeypatch, sessions):
    store = Store()
    asyncio.run(ownership.ensure_task(store, incident(), [], "scheduled", True))
    task = store.tasks["github-incident-7"]
    task["sessions"] = sessions
    issue, events, run = recovery_evidence()
    monkeypatch.setattr(ownership, "github", lambda path: issue if path.startswith("issues/") else run)
    monkeypatch.setattr(ownership, "timeline", lambda number: events)
    asyncio.run(ownership.close_recovered(store, task, 7, True))
    assert store.writes == ["create_item"]


def test_foreign_claim_history_is_released_without_completion(monkeypatch):
    store = Store()
    asyncio.run(ownership.ensure_task(store, incident(), [], "scheduled", True))
    task = store.tasks["github-incident-7"]
    issue, events, run = recovery_evidence()

    def read_issue(path):
        if not path.startswith("issues/"):
            return run
        if store.writes[-1] == "take":
            task["sessions"]["last"]["op_id"] = "not-the-current-operation"
        return issue

    monkeypatch.setattr(ownership, "github", read_issue)
    monkeypatch.setattr(ownership, "timeline", lambda number: events)
    with pytest.raises(RuntimeError, match="changed during recovery"):
        asyncio.run(ownership.close_recovered(store, task, 7, True))
    assert store.writes == ["create_item", "take", "release"]


def test_relabelled_manual_incident_cannot_use_a_different_producers_recovery(monkeypatch):
    store = Store()
    original = dict(incident(), labels=[{"name": "incident:trunk-uat-red"}])
    asyncio.run(ownership.ensure_task(store, original, [], "scheduled", True))
    task = store.tasks["github-incident-7"]
    issue, events, run = recovery_evidence()
    monkeypatch.setattr(ownership, "github", lambda path: issue if path.startswith("issues/") else run)
    monkeypatch.setattr(ownership, "timeline", lambda number: events)
    assert ownership.recovery(issue, events) == URL
    asyncio.run(ownership.close_recovered(store, task, 7, True))
    assert store.writes == ["create_item"]
    assert task["status"] == "open"


def test_earlier_objection_keeps_a_reused_task_open_after_verified_recovery(monkeypatch):
    store = Store()
    asyncio.run(ownership.ensure_task(store, incident(), [], "scheduled", True))
    task = store.tasks["github-incident-7"]
    issue, events, run = recovery_evidence()
    events[:0] = [
        {"event": "commented", "user": {"type": "User"}, "created_at": OPENED, "body": "The failure persists"},
        {"event": "closed", "actor": BOT},
        {"event": "reopened", "id": 222, "created_at": "2026-12-23T14:15:00Z"},
    ]
    monkeypatch.setattr(ownership, "github", lambda path: issue if path.startswith("issues/") else run)
    monkeypatch.setattr(ownership, "timeline", lambda number: events)
    assert ownership.recovery(issue, events) == URL
    asyncio.run(ownership.close_recovered(store, task, 7, True))
    assert store.writes == ["create_item"]
    assert task["status"] == "open"


def test_reopen_during_claim_releases_without_finishing(monkeypatch):
    store = Store()
    asyncio.run(ownership.ensure_task(store, incident(), [], "scheduled", True))
    row = store.tasks["github-incident-7"]
    issue, events, run = recovery_evidence()
    replies = iter([issue, run, incident()])
    monkeypatch.setattr(ownership, "github", lambda path: next(replies))
    monkeypatch.setattr(ownership, "timeline", lambda number: events)
    with pytest.raises(RuntimeError, match="changed"):
        asyncio.run(ownership.close_recovered(store, row, 7, True))
    assert store.writes == ["create_item", "take", "release"]
    row.update(status="active", claim={"worker": "operator"})
    monkeypatch.setattr(ownership, "github", lambda path: issue)
    asyncio.run(ownership.close_recovered(store, row, 7, True))
    assert row["status"] == "active"


def test_lost_assignment_and_competing_tasks_cannot_claim_success(monkeypatch):
    issue = dict(incident(), assignees=[])
    store = Store()
    monkeypatch.setattr(ownership, "timeline", lambda number: [])
    monkeypatch.setattr(ownership, "github", lambda path, **kwargs: [issue] if "?" in path else issue)
    with pytest.raises(RuntimeError, match="Could not assign"):
        asyncio.run(ownership.reconcile(store, apply=True))
    assert not store.writes
    asyncio.run(ownership.ensure_task(store, issue, [], "scheduled", True))
    store.tasks["manual"] = dict(store.tasks["github-incident-7"], id="manual", status="active")
    with pytest.raises(RuntimeError, match="Multiple active"):
        asyncio.run(ownership.ensure_task(store, issue, [], "scheduled", True))
    assert store.writes == ["create_item"]


def test_one_disputed_incident_does_not_starve_the_rest(monkeypatch):
    store = Store()
    asyncio.run(ownership.ensure_task(store, incident(), [], "scheduled", True))
    store.tasks["manual"] = dict(store.tasks["github-incident-7"], id="manual", status="active")
    second = dict(incident(), number=8)
    monkeypatch.setattr(ownership, "timeline", lambda number: [])
    monkeypatch.setattr(ownership, "github", lambda *args, **kwargs: [incident(), second])
    with pytest.raises(RuntimeError, match="#7: Multiple active"):
        asyncio.run(ownership.reconcile(store, apply=True))
    assert store.tasks["github-incident-8"]["status"] == "open"
    assert store.tasks["manual"]["status"] == "active"


def test_retry_of_uncertain_write_preserves_operation_id():
    calls = []

    async def call_tool(name, args):
        calls.append(dict(args))
        payload = {"ok": True, "data": {"id": "example"}} if len(calls) > 1 else {"ok": False, "code": "E_UNKNOWN"}
        return SimpleNamespace(isError=False, structuredContent=payload)

    tracker = ownership.Tracker(SimpleNamespace(call_tool=call_tool))
    assert asyncio.run(tracker.call("create_item", id="example")) == {"id": "example"}
    assert calls[0]["operation_id"] == calls[1]["operation_id"]


def test_refuses_wrong_store_and_incomplete_tracker_inventory():
    async def initialize():
        return None

    async def call_tool(name, args):
        return SimpleNamespace(
            content=[SimpleNamespace(text="Remote: wrong\nBranch: todo-state")],
            isError=False,
            structuredContent={"ok": True, "data": {"items": [], "total": 1}},
        )

    tracker = ownership.Tracker(SimpleNamespace(initialize=initialize, call_tool=call_tool))
    with pytest.raises(RuntimeError, match="unexpected"):
        asyncio.run(tracker.connect())
    with pytest.raises(RuntimeError, match="Incomplete"):
        asyncio.run(tracker.rows("incident"))


@pytest.mark.parametrize("affiliation", ["MEMBER", "COLLABORATOR"])
def test_only_assigned_or_designated_responders_count(affiliation):
    comment = {
        "event": "commented",
        "created_at": OPENED,
        "author_association": affiliation,
        "user": {"type": "User", "login": "other"},
    }
    deadline = datetime.fromisoformat(OPENED) + timedelta(days=1)
    assert response.overdue(incident(), [comment], deadline)
    comment["user"]["login"] = "joeharris76"
    assert not response.overdue(incident(), [comment], deadline)


def test_unreadable_gap_does_not_hide_later_gaps(monkeypatch, capsys):
    monkeypatch.setattr(response, "github", lambda *args, **kwargs: [incident(), dict(incident(), number=8)])

    def timeline(number):
        if number == 7:
            raise OSError()
        return []

    monkeypatch.setattr(response, "timeline", timeline)
    response.report_gaps(datetime.fromisoformat(CLOSED))
    output = capsys.readouterr().out
    assert "#7 — first response unknown" in output
    assert "#8 — first response overdue" in output


def test_overdue_gap_warns_without_overriding_release_blocker(monkeypatch, capsys):
    monkeypatch.setattr(
        response, "github", lambda *args, **kwargs: [dict(incident(), created_at="2000-01-01T00:00:00Z")]
    )
    monkeypatch.setattr(response, "timeline", lambda number: [])
    monkeypatch.setattr(release, "fetch_open_labelled_issues", list)
    assert release.main([]) == 0
    assert "#7 — first response overdue" in capsys.readouterr().out
    monkeypatch.setattr(release, "report_gaps", lambda now: (_ for _ in ()).throw(OSError()))
    assert release.main([]) == 0
    assert "Unable to verify" in capsys.readouterr().err
    monkeypatch.setattr(
        release, "fetch_open_labelled_issues", lambda: [dict(incident(), labels=[{"name": "release-blocking"}])]
    )
    with pytest.raises(SystemExit, match="1"):
        release.main([])
    monkeypatch.setattr(release, "fetch_open_labelled_issues", lambda: (_ for _ in ()).throw(OSError()))
    with pytest.raises(SystemExit, match="1"):
        release.main([])
