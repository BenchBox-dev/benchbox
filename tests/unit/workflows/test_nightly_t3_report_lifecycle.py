from __future__ import annotations

import json
import os
import subprocess
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from itertools import product
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from scripts import scheduled_incident_report as reporter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "nightly-v2.yml"

DOMAIN_JOBS = [
    "matrix",
    "extension",
    "throughput",
    "throughput-cedardb",
    "fullspec-chdb",
    "fullspec-cedardb",
    "drift",
    "quarantine",
    "liveness",
    "windows",
    "windows-medium",
    "tpcds-obt",
    "sql-execution-gate-obt",
    "security",
    "cross-engine",
    "integration-smoke",
    "integration",
    "parity",
    "sqlglot-generator",
    "oldest-table-readers",
    "mirror-questdb",
    "mirror-postgres17",
    "mirror-tpcdi",
]
SUPPORT_JOBS = ["mirror-cedardb", "throughput-signal", "drift-gate"]


def _closed_days_ago(number: int, days: float) -> dict[str, Any]:
    closed = datetime.now(timezone.utc) - timedelta(days=days)
    return {"number": number, "closedAt": closed.strftime("%Y-%m-%dT%H:%M:%SZ")}


def _signature_comment(signature: str) -> str:
    return f"- Run: https://example.test/actions/runs/1\n- Commit: {'a' * 40}\n<!-- t3-signature: {signature} -->"


def _green_matrix():
    return [{"name": name, "conclusion": "success"} for name in sorted(reporter.MATRIX_LEGS["matrix"])]


def test_recovery_matrix_inventory_tracks_every_workflow_leg():
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    expected = {}
    for key, job in jobs.items():
        matrix = job.get("strategy", {}).get("matrix")
        if not matrix:
            continue
        rows = matrix.get("include") or [dict(zip(matrix, values, strict=True)) for values in product(*matrix.values())]
        expected[key] = set()
        for row in rows:
            name = job["name"]
            for field, value in row.items():
                name = name.replace("${{ matrix." + field + " }}", str(value))
            expected[key].add(name)
    assert expected == reporter.MATRIX_LEGS


def _attempt_jobs(
    workflow: str,
    path: str,
    newer_jobs: list[dict[str, Any]] | None,
    previous_jobs: list[dict[str, Any]] | None,
    attempts: dict[int, list[dict[str, Any]]] | None,
) -> list[dict[str, Any]]:
    if "/runs/124/" in path:
        return newer_jobs or []
    if "/runs/122/" in path:
        return previous_jobs or []
    n = int(path.split("/attempts/")[1].split("/")[0])
    name = (
        "Report scheduled trunk UAT result | incidents action=run source="
        if workflow == "trunk-uat"
        else "Report T3 results | incidents"
    )
    failed_report = {"name": name, "conclusion": "failure"}
    return (attempts or {}).get(n, [*_green_matrix(), failed_report] if n == 1 else [failed_report])


def _needs(
    workflow: str, results: dict[str, str], source_sha: str, plan_action: str, deselected: str | None = None
) -> dict[str, dict[str, Any]]:
    needs = {job: {"result": "skipped"} for job in DOMAIN_JOBS + SUPPORT_JOBS} if workflow == "nightly-v2" else {}
    needs.update({key: {"result": value} for key, value in results.items()})
    if "drift-gate" in needs:
        needs["drift-gate"]["outputs"] = {"run": "false"}
    if "plan" in needs:
        needs["plan"]["outputs"] = {"action": plan_action}
    if deselected is not None:
        needs["validate-input"]["outputs"] = {"deselected": deselected}
    return needs


def _original_red(
    results: dict[str, str], jobs: list[dict[str, Any]] | None, workflow: str, source: str
) -> dict[int, list[dict[str, Any]]] | None:
    if "failure" not in results.values():
        return None
    name = (
        f"Report scheduled trunk UAT result | incidents action=run source={source}"
        if workflow == "trunk-uat"
        else "Report T3 results | incidents"
    )
    validations = jobs or [
        {"name": key, "conclusion": value, "id": n} for n, (key, value) in enumerate(results.items(), 1)
    ]
    return {1: [*validations, {"name": name, "conclusion": "failure"}]}


def _run_report(
    results: dict[str, str],
    *,
    label: str,
    open_issue: int | None = None,
    closed: list[dict[str, Any]] | None = None,
    recorded_comment: str = "",
    commenter: str = "github-actions",
    run_jobs: list[dict[str, Any]] | None = None,
    workflow: str = "nightly-v2",
    event: str | None = None,
    previous_jobs: list[dict[str, Any]] | None = None,
    attempts: dict[int, list[dict[str, Any]]] | None = None,
    issue_body: str | None = None,
    issue_author: str = "app/github-actions",
    source_sha: str = "",
    plan_action: str = "run",
    ref: str = "refs/heads/develop",
    log: str = "",
    api_error: bool = False,
    assignment_error: bool = False,
    latest_run: str = "123",
    attempt: str = "1",
    newer_jobs: list[dict[str, Any]] | None = None,
    reopened: bool = False,
    deselected: str | None = None,
    rerun_started: str = "2026-12-01T01:00:00Z",
) -> tuple[str, list[list[str]]]:
    calls: list[list[str]] = []
    ids = ([124] if latest_run == "124" else []) + [123] + ([122] if previous_jobs is not None else [])
    history = [
        {
            "id": n,
            "run_attempt": int(attempt) if n == 123 else 1,
            "created_at": f"2026-12-01T0{n - 122}:00:00Z",
            "run_started_at": f"2026-12-01T0{n - 122}:00:00Z",
            "head_sha": "a" * 40,
            "status": "completed",
            "event": "schedule",
        }
        for n in ids
    ]

    attempts = attempts or _original_red(results, run_jobs, workflow, source_sha)
    delivered: list[dict[str, Any]] = []

    def gh(*args: str, timeout: float = 20) -> str:
        calls.append(list(args))
        if args[:2] == ("issue", "list"):
            if args[args.index("--label") + 1] != label:
                return "[]"
            if "closed" in args:
                return json.dumps(closed or [])
            return json.dumps([{"number": open_issue}] if open_issue else [])
        if args[:2] == ("issue", "comment"):
            delivered.append({"body": _body(list(args)), "author": {"login": "github-actions"}})
        if args[:2] == ("issue", "view"):
            return json.dumps(
                {
                    "body": (recorded_comment if issue_body is None else issue_body)
                    if commenter == "github-actions"
                    else "",
                    "author": {"login": issue_author},
                    "comments": [
                        {"body": recorded_comment, "author": {"login": commenter}},
                        {"body": "triaged"},
                        *delivered,
                    ],
                }
            )
        if args[0] == "api":
            if "/actions/workflows/" in args[1]:
                return json.dumps(history)
            if api_error:
                raise subprocess.CalledProcessError(1, args)
            if "/timeline?" in args[-1]:
                return json.dumps([[{"event": "reopened"}]] if reopened else [[]])
            if args[-1] == ".run_started_at":
                return {"1": "2026-12-01T01:00:00Z"}.get(args[1].split("/")[-1], rerun_started)
            if "/attempts/" in args[-1]:
                return json.dumps([{"jobs": _attempt_jobs(workflow, args[-1], newer_jobs, previous_jobs, attempts)}])
            if args[-1] == ".head_sha":
                return "a" * 40
            if args[-1].endswith("/logs"):
                if "\x1b" in log and "--allow-escape-sequences" not in args:
                    raise subprocess.CalledProcessError(1, args)
                return log
            return json.dumps([{"jobs": []}, {"jobs": run_jobs or []}])
        if assignment_error and ("--assignee" in args or "--add-assignee" in args):
            raise subprocess.CalledProcessError(1, args)
        return ""

    needs = _needs(workflow, results, source_sha, plan_action, deselected)
    env = {
        "SOURCE_SHA": source_sha,
        "NEEDS_JSON": json.dumps(needs),
        "GITHUB_REPOSITORY": "example/repo",
        "GITHUB_RUN_ID": "123",
        "GITHUB_RUN_ATTEMPT": attempt,
        "GITHUB_REF": ref,
        "GITHUB_EVENT_NAME": event or ("workflow_dispatch" if workflow == "nightly-v2" else "schedule"),
        "GITHUB_SHA": "a" * 40,
        "RUN_URL": "https://example.test/actions/runs/123",
        "DOC_URL": "https://example.test/docs",
    }
    with patch.dict(os.environ, env, clear=True), patch.object(reporter, "_gh", gh), redirect_stdout(StringIO()) as out:
        reporter.main(workflow)
    return out.getvalue(), calls


