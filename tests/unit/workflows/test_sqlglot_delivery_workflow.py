from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from functools import cache
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.fast]

WORKFLOWS = Path(__file__).resolve().parents[3] / ".github" / "workflows"
WORKFLOW = WORKFLOWS / "sqlglot-delivery.yml"
MINT_SECRETS = {"SQLGLOT_DELIVERY_CLIENT_ID", "SQLGLOT_DELIVERY_APP_PRIVATE_KEY"}
APP_SECRETS = MINT_SECRETS | {"SQLGLOT_DELIVERY_APP_ID"}
NODE_PROBE_TIMEOUT_SECONDS = 60


@cache
def load() -> dict[str, Any]:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def job(name: str) -> dict[str, Any]:
    return load()["jobs"][name]


def used(target: dict[str, Any]) -> list[str]:
    return [step["uses"] for step in target["steps"] if "uses" in step]


def job_text(name: str) -> str:
    return yaml.safe_dump(job(name))


def test_the_workflow_runs_on_a_schedule_on_demand_and_after_ci_and_review_with_dry_run_on_by_default() -> None:
    triggers = load()[True]
    assert set(triggers) == {"schedule", "workflow_dispatch", "workflow_run"}
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert inputs["dry_run"]["default"] is True
    assert inputs["retry"]["default"] is False
    assert triggers["workflow_run"]["types"] == ["completed"]
    assert set(triggers["workflow_run"]["workflows"]) == {"Trunk", "CI", "review-verdict", "review-gate"}


def cron_field(field: str, low: int, high: int) -> set[int]:
    values: set[int] = set()
    for part in field.split(","):
        base, _, step = part.partition("/")
        if base == "*":
            start, end = low, high
        elif "-" in base:
            start, end = (int(x) for x in base.split("-"))
        else:
            start = end = int(base)
            if step:
                end = high
        values.update(range(start, end + 1, int(step) if step else 1))
    return values


def test_the_schedule_runs_at_least_every_six_hours() -> None:
    minutes_of_day: set[int] = set()
    for entry in load()[True]["schedule"]:
        minute, hour, day, month, weekday = entry["cron"].split()
        assert (day, month, weekday) == ("*", "*", "*")
        for h in cron_field(hour, 0, 23):
            for m in cron_field(minute, 0, 59):
                minutes_of_day.add(h * 60 + m)
    ordered = sorted(minutes_of_day)
    gaps = [b - a for a, b in zip(ordered, ordered[1:] + [ordered[0] + 24 * 60])]
    assert ordered
    assert max(gaps) <= 6 * 60


def test_every_workflow_that_triggers_arming_exists_by_that_name() -> None:
    names = {yaml.safe_load(path.read_text(encoding="utf-8")).get("name") for path in WORKFLOWS.glob("*.yml")}
    assert set(load()[True]["workflow_run"]["workflows"]) <= names


@pytest.mark.parametrize("name", ["readiness", "prepare", "verify", "reconcile", "publish", "arm"])
def test_every_job_runs_only_in_the_main_repository_on_develop(name: str) -> None:
    condition = job(name)["if"]
    assert "github.repository == 'BenchBox-dev/BenchBox'" in condition
    assert "github.ref == 'refs/heads/develop'" in condition


TRUNK_PUSH = {
    "name": "Trunk",
    "event": "push",
    "head_branch": "develop",
    "head_repository": {"full_name": "BenchBox-dev/BenchBox"},
}


@pytest.mark.parametrize("name", ["readiness", "prepare"])
@pytest.mark.parametrize(
    ("event", "workflow_run", "expected"),
    [
        ("schedule", {}, True),
        ("workflow_dispatch", {}, True),
        ("workflow_run", TRUNK_PUSH, True),
        (
            "workflow_run",
            {**TRUNK_PUSH, "name": "CI", "event": "pull_request", "head_branch": "chore/sqlglot-1"},
            False,
        ),
        ("workflow_run", {**TRUNK_PUSH, "name": "review-gate", "head_branch": "chore/sqlglot-1"}, False),
        ("workflow_run", {**TRUNK_PUSH, "event": "workflow_dispatch"}, False),
        ("workflow_run", {**TRUNK_PUSH, "head_branch": "chore/sqlglot-1"}, False),
        ("workflow_run", {**TRUNK_PUSH, "head_repository": {"full_name": "someone/BenchBox"}}, False),
    ],
)
def test_delivery_checks_run_on_the_schedule_dispatch_and_develop_trunk_pushes_never_on_arming_completions(
    name: str, event: str, workflow_run: dict[str, Any], expected: bool
) -> None:
    from tests.unit.workflows.workflow_expressions import evaluate

    context = {
        "github": {
            "repository": "BenchBox-dev/BenchBox",
            "ref": "refs/heads/develop",
            "event_name": event,
            "event": {"workflow_run": workflow_run},
        }
    }
    assert bool(evaluate(job(name)["if"], context)) is expected


