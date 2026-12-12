from __future__ import annotations

import json
import os
import subprocess
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from scripts import scheduled_incident_report as reporter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "nightly-v2.yml"
RUNBOOK = REPO_ROOT / "docs" / "internal" / "nightly-t3.md"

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
    "tpcds-obt",
    "sql-execution-gate-obt",
    "security",
    "cross-engine",
    "integration-smoke",
    "integration",
    "parity",
    "sqlglot-generator",
    "mirror-questdb",
    "mirror-postgres17",
]
SUPPORT_JOBS = ["mirror-cedardb", "throughput-signal", "drift-gate"]


def _closed_days_ago(number: int, days: float) -> dict[str, Any]:
    closed = datetime.now(timezone.utc) - timedelta(days=days)
    return {"number": number, "closedAt": closed.strftime("%Y-%m-%dT%H:%M:%SZ")}


def _signature_comment(signature: str) -> str:
    return f"Nightly T3 run 1 failed.\n<!-- t3-signature: {signature} -->"


def _run_report(
    results: dict[str, str],
    *,
    label: str,
    open_issue: int | None = None,
    closed: list[dict[str, Any]] | None = None,
    recorded_comment: str = "",
    run_jobs: list[dict[str, Any]] | None = None,
    workflow: str = "nightly-v2",
    event: str = "schedule",
    ref: str = "refs/heads/develop",
    log: str = "",
    api_error: bool = False,
    assignment_error: bool = False,
) -> tuple[str, list[list[str]]]:
    calls: list[list[str]] = []

    def gh(*args: str) -> str:
        calls.append(list(args))
        if args[:2] == ("issue", "list"):
            if args[args.index("--label") + 1] != label:
                return "[]"
            if "closed" in args:
                return json.dumps(closed or [])
            return json.dumps([{"number": open_issue}] if open_issue else [])
        if args[:2] == ("issue", "view"):
            return json.dumps({"body": "", "comments": [{"body": recorded_comment}, {"body": "triaged"}]})
        if args[0] == "api":
            if api_error:
                raise subprocess.CalledProcessError(1, args)
            if args[-1].endswith("/logs"):
                return log
            return json.dumps([{"jobs": []}, {"jobs": run_jobs or []}])
        if assignment_error and ("--assignee" in args or "--add-assignee" in args):
            raise subprocess.CalledProcessError(1, args)
        return ""

    needs = {job: {"result": "skipped"} for job in DOMAIN_JOBS + SUPPORT_JOBS} if workflow == "nightly-v2" else {}
    needs.update({key: {"result": value} for key, value in results.items()})
    env = {
        "NEEDS_JSON": json.dumps(needs),
        "GITHUB_REPOSITORY": "example/repo",
        "GITHUB_RUN_ID": "123",
        "GITHUB_REF": ref,
        "GITHUB_EVENT_NAME": event,
        "GITHUB_SHA": "abc",
        "RUN_URL": "https://example.test/run/123",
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


def test_failure_without_an_issue_creates_one() -> None:
    _, calls = _run_report({"matrix": "failure"}, label="t3:matrix")
    creates = [args for args in calls if args[:2] == ["issue", "create"]]
    assert len(creates) == 1
    assert "t3:matrix" in creates[0]
    assert "<!-- t3-signature: matrix -->" in _body(creates[0])
    assert [args[:2] for args in _mutations(calls)] == [["issue", "create"]]


def test_failure_after_a_recent_close_reopens_and_comments() -> None:
    _, calls = _run_report(
        {"matrix": "failure"},
        label="t3:matrix",
        closed=[_closed_days_ago(11, 30), _closed_days_ago(12, 3)],
    )
    mutations = _mutations(calls)
    assert [args[:3] for args in mutations] == [["issue", "reopen", "12"], ["issue", "comment", "12"]]
    assert "<!-- t3-signature: matrix -->" in _body(mutations[1])
    assert not any(args[:2] == ["issue", "create"] for args in calls)


def test_failure_after_an_old_close_creates_a_new_issue() -> None:
    _, calls = _run_report({"matrix": "failure"}, label="t3:matrix", closed=[_closed_days_ago(12, 20)])
    assert [args[:2] for args in _mutations(calls)] == [["issue", "create"]]


def test_failure_on_open_issue_with_same_signature_adds_no_comment() -> None:
    _, calls = _run_report(
        {"matrix": "failure"},
        label="t3:matrix",
        open_issue=42,
        recorded_comment=_signature_comment("matrix"),
    )
    assert _mutations(calls) == []


def test_failure_on_open_issue_with_new_signature_comments() -> None:
    _, calls = _run_report(
        {"throughput-cedardb": "failure", "mirror-cedardb": "failure"},
        label="t3:throughput-cedardb",
        open_issue=42,
        recorded_comment=_signature_comment("throughput-cedardb"),
    )
    mutations = [args for args in _mutations(calls) if "42" in args]
    assert [args[:3] for args in mutations] == [["issue", "comment", "42"]]
    assert "<!-- t3-signature: mirror-cedardb,throughput-cedardb -->" in _body(mutations[0])


def test_failure_on_open_issue_without_a_recorded_signature_comments() -> None:
    _, calls = _run_report({"matrix": "failure"}, label="t3:matrix", open_issue=42)
    assert [args[:3] for args in _mutations(calls)] == [["issue", "comment", "42"]]


def test_success_on_open_issue_comments_and_closes() -> None:
    _, calls = _run_report({"matrix": "success"}, label="t3:matrix", open_issue=42)
    mutations = _mutations(calls)
    assert [args[:3] for args in mutations] == [["issue", "comment", "42"], ["issue", "close", "42"]]
    assert "passed" in _body(mutations[0])


def test_success_without_an_issue_changes_nothing() -> None:
    _, calls = _run_report({"matrix": "success"}, label="t3:matrix")
    assert _mutations(calls) == []


def test_cancelled_on_open_issue_comments_without_closing() -> None:
    _, calls = _run_report({"windows": "cancelled"}, label="t3:windows", open_issue=42)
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
                "name": "t3:windows | fast unit tests (windows-latest, py3.12)",
                "conclusion": "cancelled",
                "steps": [{"name": "Run fast tests"}],
            }
        ],
    )
    creates = [args for args in calls if args[:2] == ["issue", "create"]]
    assert len(creates) == 1
    assert "t3:windows" in creates[0]
    assert "<!-- t3-signature: timeout:windows -->" in _body(creates[0])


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
        label="t3:throughput-cedardb",
        open_issue=42,
    )
    assert [args[:3] for args in _mutations(calls)] == [["issue", "comment", "42"]]