MUTATING = {("issue", "create"), ("issue", "comment"), ("issue", "close"), ("issue", "reopen"), ("label", "create")}


def _mutations(calls: list[list[str]]) -> list[list[str]]:
    return [args for args in calls if tuple(args[:2]) in MUTATING and args[:2] != ["label", "create"]]


def _body(args: list[str]) -> str:
    return args[args.index("--body") + 1]


@pytest.mark.parametrize("workflow", ["nightly-v2", "trunk-uat", "docker-integration", "tpcds-official-qualification"])
def test_reporter_checks_out_without_credentials_and_receives_results(workflow):
    report = yaml.safe_load((WORKFLOW.parent / f"{workflow}.yml").read_text(encoding="utf-8"))["jobs"]["report"]
    assert report["steps"][0]["with"]["persist-credentials"] is False
    assert report["steps"][-1]["run"] == f"python3 scripts/scheduled_incident_report.py {workflow}"
    assert report["env"]["NEEDS_JSON"] == "${{ toJSON(needs) }}"
    if workflow in reporter.REQUIRED:
        assert set(report["needs"]) == reporter.REQUIRED[workflow]


def test_failure_without_an_issue_creates_one() -> None:
    _, calls = _run_report({"matrix": "failure"}, label="t3:matrix")
    creates = [args for args in calls if args[:2] == ["issue", "create"]]
    assert len(creates) == 1
    assert "t3:matrix" in creates[0]
    assert "<!-- t3-signature: matrix:" in _body(creates[0])
    assert [args[:2] for args in _mutations(calls)] == [["issue", "create"]]


def test_failure_after_a_recent_close_reopens_and_comments() -> None:
    _, calls = _run_report(
        {"matrix": "failure"},
        label="t3:matrix",
        closed=[_closed_days_ago(11, 30), _closed_days_ago(12, 3)],
    )
    mutations = _mutations(calls)
    assert [args[:3] for args in mutations] == [["issue", "reopen", "12"], ["issue", "comment", "12"]]
    assert "<!-- t3-signature: matrix:" in _body(mutations[1])
    assert not any(args[:2] == ["issue", "create"] for args in calls)


def test_failure_after_an_old_close_creates_a_new_issue() -> None:
    _, calls = _run_report({"matrix": "failure"}, label="t3:matrix", closed=[_closed_days_ago(12, 20)])
    assert [args[:2] for args in _mutations(calls)] == [["issue", "create"]]


def test_failure_on_open_issue_with_same_signature_adds_no_comment() -> None:
    jobs = [{"id": 1, "name": "matrix", "conclusion": "failure"}]
    _, initial = _run_report({"matrix": "failure"}, label="t3:matrix", run_jobs=jobs)
    previous = _body(_mutations(initial)[0]).replace("/runs/123", "/runs/1")
    _, calls = _run_report(
        {"matrix": "failure"},
        label="t3:matrix",
        open_issue=42,
        recorded_comment=previous,
        run_jobs=jobs,
    )
    assert _mutations(calls) == []
    edit = next(call for call in calls if call[:2] == ["issue", "edit"])
    assert "/actions/runs/123" in _body(edit)


def test_retry_delivers_recurrence_after_reopening_without_notification():
    _, initial = _run_report({"matrix": "failure"}, label="t3:matrix")
    previous = _body(_mutations(initial)[0]).replace("/runs/123", "/runs/1")
    _, calls = _run_report(
        {"matrix": "failure"}, label="t3:matrix", open_issue=42, recorded_comment=previous, reopened=True
    )
    assert _mutations(calls)[0][:3] == ["issue", "comment", "42"]


def test_mirror_only_dispatch_does_not_supersede_undelivered_obt_failure():
    _, calls = _run_report(
        {"sql-execution-gate-obt": "failure", "mirror-postgres17": "success"},
        label="t3:sql-execution-gate-obt",
        attempt="2",
        latest_run="124",
        newer_jobs=[
            {"name": "mirror-postgres17", "conclusion": "success"},
            {"name": "sql-execution-gate-obt", "conclusion": "skipped"},
        ],
    )
    assert _mutations(calls)[0][:2] == ["issue", "create"]


def test_newer_helper_failure_blocks_old_pass_and_deferred_trunk_preserves_red():
    _, calls = _run_report(
        {"sql-execution-gate-obt": "success", "mirror-postgres17": "success"},
        label="t3:sql-execution-gate-obt",
        open_issue=42,
        recorded_comment=_signature_comment("sql-execution-gate-obt"),
        attempt="2",
        latest_run="124",
        newer_jobs=[
            {"name": "mirror-postgres17", "conclusion": "failure"},
            {"name": "sql-execution-gate-obt", "conclusion": "skipped"},
        ],
    )
    assert not _mutations(calls)
    _, calls = _run_report(
        {"gate": "failure"},
        workflow="trunk-uat",
        label="incident:trunk-uat-red",
        attempt="2",
        latest_run="124",
        newer_jobs=[
            {"name": "plan", "conclusion": "success"},
            {"name": "admit", "conclusion": "skipped"},
            {"name": "trunk UAT record", "conclusion": "skipped"},
        ],
    )
    assert _mutations(calls)[0][:2] == ["issue", "create"]


@pytest.mark.parametrize(
    ("conclusion", "signature"),
    [("failure", "gate,images,record"), ("cancelled", "gate,record,timeout:images")],
)
def test_stages_skipped_behind_the_image_build_are_not_reported_as_failed(conclusion: str, signature: str) -> None:
    results = dict.fromkeys(reporter.REQUIRED["trunk-uat"], "success")
    results |= dict.fromkeys(("uat-stage1", "uat-stage2", "uat-stage3"), "skipped")
    results |= {"images": conclusion, "gate": "failure", "record": "failure"}
    names = {"bts-cache": "BTS archive cache / prepare", "images": "UAT images / build"}
    names |= {"gate": "trunk UAT gate", "record": "trunk UAT record"}
    names |= {f"uat-stage{n}": f"UAT stage {n} ${{{{ matrix.shard }}}}" for n in (1, 2, 3)}
    jobs = [
        {"id": n, "name": names.get(key, key), "conclusion": value, "steps": [{"name": "build"}]}
        for n, (key, value) in enumerate(sorted(results.items()), 1)
    ]

    _, calls = _run_report(
        results, label="incident:trunk-uat-red", workflow="trunk-uat", run_jobs=jobs, source_sha="a" * 40
    )

    (create,) = _mutations(calls)
    assert create[:2] == ["issue", "create"]
    assert f"- Failed jobs: {signature}\n" in _body(create)


def test_failure_on_open_issue_with_new_signature_comments() -> None:
    _, calls = _run_report(
        {"throughput-cedardb": "failure", "mirror-cedardb": "failure"},
        label="t3:throughput-cedardb",
        open_issue=42,
        recorded_comment=_signature_comment("throughput-cedardb"),
    )
    mutations = [args for args in _mutations(calls) if "42" in args]
    assert [args[:3] for args in mutations] == [["issue", "comment", "42"]]
    assert "<!-- t3-signature: mirror-cedardb,throughput-cedardb:" in _body(mutations[0])


def test_failure_on_open_issue_without_a_recorded_signature_comments() -> None:
    _, calls = _run_report({"matrix": "failure"}, label="t3:matrix", open_issue=42)
    assert [args[:3] for args in _mutations(calls)] == [["issue", "comment", "42"]]


def test_success_on_open_issue_comments_and_closes() -> None:
    _, calls = _run_report(
        {"matrix": "success"}, label="t3:matrix", open_issue=42, recorded_comment=_signature_comment("matrix")
    )
    mutations = _mutations(calls)
    assert [args[:3] for args in mutations] == [["issue", "comment", "42"], ["issue", "close", "42"]]
    assert "passed" in _body(mutations[0])