def test_runs_are_queued_rather_than_cancelled() -> None:
    concurrency = load()["concurrency"]
    assert concurrency["cancel-in-progress"] is False
    assert concurrency["queue"] == "max"


def completed(name: str, event: str, branch: str, conclusion: str = "success", owner: str = "BenchBox-dev") -> dict:
    return {
        "name": name,
        "event": event,
        "head_branch": branch,
        "conclusion": conclusion,
        "head_repository": {"full_name": f"{owner}/BenchBox"},
    }


@pytest.mark.parametrize(
    ("event", "workflow_run"),
    [
        ("schedule", {}),
        ("workflow_dispatch", {}),
        ("workflow_run", completed("Trunk", "push", "develop")),
        ("workflow_run", completed("Trunk", "push", "develop", "failure")),
        ("workflow_run", completed("Trunk", "push", "develop", owner="someone")),
        ("workflow_run", completed("Trunk", "schedule", "develop")),
        ("workflow_run", completed("Trunk", "push", "chore/sqlglot-30.1")),
        ("workflow_run", completed("Trunk", "push", "chore/sqlglot-30.1", "failure")),
        ("workflow_run", completed("review-gate", "push", "develop")),
        ("workflow_run", completed("review-verdict", "push", "develop")),
        ("workflow_run", completed("CI", "pull_request", "develop")),
        ("workflow_run", completed("CI", "pull_request", "chore/sqlglot-30.1")),
        ("workflow_run", completed("CI", "pull_request", "chore/sqlglot-30.1", "failure")),
        ("workflow_run", completed("CI", "pull_request", "chore/sqlglot-30.1", owner="someone")),
        ("workflow_run", completed("review-gate", "pull_request_target", "chore/sqlglot-30.1")),
        ("workflow_run", completed("review-gate", "pull_request_target", "develop")),
        ("workflow_run", completed("review-verdict", "workflow_run", "chore/sqlglot-30.1")),
        ("workflow_run", completed("review-verdict", "workflow_run", "chore/sqlglot-30.1", "skipped")),
    ],
)
def test_a_run_shares_the_serialized_group_exactly_when_some_job_can_run(
    event: str, workflow_run: dict[str, Any]
) -> None:
    from tests.unit.workflows.workflow_expressions import evaluate, render

    context = {
        "github": {
            "repository": "BenchBox-dev/BenchBox",
            "ref": "refs/heads/develop",
            "event_name": event,
            "event": {"workflow_run": workflow_run},
            "run_id": "123",
        },
        "vars": {"SQLGLOT_DELIVERY_ENABLED": "true"},
        "inputs": {"dry_run": False},
        "needs": {"prepare": {"outputs": {"state": "adopt"}}},
    }
    runs: dict[str, bool] = {}
    for name, definition in load()["jobs"].items():
        needs = definition.get("needs", [])
        needs = [needs] if isinstance(needs, str) else needs
        assert not re.search(r"\b(always|failure|cancelled)\(\)", definition["if"])
        runs[name] = all(runs[need] for need in needs) and bool(evaluate(definition["if"], context))

    group = render(load()["concurrency"]["group"], context)
    assert group == ("sqlglot-delivery" if any(runs.values()) else "sqlglot-delivery-idle-123")


def test_the_prepare_job_holds_no_secret_and_no_write_permission() -> None:
    assert load()["permissions"] == {"contents": "read"}
    assert job("prepare")["permissions"] == {"contents": "read", "packages": "read"}
    assert "secrets." not in job_text("prepare")
    assert "app-token" not in job_text("prepare")


@pytest.mark.parametrize("name", ["publish", "arm"])
def test_only_trusted_mutation_jobs_hold_the_scoped_app_token(name: str) -> None:
    assert set(re.findall(r"secrets\.(\w+)", WORKFLOW.read_text(encoding="utf-8"))) == APP_SECRETS
    assert set(re.findall(r"secrets\.(\w+)", job_text(name))) == {"publish": MINT_SECRETS, "arm": APP_SECRETS}[name]
    minters = [step for step in job(name)["steps"] if "create-github-app-token" in step.get("uses", "")]
    assert len(minters) == 1
    assert minters[0]["with"]["permission-contents"] == "write"
    assert minters[0]["with"]["permission-pull-requests"] == "write"
    assert {key for key in minters[0]["with"] if key.startswith("permission-")} == {
        "permission-contents",
        "permission-pull-requests",
    }
    assert job(name)["permissions"] == {"contents": "read"}