def test_replay_of_a_close_and_reopen_timeline_reopens_instead_of_creating() -> None:
    label = "t3:windows"
    _, green = _run_report({"windows": "success"}, label=label, open_issue=2827)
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

    assert marker(mirror_calls) == f"<!-- t3-signature: {mirror_job} -->"
    assert marker(database_calls) == f"<!-- t3-signature: {domain_job} -->"
    assert marker(both_calls) == f"<!-- t3-signature: {','.join(sorted([domain_job, mirror_job]))} -->"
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
    assert "<!-- t3-signature: drift-gate -->" in body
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
    assert "<!-- t3-signature: throughput-signal -->" in body


def test_cancelled_helper_leg_never_closes_the_domain_issue() -> None:
    _, calls = _run_report({"drift-gate": "cancelled", "drift": "skipped"}, label="t3:drift", open_issue=42)
    assert [args[:3] for args in _mutations(calls)] == [["issue", "comment", "42"]]


def test_runbook_documents_the_lifecycle() -> None:
    text = RUNBOOK.read_text(encoding="utf-8")
    issues = text.split("## Issues", 1)[1].split("## Owner response policy", 1)[0]
    for needle in ("14 days", "reopen", "signature", "no verdict", "skipped", "mirror"):
        assert needle in issues
    assert "## Owner response policy" in text


CASES = [
    ("nightly-v2", "matrix", "t3:matrix | macos-latest py3.12", "t3:matrix"),
    ("nightly-v2", "mirror-questdb", "mirror-questdb / mirror (questdb)", "t3:mirror-questdb"),
    ("nightly-v2", "mirror-postgres17", "mirror-postgres17 / mirror (postgres17)", "t3:mirror-postgres17"),
    ("nightly-v2", "throughput-signal", "throughput-signal", "t3:throughput"),
    ("docker-integration", "postgres17", "postgres17", "incident:docker-integration-red"),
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
            run_jobs=[{"name": name, "steps": steps, "conclusion": "cancelled"}],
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


@pytest.mark.parametrize("workflow,key,name,label", CASES)
def test_only_develop_schedule_or_nightly_develop_dispatch_can_report(workflow, key, name, label):
    def calls(event, ref):
        return _run_report({key: "failure"}, workflow=workflow, label=label, event=event, ref=ref)[1]

    assert not calls("workflow_dispatch", "refs/heads/feature")
    assert not calls("schedule", "refs/heads/feature")
    assert not calls("pull_request", "refs/heads/develop")
    assert bool(_mutations(calls("workflow_dispatch", "refs/heads/develop"))) == (workflow == "nightly-v2")


def test_jobs_api_failure_warns_and_preserves_open_incident():
    output, calls = _run_report({"windows": "cancelled"}, label="t3:windows", api_error=True, open_issue=42)
    assert "::warning::" in output
    assert [args[:2] for args in _mutations(calls)] == [["issue", "comment"]]


def test_assignment_lookup_failure_does_not_lose_incident():
    output, calls = _run_report({"matrix": "failure"}, label="t3:matrix", assignment_error=True)
    assert "::warning::" in output
    assert calls[-1][:2] == ["issue", "create"] and "--assignee" not in calls[-1]
    output, calls = _run_report(
        {"matrix": "failure"}, label="t3:matrix", assignment_error=True, closed=[_closed_days_ago(3, 1)]
    )
    assert "::warning::" in output
    assert ["issue", "reopen", "3"] in calls
    assert not any(call[:2] == ["issue", "create"] for call in calls)


def test_mirror_failure_is_reported_in_both_cedardb_domains():
    _, calls = _run_report(
        {"mirror-cedardb": "failure", "throughput-cedardb": "success"}, label="t3:throughput-cedardb"
    )
    assert {call[call.index("--label") + 1] for call in _mutations(calls)} == {
        "t3:throughput-cedardb",
        "t3:fullspec-cedardb",
    }