def test_superseded_success_and_missed_failure_cannot_change_issue_state():
    _, calls = _run_report(
        {"matrix": "success"},
        label="t3:matrix",
        open_issue=42,
        recorded_comment=_signature_comment("matrix"),
        latest_run="124",
    )
    assert not _mutations(calls)
    _, calls = _run_report(
        {"matrix": "failure"},
        label="t3:matrix",
        closed=[_closed_days_ago(42, 1)],
        attempt="2",
        latest_run="124",
        newer_jobs=[
            *_green_matrix(),
            {"name": "Report T3 results | incidents", "conclusion": "success"},
        ],
    )
    (notice,) = _mutations(calls)
    assert notice[:3] == ["issue", "comment", "42"] and "/runs/123/attempts/1" in _body(notice)
    _, calls = _run_report({"matrix": "failure"}, label="t3:matrix", attempt="2")
    assert _mutations(calls)[0][:2] == ["issue", "create"]
    _, calls = _run_report(
        {"validate-input": "success"},
        workflow="docker-integration",
        label="incident:docker-integration-red",
        open_issue=42,
        recorded_comment=_signature_comment("postgres").replace("t3-signature", "docker-integration-signature"),
    )
    assert not _mutations(calls)


def test_report_only_retry_reconciles_delivery_without_a_new_validation():
    _, calls = _run_report(
        {"matrix": "success"},
        label="t3:matrix",
        open_issue=42,
        recorded_comment=_signature_comment("matrix"),
        attempt="2",
    )
    assert ["issue", "close", "42", "--reason", "completed"] in calls
    _, calls = _run_report(
        {"drift": "failure", "drift-gate": "success"},
        label="t3:drift",
        attempt="2",
        latest_run="124",
        newer_jobs=[
            {"name": "t3:drift | gate", "conclusion": "success"},
            {"name": "t3:drift | corpus, pricing, privacy", "conclusion": "skipped"},
        ],
    )
    assert _mutations(calls)[0][:2] == ["issue", "create"]


def test_recovery_requires_notified_recurrence_and_original_validation():
    _, calls = _run_report(
        {"matrix": "success"},
        label="t3:matrix",
        open_issue=42,
        reopened=True,
        recorded_comment=_signature_comment("matrix"),
    )
    assert not _mutations(calls)
    _, calls = _run_report(
        {"matrix": "success"},
        label="t3:matrix",
        open_issue=42,
        recorded_comment=_signature_comment("matrix"),
        attempt="3",
        attempts={2: [{"name": "matrix", "conclusion": "success"}]},
    )
    assert not _mutations(calls)


def test_trunk_plan_failure_does_not_erase_prior_tested_commit():
    previous = f"failed for commit {'b' * 40} on Monday https://example.test/actions/runs/10\n<!-- trunk-uat-signature: gate -->"
    plan = "- Run: https://example.test/actions/runs/11\n- Plan failed before selecting a source commit.\n<!-- trunk-uat-signature: plan -->"
    issue = {
        "body": previous,
        "author": {"login": "app/github-actions"},
        "comments": [{"body": plan, "author": {"login": "github-actions"}}],
    }
    with patch.dict(os.environ, {"GITHUB_REPOSITORY": "example/repo", "GITHUB_RUN_ID": "12"}):
        with patch.object(reporter, "_gh", side_effect=["[[]]", json.dumps(issue), "behind"]):
            assert not reporter._can_recover("42", "trunk-uat", "a" * 40)
        with patch.object(reporter, "_gh", side_effect=["[[]]", json.dumps(issue), "ahead"]):
            assert reporter._can_recover("42", "trunk-uat", "a" * 40)


def test_timeout_log_changes_the_failure_notification():
    def report(query, previous):
        _, calls = _run_report(
            {"matrix": "cancelled"},
            label="t3:matrix",
            open_issue=42,
            recorded_comment=previous,
            run_jobs=[{"name": "t3:matrix | ubuntu", "id": 4, "conclusion": "cancelled", "steps": [{"number": 1}]}],
            log=f"[sweep] FAILED CELL duckdb/tpcds@1 status=timed-out exit=124 log=/tmp/job query_id={query}",
        )
        return _body(_mutations(calls)[0])

    first = report("Q1", "")
    assert "query_id=Q2" in report("Q2", first)


def test_obt_cannot_recover_without_its_service_mirror():
    _, calls = _run_report(
        {"sql-execution-gate-obt": "success", "mirror-postgres17": "failure"},
        label="t3:sql-execution-gate-obt",
        open_issue=42,
        recorded_comment=_signature_comment("sql-execution-gate-obt"),
    )
    assert not any(args[:2] == ["issue", "close"] for args in calls)


def test_success_without_an_issue_changes_nothing() -> None:
    _, calls = _run_report({"matrix": "success"}, label="t3:matrix")
    assert _mutations(calls) == []


def test_cancelled_on_open_issue_comments_without_closing() -> None:
    _, calls = _run_report(
        {"windows": "cancelled"},
        label="t3:windows",
        open_issue=42,
        run_jobs=[{"name": "windows", "conclusion": "cancelled", "steps": []}],
    )
    mutations = _mutations(calls)
    assert [args[:3] for args in mutations] == [["issue", "comment", "42"]]
    assert "no verdict (cancelled or timed out)" in _body(mutations[0])


def test_cancelled_without_an_issue_changes_nothing() -> None:
    _, calls = _run_report(
        {"windows": "cancelled"},
        label="t3:windows",
        closed=[_closed_days_ago(5, 1)],
        run_jobs=[
            {"name": "t3:windows | fast unit tests (windows-latest, py3.12)", "conclusion": "cancelled", "steps": []}
        ],
    )
    assert _mutations(calls) == []


def test_execution_timeout_cancelled_job_opens_an_issue_with_timeout_signature() -> None:
    _, calls = _run_report(
        {"windows": "cancelled"},
        label="t3:windows",
        run_jobs=[
            {
                "id": 42,
                "name": "t3:windows | fast unit tests (windows-latest, py3.12)",
                "conclusion": "cancelled",
                "steps": [{"name": "Run fast tests"}],
            }
        ],
    )
    creates = [args for args in calls if args[:2] == ["issue", "create"]]
    assert len(creates) == 1
    assert "t3:windows" in creates[0]
    assert "timeout:windows" in _body(creates[0])
    assert "t3:windows | fast unit tests" in _body(creates[0])


def test_report_job_is_skipped_when_the_workflow_is_cancelled() -> None:
    report = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["report"]
    assert (
        report["if"]
        == "${{ always() && !cancelled() && (github.event_name == 'schedule' || github.ref == 'refs/heads/develop') }}"
    )
    assert "liveness" in report["needs"]


def test_a_failure_result_names_the_job_result_in_the_issue_body() -> None:
    _, calls = _run_report({"matrix": "failure"}, label="t3:matrix")
    creates = [args for args in calls if args[:2] == ["issue", "create"]]
    assert len(creates) == 1
    assert "Domain job result: failure." in _body(creates[0])


def test_a_failed_domain_is_reported_even_when_the_liveness_domain_is_alive() -> None:
    results = {"liveness": "success", "matrix": "failure"}
    _, matrix_calls = _run_report(results, label="t3:matrix")
    assert [args[:2] for args in _mutations(matrix_calls)] == [["issue", "create"]]
    _, liveness_calls = _run_report(results, label="t3:liveness")
    assert [args for args in _mutations(liveness_calls) if "t3:liveness" in args] == []


def test_a_passing_liveness_domain_never_closes_or_hides_another_domains_failure() -> None:
    results = {"liveness": "success", "matrix": "failure"}
    _, calls = _run_report(results, label="t3:matrix", open_issue=7)
    assert [args[:3] for args in _mutations(calls)] == [["issue", "comment", "7"]]


def test_skipped_changes_nothing_even_with_an_open_issue() -> None:
    _, calls = _run_report({"drift": "skipped"}, label="t3:drift", open_issue=42)
    assert _mutations(calls) == []


def test_cancelled_leg_never_masks_a_failure_or_closes() -> None:
    _, calls = _run_report(
        {"throughput-cedardb": "success", "mirror-cedardb": "cancelled"},
        run_jobs=[{"name": "mirror-cedardb / mirror (cedardb)", "conclusion": "cancelled", "steps": []}],
        label="t3:throughput-cedardb",
        open_issue=42,
    )
    assert [args[:3] for args in _mutations(calls)] == [["issue", "comment", "42"]]