def test_a_missing_app_credential_fails_the_job_before_a_token_is_minted() -> None:
    assert set(re.findall(r"secrets\.(\w+)", job_text("readiness"))) == APP_SECRETS
    assert job("reconcile")["needs"] == "readiness"
    assert "reconcile" in job("publish")["needs"]
    for name in ("reconcile", "publish"):
        assert not re.search(r"\b(always|failure|cancelled)\(\)", job(name)["if"])


def test_arming_runs_the_readiness_probe_before_any_other_step() -> None:
    probe, *others = job("arm")["steps"]
    assert probe == job("readiness")["steps"][0]
    assert not {"if", "continue-on-error"} & probe.keys()
    assert all("if" not in step for step in others)


@pytest.mark.parametrize("name", ["reconcile", "publish", "arm"])
def test_every_token_step_identifies_the_app_by_client_id(name: str) -> None:
    minter = next(step for step in job(name)["steps"] if "create-github-app-token" in step.get("uses", ""))
    assert minter["with"]["client-id"] == "${{ secrets.SQLGLOT_DELIVERY_CLIENT_ID }}"
    assert "app-id" not in minter["with"]


def test_publication_needs_the_kill_switch_a_real_run_and_an_adoption() -> None:
    condition = job("publish")["if"]
    assert "vars.SQLGLOT_DELIVERY_ENABLED == 'true'" in condition
    assert "needs.prepare.outputs.state == 'adopt'" in condition
    assert "inputs.dry_run == false" in condition
    assert job("publish")["needs"] == ["prepare", "reconcile", "verify"]


def test_reconciliation_is_independent_of_plan_failure_and_read_only_on_dry_runs() -> None:
    from tests.unit.workflows.workflow_expressions import evaluate

    cleanup = job("reconcile")
    assert cleanup["needs"] == "readiness"
    assert "vars.SQLGLOT_DELIVERY_ENABLED == 'true'" in cleanup["if"]
    token = next(step for step in cleanup["steps"] if step.get("id") == "app-token")
    assert token["with"]["permission-contents"] == "read"
    permission = token["with"]["permission-pull-requests"]
    for dry_run, expected in ((True, "read"), (False, "write")):
        assert evaluate(permission[3:-2], {"inputs": {"dry_run": dry_run}}) == expected


def test_recomputation_has_no_app_credentials_and_binds_the_publication() -> None:
    assert job("verify")["permissions"] == {"contents": "read"}
    assert "secrets." not in job_text("verify")
    verify = next(step for step in job("verify")["steps"] if step.get("id") == "verify")
    assert "sqlglot_delivery verify" in verify["run"]
    assert "GH_TOKEN" not in verify["env"]
    writer = next(step for step in job("publish")["steps"] if "sqlglot_delivery publish" in step.get("run", ""))
    assert writer["env"]["BINDING"] == "${{ needs.verify.outputs.binding }}"
    assert writer["env"]["PLAN_DIGEST"] == verify["env"]["PLAN_DIGEST"] == "${{ needs.prepare.outputs.plan_digest }}"


def test_every_action_is_pinned_to_a_commit_already_used_elsewhere_in_the_repository() -> None:
    others = "\n".join(path.read_text(encoding="utf-8") for path in WORKFLOWS.glob("*.yml") if path != WORKFLOW)
    for name in ("prepare", "verify", "reconcile", "publish", "arm"):
        for reference in used(job(name)):
            action, _, sha = reference.partition("@")
            assert re.fullmatch(r"[0-9a-f]{40}", sha), reference
            assert f"{action}@{sha}" in others, reference


def test_checkouts_are_of_develop_without_persisted_credentials() -> None:
    for name in ("prepare", "verify", "reconcile", "publish", "arm"):
        checkouts = [step for step in job(name)["steps"] if step.get("uses", "").startswith("actions/checkout@")]
        assert checkouts
        for step in checkouts:
            assert step["with"]["ref"] == "develop"
            assert step["with"]["persist-credentials"] is False


def test_the_publish_job_never_executes_the_prepared_artifact() -> None:
    steps = job("publish")["steps"]
    names = [step.get("name") for step in steps]
    assert names.index("Checkout develop") < names.index("Fetch the prepared adoption")
    for step in steps:
        command = re.sub(r'--prepared "\$PREPARED"', "", str(step.get("run", "")))
        assert "prepared" not in command.lower()
        assert "sqlglot-delivery" not in command
        if "run" in step and "scripts.sqlglot_delivery" in step["run"]:
            assert "uv run -- python -m scripts.sqlglot_delivery" in step["run"]


def test_arming_goes_through_the_delivery_script_with_the_app_token() -> None:
    arm = next(step for step in job("publish")["steps"] if "sqlglot_delivery arm" in step.get("run", ""))
    assert arm["env"]["GH_TOKEN"] == "${{ steps.app-token.outputs.token }}"
    assert "pr_arm" not in arm["run"] and "gh pr merge" not in arm["run"]


def github_response(case: str, method: str, path: str, body: bytes) -> tuple[int, dict[str, Any] | None]:
    if path.endswith("/installation"):
        permissions = {"contents": "write", "pull_requests": "write", "metadata": "read"}
        if case == "extra-permission":
            permissions["actions"] = "write"
        if case == "missing-permission":
            del permissions["contents"]
        return 404 if case == "uninstalled" else 200, {
            "id": 7,
            "app_id": 99 if case == "wrong-app" else 42,
            "account": {"login": "BenchBox-dev"},
            "repository_selection": "all" if case == "all-repositories" else "selected",
            "permissions": permissions,
            "suspended_at": "2026-01-01" if case == "suspended" else None,
        }
    if path.endswith("/access_tokens"):
        read_only = json.loads(body)["permissions"] == {"contents": "read", "pull_requests": "read"}
        return (201, {"token": "temporary-read-token"}) if read_only else (422, {})
    if method == "DELETE":
        return 204, None
    name = "benchbox-sqlglot" if case == "wrong-repository" else "BenchBox"
    return 403 if case == "unreadable-repositories" else 200, {
        "total_count": 2 if case == "extra-repository" else 1,
        "repositories": [{"full_name": f"BenchBox-dev/{name}"}],
    }


@contextmanager
def github_api(case: str) -> Iterator[tuple[str, list[tuple[str, str]]]]:
    calls: list[tuple[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def respond(self) -> None:
            path = urlsplit(self.path).path
            calls.append((self.command, path))
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            status, value = github_response(case, self.command, path, body)
            self.send_response(status)
            self.end_headers()
            if value is not None:
                self.wfile.write(json.dumps(value).encode())

        def do_GET(self) -> None:
            self.respond()

        def do_POST(self) -> None:
            self.respond()

        def do_DELETE(self) -> None:
            self.respond()

        def log_message(self, *_args: object) -> None:
            return None

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}", calls
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("ready", "Verified configured App authentication"),
        ("missing", "Configure SQLGLOT_DELIVERY_APP_ID"),
        ("missing-client-id", "SQLGLOT_DELIVERY_CLIENT_ID"),
        ("bad-key", "private key is invalid"),
        ("uninstalled", "HTTP 404"),
        ("wrong-app", "missing or suspended"),
        ("suspended", "missing or suspended"),
        ("all-repositories", "selected BenchBox-dev repositories"),
        ("extra-permission", "only contents/PR write"),
        ("missing-permission", "only contents/PR write"),
        ("wrong-repository", "installed on BenchBox only"),
        ("extra-repository", "installed on BenchBox only"),
        ("unreadable-repositories", "HTTP 403"),
    ],
)
def test_readiness_authenticates_without_repository_mutations(tmp_path: Path, case: str, message: str) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is unavailable")
    script = job("readiness")["steps"][0]["run"]
    probe = "\n".join(script.splitlines()[1:-1])
    prefix = """
const scenario = process.env.PROBE_SCENARIO;
const fixtureCrypto = require('node:crypto');
process.env.APP_ID = scenario === 'missing' ? '' : '42';
process.env.APP_CLIENT_ID = scenario === 'missing-client-id' ? '' : 'fixture-client-id';
process.env.APP_KEY = scenario === 'bad-key' ? 'invalid' : fixtureCrypto.generateKeyPairSync('rsa', {
  modulusLength: 2048, privateKeyEncoding: { type: 'pkcs8', format: 'pem' },
  publicKeyEncoding: { type: 'spki', format: 'pem' },
}).privateKey;
"""
    summary = tmp_path / "summary.md"
    with github_api(case) as (url, calls):
        result = subprocess.run(
            [node, "-"],
            input=prefix + probe,
            text=True,
            encoding="utf-8",
            capture_output=True,
            env={**os.environ, "PROBE_SCENARIO": case, "GITHUB_API_URL": url, "GITHUB_STEP_SUMMARY": str(summary)},
            timeout=NODE_PROBE_TIMEOUT_SECONDS,
        )
    assert (result.returncode == 0) is (case == "ready"), result.stderr
    assert message in summary.read_text(encoding="utf-8")
    assert all(
        method == "GET" or path in {"/app/installations/7/access_tokens", "/installation/token"}
        for method, path in calls
    )
    if case in {"ready", "wrong-repository", "extra-repository", "unreadable-repositories"}:
        assert calls[-1] == ("DELETE", "/installation/token")