def test_replay_of_a_close_and_reopen_timeline_reopens_instead_of_creating() -> None:
    label = "t3:windows"
    _, green = _run_report(
        {"windows": "success"}, label=label, open_issue=2827, recorded_comment=_signature_comment("windows")
    )
    assert [args[:3] for args in _mutations(green)] == [["issue", "comment", "2827"], ["issue", "close", "2827"]]

    closed_eight_hours_ago = {
        "number": 2827,
        "closedAt": (datetime.now(timezone.utc) - timedelta(hours=8)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    _, red = _run_report({"windows": "failure"}, label=label, closed=[closed_eight_hours_ago])
    mutations = _mutations(red)
    assert [args[:3] for args in mutations] == [["issue", "reopen", "2827"], ["issue", "comment", "2827"]]
    assert not any(args[:2] == ["issue", "create"] for args in red)


@pytest.mark.parametrize(
    "domain_job, mirror_job, domain_label",
    [
        ("throughput-cedardb", "mirror-cedardb", "t3:throughput-cedardb"),
        ("fullspec-cedardb", "mirror-cedardb", "t3:fullspec-cedardb"),
    ],
)
def test_signature_separates_mirror_legs_from_database_legs(
    domain_job: str, mirror_job: str, domain_label: str
) -> None:
    _, mirror_calls = _run_report({mirror_job: "failure", domain_job: "success"}, label=domain_label)
    _, database_calls = _run_report({mirror_job: "success", domain_job: "failure"}, label=domain_label)
    _, both_calls = _run_report({mirror_job: "failure", domain_job: "failure"}, label=domain_label)

    def marker(calls: list[list[str]]) -> str:
        creates = (args for args in calls if args[:2] == ["issue", "create"] and domain_label in args)
        return _body(next(creates)).splitlines()[-1]

    assert marker(mirror_calls).startswith(f"<!-- t3-signature: {mirror_job}:")
    assert marker(database_calls).startswith(f"<!-- t3-signature: {domain_job}:")
    assert marker(both_calls).startswith(f"<!-- t3-signature: {','.join(sorted([domain_job, mirror_job]))}:")
    assert len({marker(mirror_calls), marker(database_calls), marker(both_calls)}) == 3


def test_mirror_leg_failure_after_database_leg_failure_comments_on_open_issue() -> None:
    _, calls = _run_report(
        {"throughput-cedardb": "failure", "mirror-cedardb": "failure"},
        label="t3:throughput-cedardb",
        open_issue=42,
        recorded_comment=_signature_comment("mirror-cedardb"),
    )
    mutations = [args for args in _mutations(calls) if "42" in args]
    assert [args[:3] for args in mutations] == [["issue", "comment", "42"]]


def test_report_needs_every_domain_and_helper_job() -> None:
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    assert set(jobs["report"]["needs"]) == set(jobs) - {"report"}
    assert set(DOMAIN_JOBS + SUPPORT_JOBS) == set(jobs) - {"report"}


@pytest.mark.parametrize("job", DOMAIN_JOBS)
def test_report_domain_loop_covers_every_domain_job(job: str) -> None:
    _, calls = _run_report({job: "failure"}, label=f"t3:{job}")
    creates = [args for args in calls if args[:2] == ["issue", "create"]]
    assert len(creates) == 1, job


def test_obt_execution_gate_failure_opens_its_domain_issue() -> None:
    _, calls = _run_report({"sql-execution-gate-obt": "failure"}, label="t3:sql-execution-gate-obt")
    creates = [args for args in calls if args[:2] == ["issue", "create"]]
    assert len(creates) == 1
    assert "t3:sql-execution-gate-obt" in creates[0]


def test_drift_gate_failure_reports_a_failed_selection_not_a_skip() -> None:
    result, calls = _run_report({"drift-gate": "failure", "drift": "skipped"}, label="t3:drift")
    creates = [args for args in calls if args[:2] == ["issue", "create"]]
    assert len(creates) == 1
    body = _body(creates[0])
    assert "Drift selection (drift-gate) failed" in body
    assert "<!-- t3-signature: drift-gate:" in body
    assert "Drift not selected" not in result


def test_deliberately_skipped_drift_changes_nothing_and_is_logged_as_not_selected() -> None:
    result, calls = _run_report({"drift-gate": "success", "drift": "skipped"}, label="t3:drift", open_issue=42)
    assert _mutations(calls) == []
    assert "t3:drift: skipped" in result
    assert "Drift not selected" in result


def test_throughput_signal_failure_opens_a_throughput_issue_naming_it() -> None:
    _, calls = _run_report({"throughput": "success", "throughput-signal": "failure"}, label="t3:throughput")
    creates = [args for args in calls if args[:2] == ["issue", "create"]]
    assert len(creates) == 1
    body = _body(creates[0])
    assert "nightly/throughput-uat commit status was not published" in body
    assert "<!-- t3-signature: throughput-signal:" in body


def test_cancelled_helper_leg_never_closes_the_domain_issue() -> None:
    _, calls = _run_report(
        {"drift-gate": "cancelled", "drift": "skipped"},
        label="t3:drift",
        open_issue=42,
        run_jobs=[{"name": "t3:drift | gate", "conclusion": "cancelled", "steps": []}],
    )
    assert [args[:3] for args in _mutations(calls)] == [["issue", "comment", "42"]]


CASES = [
    ("nightly-v2", "matrix", "t3:matrix | windows-latest py3.12", "t3:matrix"),
    ("nightly-v2", "mirror-questdb", "mirror-questdb / mirror (questdb)", "t3:mirror-questdb"),
    ("nightly-v2", "mirror-postgres17", "mirror-postgres17 / mirror (postgres17)", "t3:mirror-postgres17"),
    ("nightly-v2", "mirror-tpcdi", "mirror-tpcdi / mirror (starrocks)", "t3:mirror-tpcdi"),
    ("nightly-v2", "throughput-signal", "throughput-signal", "t3:throughput"),
    ("docker-integration", "postgres17", "postgres17", "incident:docker-integration-red"),
    ("trunk-uat", "bts-cache", "BTS archive cache / prepare", "incident:trunk-uat-red"),
    ("trunk-uat", "uat-stage2", "UAT stage 2 clickhouse-server", "incident:trunk-uat-red"),
    (
        "tpcds-official-qualification",
        "qualification-report",
        "qualification-report",
        "incident:tpcds-official-qualification-red",
    ),
]


@pytest.mark.parametrize("workflow,key,name,label", CASES)
def test_timeout_requires_started_steps_and_reopens_only_recent_issues(workflow, key, name, label):
    def run(steps, days):
        return _run_report(
            {key: "cancelled"},
            workflow=workflow,
            label=label,
            closed=[_closed_days_ago(42, days)],
            run_jobs=[{"id": 42, "name": name, "steps": steps, "conclusion": "cancelled"}],
        )[1]

    assert not _mutations(run([], 2))
    reopened = run([{"name": "Build"}], 13)
    assert ["issue", "reopen", "42"] in reopened
    assert ["issue", "edit", "42", "--add-assignee", "joeharris76"] in reopened
    created = _mutations(run([{"name": "Build"}], 15))[0]
    assert created[:2] == ["issue", "create"] and label in created
    assert created[-2:] == ["--assignee", "joeharris76"]
    assert f"timeout:{key}" in _body(created)


@pytest.mark.parametrize("workflow,key,name,label", CASES)
def test_failure_signature_changes_with_cause_not_log_path(workflow, key, name, label):
    def report(cell, path, previous):
        _, calls = _run_report(
            {key: "failure"},
            label=label,
            workflow=workflow,
            open_issue=8,
            run_jobs=[{"name": name, "id": 4, "conclusion": "failure"}],
            recorded_comment=previous,
            log=f"2026-12-09T23:33:18.5824106Z [sweep] FAILED CELL {cell} status=failed exit=1 log={path}",
        )
        return _mutations(calls)

    first = report("cedardb/tpcds@1", "/tmp/day1", "")[0]
    assert first[:3] == ["issue", "comment", "8"]
    assert "FAILED CELL cedardb/tpcds" in _body(first)
    assert report("cedardb/tpcds@1", "/tmp/day2", _body(first)) == []
    changed = report("cedardb/tpch@1", "/tmp/day3", _body(first))[0]
    assert "FAILED CELL cedardb/tpch" in _body(changed)


def test_colorized_failure_log_names_the_failing_test():
    _, calls = _run_report(
        {"integration-smoke": "failure"},
        label="t3:integration-smoke",
        run_jobs=[{"name": "t3:integration-smoke | windows-latest py3.12", "id": 4, "conclusion": "failure"}],
        log=(
            "2026-12-16T09:41:13.0152554Z \x1b[31mFAILED\x1b[0m tests/integration/test_cli_e2e.py::"
            "test_cli_dry_run_generates_expected_artifacts[clickhouse-local] - AssertionError: Tuning disabled\n"
        ),
    )
    body = _body(_mutations(calls)[0])
    assert "FAILED tests/integration/test_cli_e2e.py::test_cli_dry_run_generates_expected_artifacts" in body
    assert "log unavailable" not in body


@pytest.mark.parametrize("workflow,key,name,label", CASES)
def test_only_develop_schedule_or_nightly_develop_dispatch_can_report(workflow, key, name, label):
    def calls(event, ref):
        return _run_report({key: "failure"}, workflow=workflow, label=label, event=event, ref=ref)[1]

    assert not calls("workflow_dispatch", "refs/heads/feature")
    assert not calls("schedule", "refs/heads/feature")
    assert not calls("pull_request", "refs/heads/develop")
    assert bool(_mutations(calls("workflow_dispatch", "refs/heads/develop"))) == (workflow == "nightly-v2")


def test_jobs_api_failure_warns_and_preserves_definite_failures():
    output, calls = _run_report({"windows": "failure"}, label="t3:windows", api_error=True, open_issue=42)
    assert "::warning::" in output
    assert [args[:2] for args in _mutations(calls)] == [["issue", "comment"]]
    with pytest.raises(SystemExit, match="classify cancellations"):
        _run_report({"windows": "cancelled"}, label="t3:windows", api_error=True)


def test_assignment_lookup_failure_does_not_lose_incident():
    output, calls = _run_report({"matrix": "failure"}, label="t3:matrix", assignment_error=True)
    assert "::warning::" in output
    assert any(call[:2] == ["issue", "create"] and "--assignee" not in call for call in calls)
    output, calls = _run_report(
        {"matrix": "failure"}, label="t3:matrix", assignment_error=True, closed=[_closed_days_ago(3, 1)]
    )
    assert "::warning::" in output
    assert ["issue", "reopen", "3"] in calls
    assert not any(call[:2] == ["issue", "create"] for call in calls)


def test_unknown_or_incomplete_recovery_evidence_keeps_incidents_open():
    with pytest.raises(SystemExit, match="classify cancellations"):
        _run_report({"windows": "cancelled"}, label="t3:windows", run_jobs=[])
    _, calls = _run_report({"windows": "success"}, label="t3:windows", open_issue=42)
    assert not _mutations(calls)
    _, calls = _run_report(
        {"throughput": "success", "throughput-signal": "success", "throughput-cedardb": "failure"},
        label="t3:throughput",
        open_issue=42,
        recorded_comment=_signature_comment("throughput-signal"),
    )
    assert not any(call[:2] == ["issue", "close"] for call in calls)


def test_skipped_signal_does_not_clear_a_throughput_incident():
    _, calls = _run_report(
        {"throughput": "success", "throughput-signal": "skipped"},
        label="t3:throughput",
        open_issue=42,
        event="workflow_dispatch",
    )
    assert not _mutations(calls)


def test_untrusted_marker_cannot_suppress_a_failure():
    _, calls = _run_report(
        {"matrix": "failure"},
        label="t3:matrix",
        open_issue=12,
        recorded_comment=_signature_comment("matrix"),
        commenter="other",
    )
    assert "@joeharris76" in _body(_mutations(calls)[0])


def test_signature_covers_all_tests_and_matrix_timeouts_without_volatile_diagnostics():
    def report(second, runner, path, previous):
        _, calls = _run_report(
            {"matrix": "failure"},
            label="t3:matrix",
            open_issue=8,
            recorded_comment=previous,
            run_jobs=[
                {"name": "t3:matrix | ubuntu", "id": 4, "conclusion": "failure"},
                {"name": f"t3:matrix | {runner}", "conclusion": "timed_out"},
            ],
            log=f"FAILED tests/a.py::test_a - {path}\nFAILED tests/b.py::{second} - {path}",
        )
        return _mutations(calls)

    first = _body(report("test_b", "windows", "/tmp/a", "")[0])
    assert "timeout:matrix" in first
    assert not report("test_b", "windows", "/tmp/b", first)
    assert "test_c" in _body(report("test_c", "windows", "/tmp/b", first)[0])
    assert "macos" in _body(report("test_b", "macos", "/tmp/a", first)[0])


@pytest.mark.parametrize(
    "workflow,label",
    [
        ("tpcds-official-qualification", "incident:tpcds-official-qualification-red"),
        ("trunk-uat", "incident:trunk-uat-red"),
    ],
)
def test_passing_jobs_alone_cannot_clear_producer_incidents(workflow, label):
    _, calls = _run_report(
        dict.fromkeys(reporter.REQUIRED[workflow], "success"),
        label=label,
        workflow=workflow,
        open_issue=42,
        recorded_comment=_signature_comment("gate").replace(
            "t3-signature", label.split(":")[1].removesuffix("-red") + "-signature"
        ),
    )
    assert not _mutations(calls)


def test_release_cancellation_does_not_become_a_trunk_timeout():
    pending = []
    run = {"id": 122, "event": "schedule", "head_sha": "a" * 40, "conclusion": "cancelled"}
    with patch.object(
        reporter,
        "_attempt_jobs",
        return_value=[{"name": "UAT stage 2 sqlite", "conclusion": "cancelled", "steps": [{"name": "test"}]}],
    ):
        reporter._unreported_attempts("trunk-uat", run, 1, pending)
    assert not pending


def test_legacy_delivery_does_not_hide_an_older_failed_report():
    jobs = [{"name": "Report T3 results", "conclusion": "success"}]
    with patch.object(reporter, "_attempt_jobs", return_value=jobs):
        assert not reporter._unreported_attempts("nightly-v2", {"id": 122}, 1, [])


def test_qualification_uses_engine_and_statement_gate_summary():
    def report(gate, previous):
        _, calls = _run_report(
            {"qualification-report": "failure"},
            workflow="tpcds-official-qualification",
            label="incident:tpcds-official-qualification-red",
            open_issue=8,
            recorded_comment=previous,
            run_jobs=[{"name": "qualification-report", "id": 4, "conclusion": "failure"}],
            log=f"qualification {gate}\n",
        )
        return _mutations(calls)

    first = _body(report("polars 1 dataframe_to_sql_divergence", "")[0])
    assert "pandas 39b" in _body(report("pandas 39b execution_error", first)[0])
    assert "unclassified_printed_mismatch" in _body(report("polars 1 unclassified_printed_mismatch", first)[0])


def test_stale_or_incomplete_success_does_not_close():
    _, calls = _run_report(
        {"windows": "success"},
        label="t3:windows",
        open_issue=42,
        recorded_comment="https://example.test/actions/runs/456\n" + _signature_comment("windows"),
    )
    assert not _mutations(calls)
    with pytest.raises(SystemExit, match="postgres"):
        _run_report(
            {"validate-input": "success", "postgres": "skipped"},
            workflow="docker-integration",
            label="incident:docker-integration-red",
            open_issue=42,
        )


@pytest.mark.parametrize("action", ["skip", "defer"])
def test_idle_trunk_still_delivers_a_missed_legacy_failure(action):
    _, calls = _run_report(
        {"plan": "success", "record": "skipped", "uat-stage1": "skipped"},
        workflow="trunk-uat",
        label="incident:trunk-uat-red",
        plan_action=action,
        previous_jobs=[
            {"name": "UAT stage 1 alpha", "id": 5, "conclusion": "failure"},
            {"name": "Report scheduled trunk UAT result", "conclusion": "failure"},
        ],
    )
    (created,) = _mutations(calls)
    assert "Unverified tested source" in _body(created) and "/runs/122/attempts/1" in _body(created)


@pytest.mark.parametrize("include_dependent", [False, True])
def test_delivered_cedar_sibling_preserves_mirror_cause_for_other_domain(include_dependent):
    jobs = [{"name": "mirror-cedardb / cache", "id": 55, "conclusion": "failure"}]
    if include_dependent:
        jobs.append({"name": "fullspec-cedardb", "id": 56, "conclusion": "skipped"})
    _, initial = _run_report({"windows": "success"}, label="t3:windows", previous_jobs=jobs)
    label = "t3:throughput-cedardb"
    recorded = next(_body(call) for call in _mutations(initial) if label in call)
    _, calls = _run_report(
        {"windows": "success"}, label=label, open_issue=42, recorded_comment=recorded, previous_jobs=jobs
    )
    (created,) = _mutations(calls)
    assert "t3:fullspec-cedardb" in created
    assert "mirror-cedardb: failure" in _body(created)


def test_older_pending_repeat_after_body_refresh_does_not_ping_owner():
    job = {"name": "windows", "id": 11, "conclusion": "failure"}
    _, initial = _run_report({"windows": "failure"}, label="t3:windows", run_jobs=[job])
    refreshed = _body(_mutations(initial)[0])
    _, calls = _run_report(
        {"windows": "skipped"}, label="t3:windows", open_issue=42, issue_body=refreshed, previous_jobs=[job]
    )
    assert not _mutations(calls)


def test_unreported_mirror_failure_is_replayed_for_missing_dependents():
    _, calls = _run_report(
        {"windows": "success"},
        label="t3:windows",
        previous_jobs=[
            {"name": "mirror-cedardb / cache", "id": 55, "conclusion": "failure"},
            {"name": "Report T3 results", "conclusion": "failure"},
        ],
    )
    assert {call[call.index("--label") + 1] for call in _mutations(calls)} == {
        "t3:throughput-cedardb",
        "t3:fullspec-cedardb",
    }


def test_cancellation_does_not_mask_an_independent_required_skip():
    needs = dict.fromkeys(DOMAIN_JOBS + SUPPORT_JOBS, "success")
    needs.update(matrix="cancelled", windows="skipped")
    with pytest.raises(SystemExit, match="windows"):
        _run_report(
            needs,
            label="t3:windows",
            event="schedule",
            run_jobs=[{"name": "matrix", "conclusion": "cancelled", "steps": []}],
        )


def test_retry_does_not_reopen_or_duplicate_notification_after_intervening_recovery():
    red = {"name": "windows", "id": 11, "conclusion": "failure"}
    _, initial = _run_report({"windows": "failure"}, label="t3:windows", run_jobs=[red])
    options = {
        "label": "t3:windows",
        "attempt": "2",
        "latest_run": "124",
        "rerun_started": "2026-12-01T03:00:00Z",
        "closed": [_closed_days_ago(11, 1)],
        "attempts": {
            1: [red, {"name": "Report T3 results | incidents", "conclusion": "failure"}],
            2: [
                {**red, "started_at": "2026-12-01T01:00:00Z"},
                {"name": "Report T3 results | incidents", "conclusion": None},
            ],
        },
        "newer_jobs": [
            {"name": "windows", "conclusion": "success"},
            {"name": "Report T3 results | incidents", "conclusion": "success"},
        ],
    }
    _, calls = _run_report({"windows": "failure"}, recorded_comment=_body(_mutations(initial)[0]), **options)
    assert not _mutations(calls)
    _, calls = _run_report({"windows": "failure"}, **options)
    (notice,) = _mutations(calls)
    assert notice[:3] == ["issue", "comment", "11"] and "/runs/123/attempts/1" in _body(notice)


def test_green_run_before_a_red_rerun_cannot_suppress_it():
    _, calls = _run_report(
        {"matrix": "failure"},
        label="t3:matrix",
        attempt="2",
        latest_run="124",
        rerun_started="2026-12-01T03:00:00Z",
        attempts={2: [{"name": "matrix", "conclusion": "failure", "id": 5}]},
        newer_jobs=[
            *_green_matrix(),
            {"name": "Report T3 results | incidents", "conclusion": "success"},
        ],
    )
    (created,) = _mutations(calls)
    assert "/runs/123/attempts/2" in _body(created)


@pytest.mark.parametrize(
    "stray",
    [
        "Report timings",
        "Report T3 results (metrics)",
        "Report qualification result | incidents",
        "Report T3 results | incidents drift=false extra",
    ],
)
def test_an_unrelated_success_cannot_certify_incident_delivery(stray):
    _, calls = _run_report(
        {"windows": "skipped"},
        label="t3:windows",
        previous_jobs=[
            {"name": stray, "conclusion": "success"},
            {"name": "windows", "conclusion": "failure", "id": 33},
            {"name": "Report T3 results | incidents drift=false", "conclusion": "failure"},
        ],
    )
    (created,) = _mutations(calls)
    assert created[:2] == ["issue", "create"] and "/runs/122/attempts/1" in _body(created)


@pytest.mark.parametrize("outcome", ["failure", "cancelled", "timed_out", "skipped", None])
def test_report_retry_cannot_close_on_missing_or_unsuccessful_original_jobs(outcome):
    original = [{"name": "Report T3 results | incidents", "conclusion": "failure"}]
    if outcome:
        original.append({"name": "windows", "id": 17, "conclusion": outcome})
    _, calls = _run_report(
        {"windows": "success"},
        label="t3:windows",
        open_issue=42,
        recorded_comment=_signature_comment("windows"),
        attempt="2",
        attempts={1: original},
    )
    assert not any(call[:2] == ["issue", "close"] for call in calls)


def test_legacy_green_rerun_does_not_certify_delivery_of_first_attempt():
    pending = []
    run = {"id": 122, "event": "schedule", "head_sha": "a" * 40}
    red = [
        {"name": "windows", "conclusion": "failure", "id": 8},
        {"name": "Report T3 results", "conclusion": "failure"},
    ]
    green = [{"name": "windows", "conclusion": "success"}, {"name": "Report T3 results", "conclusion": "success"}]
    with patch.object(reporter, "_attempt_jobs", side_effect=[green, red]):
        assert not reporter._unreported_attempts("nightly-v2", run, 2, pending)
    assert [item.jobs for item in pending] == [red]


def test_unrelated_green_matrix_leg_cannot_erase_an_undelivered_failure():
    green = _green_matrix()
    _, calls = _run_report(
        {"matrix": "failure"},
        label="t3:matrix",
        attempt="2",
        latest_run="124",
        run_jobs=[{**green[-1], "id": 7, "conclusion": "failure"}],
        newer_jobs=[green[0], {"name": "Report T3 results | incidents", "conclusion": "success"}],
    )
    (created,) = _mutations(calls)
    assert green[-1]["name"] in _body(created)
    with pytest.raises(SystemExit, match="t3:matrix"):
        _run_report(
            {"matrix": "success"},
            label="t3:matrix",
            open_issue=42,
            recorded_comment=_signature_comment("matrix"),
            attempts={1: green[:-1]},
        )


def test_failed_delivery_on_an_older_run_rerun_survives_a_green_watermark():
    current = reporter.Validation(123, 1, "a" * 40, "schedule")
    history = [
        {"id": 123, "created_at": "2026-12-02T00:00:00Z"},
        {"id": 122, "status": "completed", "created_at": "2026-12-01T01:00:00Z", "run_attempt": 1},
        {
            "id": 121,
            "status": "completed",
            "created_at": "2026-11-30T10:00:00Z",
            "run_started_at": "2026-12-01T02:00:00Z",
            "head_sha": "a" * 40,
            "event": "schedule",
            "run_attempt": 2,
        },
    ]
    green = [{"name": "Report T3 results | incidents", "conclusion": "success"}]
    red = [{"name": "windows", "conclusion": "failure", "id": 11}]
    pending = []
    with (
        patch.object(reporter, "_history", return_value=iter(history)),
        patch.object(reporter, "_attempt_jobs", side_effect=[green, red, green]),
    ):
        assert reporter._failed_attempts(current, "nightly-v2", pending)
    assert [(item.run_id, item.attempt) for item in pending] == [(121, 2)]


def test_repeated_failure_on_human_trunk_issue_records_the_new_source_without_mentioning_owner():
    results = {"gate": "failure", "record": "success"}
    options = {
        "workflow": "trunk-uat",
        "label": "incident:trunk-uat-red",
        "run_jobs": [{"name": "trunk UAT gate", "id": 2, "conclusion": "failure"}],
    }
    _, first = _run_report(results, source_sha="a" * 40, **options)
    previous = _body(_mutations(first)[0]).replace("/runs/123/", "/runs/121/")
    _, calls = _run_report(
        results,
        source_sha="b" * 40,
        open_issue=42,
        issue_author="maintainer",
        issue_body="Human triage notes",
        recorded_comment=previous,
        **options,
    )
    (comment,) = _mutations(calls)
    assert comment[:2] == ["issue", "comment"] and "b" * 40 in _body(comment) and "@" not in _body(comment)
    _, recovery = _run_report(
        dict.fromkeys(reporter.REQUIRED["trunk-uat"], "success"),
        source_sha="a" * 40,
        open_issue=42,
        issue_author="maintainer",
        issue_body="Human triage notes",
        recorded_comment=_body(comment).replace("/runs/123/", "/runs/122/"),
        **options,
    )
    assert not _mutations(recovery)


def test_current_failure_precedes_history_and_delivered_attempt_needs_no_logs():
    _, calls = _run_report(
        {"windows": "failure"},
        label="t3:windows",
        run_jobs=[{"name": "windows", "id": 11, "conclusion": "failure"}],
        previous_jobs=[{"name": "windows", "id": 10, "conclusion": "failure"}],
    )
    created = next(i for i, call in enumerate(calls) if call[:2] == ["issue", "create"])
    history = next(i for i, call in enumerate(calls) if call[0] == "api" and "/actions/workflows/" in call[1])
    assert created < history
    _, replay = _run_report(
        {"windows": "skipped"},
        label="t3:windows",
        open_issue=42,
        recorded_comment=_body(calls[created]).replace("/runs/123/", "/runs/122/"),
        previous_jobs=[{"name": "windows", "id": 10, "conclusion": "failure"}],
    )
    assert not _mutations(replay)
    assert not any(call[-1].endswith("/logs") for call in replay)


def test_unmapped_failure_gets_a_separate_manual_incident():
    _, calls = _run_report(
        {"windows": "success"},
        label="incident:nightly-v2-unmapped",
        previous_jobs=[{"name": "retired job", "conclusion": "failure", "id": 19}],
    )
    (notice,) = _mutations(calls)
    assert notice[:2] == ["issue", "create"] and "/runs/122/attempts/1" in _body(notice)


@pytest.mark.parametrize("conclusion", ["cancelled", "startup_failure"])
def test_jobless_run_does_not_hide_an_earlier_failure_or_scan_expired_history(conclusion):
    current = reporter.Validation(123, 1, "a" * 40, "schedule")
    history = [
        {"id": 123, "created_at": "2026-12-03T00:00:00Z"},
        {
            "id": 122,
            "created_at": "2026-12-02T00:00:00Z",
            "status": "completed",
            "run_attempt": 1,
            "conclusion": conclusion,
        },
        {
            "id": 121,
            "created_at": "2026-12-01T00:00:00Z",
            "status": "completed",
            "head_sha": "a" * 40,
            "event": "schedule",
            "run_attempt": 1,
        },
        {"id": 120, "created_at": "2026-10-01T00:00:00Z", "status": "completed", "run_attempt": 1},
    ]
    jobs = [{"name": "windows", "conclusion": "failure", "id": 11}]
    pending = []
    with (
        patch.object(reporter, "_history", return_value=iter(history)),
        patch.object(reporter, "_attempt_jobs", side_effect=[[], jobs]),
    ):
        assert reporter._failed_attempts(current, "nightly-v2", pending)
    assert [attempt.run_id for attempt in pending] == [121]


def test_green_validation_without_report_delivery_does_not_supersede_red():
    _, calls = _run_report(
        {"matrix": "failure"},
        label="t3:matrix",
        attempt="2",
        latest_run="124",
        newer_jobs=[
            *_green_matrix(),
            {"name": "Report T3 results | incidents", "conclusion": "failure"},
        ],
    )
    assert _mutations(calls)[0][:2] == ["issue", "create"]


def test_replaying_an_older_distinct_cause_records_it_without_replacing_the_latest():
    latest = _signature_comment("Q2").replace("/runs/1", "/runs/124")
    _, calls = _run_report(
        {"matrix": "failure"},
        label="t3:matrix",
        open_issue=42,
        recorded_comment=latest,
        attempt="2",
        run_jobs=[{"name": "matrix", "id": 7, "conclusion": "failure"}],
        log="FAILED tests/a.py::test_q1 - incorrect result",
    )
    (notification,) = _mutations(calls)
    assert notification[:3] == ["issue", "comment", "42"]
    assert "test_q1" in _body(notification) and "Earlier undelivered" in _body(notification)


def test_required_skip_fails_schedule_but_dispatch_selection_is_quiet():
    needs = dict.fromkeys(DOMAIN_JOBS + SUPPORT_JOBS, "success")
    needs["windows"] = "skipped"
    with pytest.raises(SystemExit, match="windows"):
        _run_report(needs, label="t3:windows", event="schedule")
    _, calls = _run_report(needs, label="t3:windows", event="workflow_dispatch")
    assert not _mutations(calls)


def test_failed_first_attempt_is_delivered_even_when_validation_rerun_passes():
    _, calls = _run_report(
        {"matrix": "success"},
        label="t3:matrix",
        attempt="2",
        attempts={
            1: [
                {"name": "matrix", "id": 11, "conclusion": "failure"},
                {"name": "Report T3 results | incidents", "conclusion": "failure"},
            ],
            2: [
                {"name": "matrix", "id": 12, "conclusion": "success"},
                {"name": "Report T3 results | incidents", "conclusion": None},
            ],
        },
    )
    (created,) = _mutations(calls)
    assert created[:2] == ["issue", "create"] and "/runs/123/attempts/1" in _body(created)


def test_old_green_cannot_clear_an_undelivered_newer_trunk_failure():
    original = _signature_comment("gate").replace("t3-signature", "trunk-uat-signature")
    _, calls = _run_report(
        dict.fromkeys(reporter.REQUIRED["trunk-uat"], "success"),
        workflow="trunk-uat",
        source_sha="a" * 40,
        label="incident:trunk-uat-red",
        open_issue=42,
        recorded_comment=original,
        previous_jobs=[
            {"name": "trunk UAT gate", "id": 19, "conclusion": "failure"},
            {"name": "Report scheduled trunk UAT result | incidents source=" + "b" * 40, "conclusion": "failure"},
        ],
    )
    assert any("b" * 40 in _body(call) for call in _mutations(calls) if call[1] == "comment")
    assert not any(call[1] == "close" for call in _mutations(calls))


def test_retry_reuses_green_with_carried_over_jobs_but_not_after_unexpected_skip():
    options = {
        "label": "t3:windows",
        "open_issue": 42,
        "recorded_comment": _signature_comment("windows"),
        "attempt": "2",
        "attempts": {
            1: [
                {"name": "windows", "conclusion": "success"},
                {"name": "Report T3 results | incidents", "conclusion": "failure"},
            ],
            2: [
                {"name": "windows", "started_at": "2026-11-30T11:00:00Z", "conclusion": "success"},
                {"name": "Report T3 results | incidents", "conclusion": None},
            ],
        },
    }
    _, calls = _run_report({"windows": "success"}, **options)
    assert ["issue", "close", "42", "--reason", "completed"] in calls
    _, calls = _run_report(
        {"windows": "success"}, latest_run="124", newer_jobs=[{"name": "windows", "conclusion": "skipped"}], **options
    )
    assert not _mutations(calls)


def test_repeated_comment_signature_does_not_notify_again():
    jobs = [{"name": "matrix", "id": 11, "conclusion": "failure"}]
    _, initial = _run_report({"matrix": "failure"}, label="t3:matrix", run_jobs=jobs)
    previous = _body(_mutations(initial)[0]).replace("/runs/123/", "/runs/121/")
    _, calls = _run_report(
        {"matrix": "failure"},
        label="t3:matrix",
        open_issue=42,
        recorded_comment=previous,
        issue_body=_signature_comment("different"),
        run_jobs=jobs,
    )
    assert not _mutations(calls)


def test_incomplete_replayed_evidence_names_the_producing_run(monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/project")
    validation = reporter.Validation(
        122,
        1,
        "a" * 40,
        "schedule",
        jobs=[
            {"name": "windows", "id": 1, "conclusion": "failure"},
            {"name": "windows", "id": 2, "conclusion": "failure"},
        ],
    )
    log = (
        "[sweep] FAILED CELL duckdb/tpcds@1 status=failed exit=1 log=/private/path\n"
        + "[sweep]   query Q1 ERROR: private diagnostic\n" * 50
        + "[gate-check] HOLD: missing (+3 more)\n"
    )
    with patch.object(reporter, "_gh", side_effect=[log, subprocess.TimeoutExpired("gh", 8)]):
        causes, *_ = reporter._classify({"windows": "failure"}, validation)
    evidence = "\n".join(causes["windows"])
    assert "possibly truncated in run 122" in evidence
    assert "truncated gate evidence in run 122" in evidence
    assert "log unavailable in run 122" in evidence
    assert "run 123" not in evidence


def test_query_and_gate_reasons_change_without_publishing_private_diagnostics():
    def report(query, gate, case, steps, previous):
        _, calls = _run_report(
            {"gate": "failure"},
            workflow="trunk-uat",
            label="incident:trunk-uat-red",
            open_issue=42,
            recorded_comment=previous,
            run_jobs=[
                {
                    "id": 7,
                    "name": "trunk UAT gate",
                    "conclusion": "failure",
                    "steps": [{"number": n, "conclusion": "failure"} for n in steps],
                }
            ],
            log=f"[sweep] FAILED CELL duckdb/tpcds@1 status=failed exit=1 log=/private/path\n"
            f"[sweep]   query {query} ERROR: private diagnostic\n[gate-check] HOLD: {gate}\n"
            f"FAILED tests/a.py::test_case[a - {case}] - private error\n##[error]private endpoint",
        )
        return _body(_mutations(calls)[0])

    reason = "one or more stages captured a dirty source tree (source_dirty=true)"
    first = report("Q1", reason, "b", [1], "")
    assert "private" not in first and "query Q1 ERROR" in first
    assert "query Q2" in report("Q2", reason, "b", [1], first)
    assert report("Q1", "distribution digest differs across stages and shards: []", "b", [1], first) != first
    assert report("Q1", reason, "c", [1], first) != first
    assert "failed step 2" in report("Q1", reason, "b", [1, 2], first)


def test_mirror_failure_is_reported_in_both_cedardb_domains():
    _, calls = _run_report(
        {"mirror-cedardb": "failure", "throughput-cedardb": "success"}, label="t3:throughput-cedardb"
    )
    for call in _mutations(calls):
        primary = "success" if "t3:throughput-cedardb" in call else "skipped"
        assert f"Domain job result: {primary}" in _body(call)
        assert "mirror-cedardb: failure" in _body(call)
    assert {call[call.index("--label") + 1] for call in _mutations(calls)} == {
        "t3:throughput-cedardb",
        "t3:fullspec-cedardb",
    }


DOCKER_SERVICES = ["postgres", "postgres17", "clickhouse", "trino", "presto", "singlestore", "firebolt", "cedardb"]


def _docker_needs(deselected: list[str], skipped_instead: list[str] | None = None) -> dict[str, dict[str, Any]]:
    needs = {key: {"result": "success"} for key in reporter.REQUIRED["docker-integration"]}
    for key in deselected:
        needs[key] = {"result": "skipped"}
        if f"mirror-{key}" in needs:
            needs[f"mirror-{key}"] = {"result": "skipped"}
    for key in skipped_instead or []:
        needs[key] = {"result": "skipped"}
    needs["validate-input"] = {"result": "success", "outputs": {"deselected": ",".join(deselected)}}
    return needs


def test_docker_integration_deselected_jobs_are_not_unexpected_skips_but_selected_skips_are():
    validation = reporter.Validation(123, 1, "a" * 40, "schedule")
    needs = _docker_needs(["gizmosql", "hardcharger"])
    results = {key: value["result"] for key, value in needs.items()}
    assert reporter._unexpected_skips("docker-integration", validation, results, needs) == set()
    needs = _docker_needs(["gizmosql"], skipped_instead=["postgres"])
    results = {key: value["result"] for key, value in needs.items()}
    assert reporter._unexpected_skips("docker-integration", validation, results, needs) == {"postgres"}


def _domain_label(deselected):
    needs = _docker_needs(deselected)
    results = {key: value["result"] for key, value in needs.items()}
    ((label, _, _, result, failed, outcomes),) = reporter._domains("docker-integration", needs, results, set(), set())
    return label, result, failed, outcomes


def test_docker_integration_cadences_report_under_separate_incident_labels():
    label, result, failed, outcomes = _domain_label(["gizmosql", "hardcharger"])
    assert (label, result, failed) == ("incident:docker-integration-red", "success", [])
    assert not {"gizmosql", "hardcharger"} & set(outcomes)
    label, result, failed, outcomes = _domain_label(DOCKER_SERVICES)
    assert (label, result, failed) == ("incident:docker-integration-live-red", "success", [])
    assert not set(DOCKER_SERVICES) & set(outcomes)


@pytest.mark.parametrize("state", ["failure", "cancelled"])
def test_weekly_selector_failure_without_outputs_stays_in_live_incident(state):
    jobs = [
        {"name": key, "conclusion": state if key == "validate-input" else "skipped"}
        for key in reporter.REQUIRED["docker-integration"]
    ]
    jobs.append(
        {
            "name": "Report scheduled Docker integration result | incidents live=true deselected=",
            "conclusion": "failure",
        }
    )
    validation = reporter.Validation(122, 1, "a" * 40, "schedule", "", jobs)
    prior = reporter._prior_results("docker-integration", _docker_needs([]), validation)
    results = {key: job["result"] for key, job in prior.items()}
    ((label, _, _, _, _, outcomes),) = reporter._domains(
        "docker-integration", prior, results, {"validate-input"}, set()
    )
    assert label == "incident:docker-integration-live-red"
    assert set(outcomes) == {"validate-input", "gizmosql", "hardcharger"}


def test_green_weekly_live_run_leaves_a_daily_service_incident_open():
    _, calls = _run_report(
        _weekly_results(),
        workflow="docker-integration",
        label="incident:docker-integration-red",
        open_issue=42,
        recorded_comment=_signature_comment("postgres").replace("t3-signature", "docker-integration-signature"),
        deselected=",".join(DOCKER_SERVICES),
        attempt="2",
    )
    assert not any(args[:2] == ["issue", "close"] for args in calls)


def _weekly_results() -> dict[str, str]:
    live = {"validate-input", "gizmosql", "hardcharger"}
    return {key: "success" if key in live else "skipped" for key in reporter.REQUIRED["docker-integration"]}


def test_live_platform_incident_closes_once_its_jobs_pass():
    report = "Report scheduled Docker integration result | incidents deselected=" + ",".join(DOCKER_SERVICES)
    jobs = [
        {"name": "validate-input", "conclusion": "success"},
        {"name": "gizmosql", "conclusion": "success"},
        {"name": "hardcharger", "conclusion": "success"},
    ]
    _, calls = _run_report(
        _weekly_results(),
        workflow="docker-integration",
        label="incident:docker-integration-live-red",
        open_issue=42,
        recorded_comment=_signature_comment("hardcharger").replace("t3-signature", "docker-integration-live-signature"),
        deselected=",".join(DOCKER_SERVICES),
        attempt="2",
        attempts={
            1: [*jobs, {"name": report, "conclusion": "failure"}],
            2: [*({**job, "started_at": "2026-11-30T11:00:00Z"} for job in jobs), {"name": report, "conclusion": None}],
        },
    )
    assert ["issue", "close", "42", "--reason", "completed"] in calls


def test_docker_integration_deselection_is_recovered_from_the_report_job_name_of_earlier_attempts():
    jobs = [
        {"name": "validate-input", "conclusion": "success"},
        {"name": "gizmosql", "conclusion": "skipped"},
        {"name": "hardcharger", "conclusion": "skipped"},
        {"name": "postgres", "conclusion": "success"},
        {
            "name": "Report scheduled Docker integration result | incidents deselected=gizmosql,hardcharger",
            "conclusion": "failure",
        },
    ]
    validation = reporter.Validation(122, 1, "a" * 40, "schedule", "", jobs)
    keys = {key: {} for key in ("validate-input", "gizmosql", "hardcharger", "postgres")}
    prior = reporter._prior_results("docker-integration", keys, validation)
    results = {key: job["result"] for key, job in prior.items()}
    assert reporter._unexpected_skips("docker-integration", validation, results, prior) == set()