ADOPTION = "chore/sqlglot-30.30.0.1"


@pytest.mark.parametrize(
    ("event", "conclusion", "source_repo", "enabled", "ref", "branch", "expected"),
    [
        ("workflow_run", "success", "BenchBox-dev/BenchBox", "true", "refs/heads/develop", ADOPTION, True),
        ("workflow_run", "failure", "BenchBox-dev/BenchBox", "true", "refs/heads/develop", ADOPTION, False),
        ("workflow_run", "success", "outsider/BenchBox", "true", "refs/heads/develop", ADOPTION, False),
        ("workflow_run", "success", "BenchBox-dev/BenchBox", "false", "refs/heads/develop", ADOPTION, False),
        ("workflow_run", "success", "BenchBox-dev/BenchBox", "", "refs/heads/develop", ADOPTION, False),
        ("workflow_dispatch", "success", "BenchBox-dev/BenchBox", "true", "refs/heads/develop", ADOPTION, False),
        ("workflow_run", "success", "BenchBox-dev/BenchBox", "true", "refs/heads/untrusted", ADOPTION, False),
        ("workflow_run", "success", "BenchBox-dev/BenchBox", "true", "refs/heads/develop", "feat/unrelated", False),
        ("workflow_run", "success", "BenchBox-dev/BenchBox", "true", "refs/heads/develop", "develop", False),
    ],
)
def test_completion_arming_refuses_untrusted_events_and_disabled_runs(
    event: str, conclusion: str, source_repo: str, enabled: str, ref: str, branch: str, expected: bool
) -> None:
    from tests.unit.workflows.workflow_expressions import evaluate

    workflow_run = {"conclusion": conclusion, "head_repository": {"full_name": source_repo}, "head_branch": branch}
    context = {
        "github": {
            "repository": "BenchBox-dev/BenchBox",
            "ref": ref,
            "event_name": event,
            "event": {"workflow_run": workflow_run},
        },
        "vars": {"SQLGLOT_DELIVERY_ENABLED": enabled},
    }
    assert bool(evaluate(job("arm")["if"], context)) is expected


def test_the_arm_branch_filter_matches_the_trust_root_branch_prefix() -> None:
    trust_root = json.loads((WORKFLOWS.parent / "sqlglot-delivery.json").read_text(encoding="utf-8"))
    prefix = trust_root["consumer"]["branchPrefix"]
    assert f"startsWith(github.event.workflow_run.head_branch, '{prefix}')" in job("arm")["if"]


def _branch_filter_matches(patterns: list[str], branch: str) -> bool:
    for pattern in patterns:
        regex = "".join(
            ".*" if part == "**" else "[^/]*" if part == "*" else re.escape(part)
            for part in re.split(r"(\*\*|\*)", pattern)
        )
        if re.fullmatch(regex, branch):
            return True
    return False


def test_the_workflow_run_trigger_fires_only_for_develop_and_the_trust_root_branch_prefix() -> None:
    trust_root = json.loads((WORKFLOWS.parent / "sqlglot-delivery.json").read_text(encoding="utf-8"))
    prefix = trust_root["consumer"]["branchPrefix"]
    patterns = load()[True]["workflow_run"]["branches"]
    assert _branch_filter_matches(patterns, f"{prefix}1.2.3")
    assert _branch_filter_matches(patterns, f"{prefix}nested/branch")
    assert _branch_filter_matches(patterns, "develop")
    assert not _branch_filter_matches(patterns, prefix.rstrip("-"))
    assert not _branch_filter_matches(patterns, "develop-next")
    assert not _branch_filter_matches(patterns, f"feature/{prefix}1.2.3")


def test_the_readiness_job_is_isolated_from_the_repository_and_prepared_artifacts() -> None:
    readiness = job("readiness")
    assert readiness["permissions"] == {}
    assert "needs" not in readiness
    assert not used(readiness)
    assert "app-token" not in job_text("readiness")
