from __future__ import annotations

import base64
import copy
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from benchbox.core.benchmark_registry import list_benchmark_ids
from scripts import sqlglot_delivery as delivery
from scripts.sqlglot_delivery import DeliveryError
from scripts.sync_sqlglot_runtime import adopt_wheel
from tests.unit.scripts.test_adopt_sqlglot_wheel import build_wheel

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO = Path(__file__).resolve().parents[3]
REAL_CONFIG = REPO / ".github" / "sqlglot-delivery.json"
CONSUMER = "BenchBox-dev/BenchBox"
PRODUCER = "BenchBox-dev/benchbox-sqlglot"
WORKFLOW = ".github/workflows/benchbox-delivery.yml"
APP = "benchbox-sqlglot-delivery[bot]"
ENABLED = {"SQLGLOT_DELIVERY_ENABLED": "true"}
FORK_SHA = "a" * 40
UPSTREAM_SHA = "b" * 40
OLD, NEW, NEWER = "30.23.0.2", "30.23.0.3", "30.23.0.4"
BASE_SHA = "e" * 40
FORGED_SHA = "f" * 40


def sha256_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def receipt_name(version: str, digest: str) -> str:
    return f"delivered benchbox-sqlglot {version} sha256:{digest}"


class FakeGitHub:
    def __init__(self, bare: Path) -> None:
        self.bare = bare
        self.runs: list[dict[str, Any]] = []
        self.jobs: dict[tuple[int, int], list[dict[str, Any]]] = {}
        self.artifacts: dict[int, list[dict[str, Any]]] = {}
        self.blobs: dict[int, bytes] = {}
        self.runs_total: int | None = None
        self.unreadable_suites: set[int] = set()
        self.pulls: list[dict[str, Any]] = []
        self.commits: dict[int, list[dict[str, Any]]] = {}
        self.checks: dict[str, list[dict[str, Any]]] = {}
        self.timeline: dict[int, list[dict[str, Any]]] = {}
        self.edits: dict[int, list[str | None]] = {}
        self.edits_unreadable = False
        self.on_read: dict[int, list[Callable[[dict[str, Any]], None] | None]] = {}
        self.calls: list[tuple[str, str]] = []
        self.mutations: list[tuple[str, str, Any]] = []
        self.fail_once: set[tuple[str, str]] = set()
        self.pin_changes: dict[str, dict[str, Any]] = {}
        self.next_artifact = 1000
        self.next_pull = 100

    def page(self, items: Sequence[Any], params: Mapping[str, Any]) -> list[Any]:
        size, number = int(params.get("per_page", 100)), int(params.get("page", 1))
        return list(items[(number - 1) * size : number * size])

    def request(
        self, method: str, path: str, params: Mapping[str, Any] | None = None, body: Mapping[str, Any] | None = None
    ) -> Any:
        params = params or {}
        self.calls.append((method, path))
        if method != "GET" and path != "graphql":
            self.mutations.append((method, path, body))
            if (method, path) in self.fail_once:
                self.fail_once.discard((method, path))
                raise DeliveryError(f"{method} {path} failed: injected")
        if path == f"repos/{PRODUCER}/actions/workflows/benchbox-delivery.yml/runs":
            total = self.runs_total if self.runs_total is not None else len(self.runs)
            return {"total_count": total, "workflow_runs": self.page(self.runs, params)}
        if match := re.fullmatch(rf"repos/{PRODUCER}/actions/runs/(\d+)/attempts/(\d+)/jobs", path):
            jobs = self.jobs.get((int(match[1]), int(match[2])), [])
            return {"total_count": len(jobs), "jobs": self.page(jobs, params)}
        if match := re.fullmatch(rf"repos/{PRODUCER}/actions/runs/(\d+)/artifacts", path):
            artifacts = self.artifacts.get(int(match[1]), [])
            return {"total_count": len(artifacts), "artifacts": self.page(artifacts, params)}
        if path == f"repos/{CONSUMER}/pulls" and method == "GET":
            return self.page(self.filtered(params), params)
        if match := re.fullmatch(rf"repos/{CONSUMER}/pulls/(\d+)/files", path):
            head = self.pull(int(match[1]))["head"]["sha"]
            if head not in self.pin_changes:
                return []
            status = "removed" if self.pin_changes[head] is None else "modified"
            return [{"filename": delivery.PIN, "status": status}]
        if re.fullmatch(rf"repos/[^/]+/[^/]+/contents/{delivery.PIN}", path):
            pin = self.pin_changes[params["ref"]]
            if pin is None:
                raise DeliveryError(f"GET {path} failed: HTTP 404")
            data = pin if isinstance(pin, bytes) else json.dumps(pin).encode()
            return {"content": base64.b64encode(data).decode()}
        if path == f"repos/{CONSUMER}/pulls" and method == "POST":
            return self.create(body or {})
        if path == "graphql":
            return self.graphql(body or {})
        if match := re.fullmatch(rf"repos/{CONSUMER}/pulls/(\d+)", path):
            return self.pull_request(int(match[1]), method, body or {})
        if match := re.fullmatch(rf"repos/{CONSUMER}/pulls/(\d+)/commits", path):
            return self.page(self.commits.get(int(match[1])) or self.recorded_commits(int(match[1])), params)
        if match := re.fullmatch(rf"repos/{CONSUMER}/commits/([0-9a-f]+)/check-runs", path):
            runs = self.checks.get(match[1], [])
            return {"total_count": len(runs), "check_runs": self.page(runs, params)}
        if match := re.fullmatch(rf"repos/{CONSUMER}/issues/(\d+)/timeline", path):
            return self.page(self.timeline.get(int(match[1]), []), params)
        if match := re.fullmatch(rf"repos/{CONSUMER}/issues/(\d+)/(?:comments|labels)", path):
            return self.annotate(int(match[1]), (body or {}).get("labels", []))
        raise AssertionError(f"unexpected request {method} {path}")

    def check_suites(self, ids: Sequence[str]) -> dict[str, Any]:
        nodes = []
        for suite in ids:
            run_id = int(suite.removeprefix("CS_"))
            names = [{"name": job["name"]} for key, jobs in self.jobs.items() if key[0] == run_id for job in jobs]
            nodes.append(
                None
                if run_id in self.unreadable_suites
                else {"checkRuns": {"pageInfo": {"hasNextPage": False}, "nodes": names}}
            )
        return {"data": {"nodes": nodes}}

    def annotate(self, number: int, labels: Sequence[str]) -> dict[str, Any]:
        for name in labels:
            self.pull(number)["labels"].append({"name": name})
            event = {"event": "labeled", "label": {"name": name}, "actor": {"login": APP}}
            self.timeline.setdefault(number, []).append(event)
        return {}

    def pull_request(self, number: int, method: str, body: Mapping[str, Any]) -> dict[str, Any]:
        pull = self.pull(number)
        if method == "PATCH":
            pull["state"] = body["state"]
        if method == "GET" and self.on_read.get(number):
            hook = self.on_read[number].pop(0)
            if hook is not None:
                hook(pull)
        return copy.deepcopy(pull)

    def download(self, path: str) -> bytes:
        self.calls.append(("DOWNLOAD", path))
        match = re.fullmatch(rf"repos/{PRODUCER}/actions/artifacts/(\d+)/zip", path)
        assert match
        return self.blobs[int(match[1])]

    def recorded_commits(self, number: int) -> list[dict[str, Any]]:
        marker = delivery.parse_marker(self.pull(number)["body"])
        return [commit_of(marker["headSha"], marker["baseSha"])] if marker else []

    def forge_push(self, number: int, *, replace: bool = False, email: str = delivery.BOT_EMAIL) -> None:
        pull = self.pull(number)
        recorded = self.recorded_commits(number)
        pull["head"]["sha"] = FORGED_SHA
        forged = commit_of(FORGED_SHA, recorded[-1]["parents"][0]["sha"] if replace else recorded[-1]["sha"], email)
        self.commits[number] = [forged] if replace else [*recorded, forged]

    def graphql(self, body: Mapping[str, Any]) -> dict[str, Any]:
        if body["query"] == delivery.RUN_CHECKS_QUERY:
            return self.check_suites(body["variables"]["ids"])
        if self.edits_unreadable:
            return {"data": None, "errors": [{"message": "forbidden"}]}
        wanted = self.edits.get(body["variables"]["number"], [])
        nodes = [{"editor": {"login": login} if login else None} for login in wanted]
        edits = {"nodes": nodes, "pageInfo": {"hasNextPage": False}}
        return {"data": {"repository": {"pullRequest": {"userContentEdits": edits}}}}

    def filtered(self, params: Mapping[str, Any]) -> list[dict[str, Any]]:
        selected = []
        for pull in self.pulls:
            if params.get("state", "open") != "all" and pull["state"] != params.get("state", "open"):
                continue
            if "base" in params and pull["base"]["ref"] != params["base"]:
                continue
            if "head" in params and f"{CONSUMER.split('/')[0]}:{pull['head']['ref']}" != params["head"]:
                continue
            selected.append(copy.deepcopy(pull))
        return selected

    def pull(self, number: int) -> dict[str, Any]:
        return next(pull for pull in self.pulls if pull["number"] == number)

    def branch_sha(self, branch: str) -> str:
        return subprocess.check_output(
            ["git", "rev-parse", f"refs/heads/{branch}"], cwd=self.bare, encoding="utf-8", errors="strict"
        ).strip()

    def create(self, body: Mapping[str, Any]) -> dict[str, Any]:
        self.next_pull += 1
        sha = self.branch_sha(body["head"])
        self.pin_changes[sha] = json.loads(
            subprocess.check_output(["git", "show", f"{sha}:{delivery.PIN}"], cwd=self.bare, encoding="utf-8")
        )
        return self.add_pull(
            self.next_pull,
            body["head"],
            sha,
            title=body["title"],
            body=body["body"],
        )

    def add_pull(
        self,
        number: int,
        branch: str,
        sha: str,
        *,
        title: str | None = None,
        body: str | None = None,
        author: str = APP,
        association: str = "MEMBER",
        labels: Sequence[str] = (),
        auto_merge: bool = False,
        state: str = "open",
        merged: bool = False,
        version: str | None = None,
        digest: str | None = None,
        draft: bool = False,
    ) -> dict[str, Any]:
        version = version or branch.removeprefix("chore/sqlglot-").split("-retry")[0]
        if body is None:
            body = delivery.render_marker(
                {
                    "version": version,
                    "forkSha": FORK_SHA,
                    "upstreamSha": UPSTREAM_SHA,
                    "sha256": digest or sha256_of(version.encode()),
                    "runId": 7,
                    "runAttempt": 1,
                    "headSha": sha,
                    "baseSha": BASE_SHA,
                }
            )
        pull = {
            "number": number,
            "state": state,
            "merged_at": "2026-11-01T00:00:00Z" if merged else None,
            "draft": draft,
            "title": title or delivery.title_for(version),
            "body": body,
            "user": {"login": author},
            "author_association": association,
            "labels": [{"name": name} for name in labels],
            "auto_merge": {"merge_method": "squash"} if auto_merge else None,
            "base": {"ref": "develop"},
            "head": {"ref": branch, "sha": sha, "repo": {"full_name": CONSUMER}},
        }
        self.pulls.append(pull)
        return copy.deepcopy(pull)

    def mutated(self, method: str | None = None) -> list[tuple[str, str, Any]]:
        return [item for item in self.mutations if method is None or item[0] == method]


def commit_of(sha: str, parent: str, email: str = delivery.BOT_EMAIL) -> dict[str, Any]:
    return {
        "sha": sha,
        "parents": [{"sha": parent}],
        "commit": {"author": {"email": email}, "committer": {"email": email}},
    }


def sh(cwd: Path, *args: str) -> str:
    return subprocess.check_output(args, cwd=cwd, text=True, stderr=subprocess.STDOUT).strip()


class World:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.files = tmp_path / "wheels"
        self.files.mkdir()
        self.counter = 0
        self.recorder: Callable[[Path, str], None] | None = None
        self.reporter: delivery.TranslationReporter = lambda root, base, head: []
        self.config = delivery.load_config(REAL_CONFIG)
        self.bare = tmp_path / "origin.git"
        sh(tmp_path, "git", "init", "--bare", "-b", "develop", str(self.bare))
        self.clone = tmp_path / "clone"
        runtime = self.clone / "benchbox" / "_vendor"
        (self.clone / "scripts").mkdir(parents=True)
        self.pin_wheel = self.build(OLD)
        manifest = adopt_wheel(self.pin_wheel, runtime)
        baseline = {"schema": 2, "identity": manifest, "cases": []}
        (self.clone / "scripts" / "sqlglot_runtime_baseline.json").write_text(json.dumps(baseline, indent=2) + "\n")
        sh(self.clone, "git", "init", "-b", "develop")
        sh(self.clone, "git", "config", "user.name", "Test")
        sh(self.clone, "git", "config", "user.email", "test@example.com")
        sh(self.clone, "git", "add", ".")
        sh(self.clone, "git", "commit", "-m", "base")
        sh(self.clone, "git", "remote", "add", "origin", str(self.bare))
        sh(self.clone, "git", "push", "-u", "origin", "develop")
        self.api = FakeGitHub(self.bare)
        self.pin = json.loads((runtime / "sqlglot.json").read_text(encoding="utf-8"))
        self.deliver(OLD, 1, wheel=self.pin_wheel)

    def build(self, version: str, dirty: bool = False) -> Path:
        self.counter += 1
        directory = self.files / str(self.counter)
        directory.mkdir()
        return build_wheel(directory, version, dirty=dirty)

    def use_config(self, **changes: Any) -> None:
        raw = json.loads(REAL_CONFIG.read_text(encoding="utf-8"))
        for key, value in changes.items():
            raw[key] = value
        path = self.tmp / "config.json"
        path.write_text(json.dumps(raw))
        self.config = delivery.load_config(path)

    def deliver(
        self,
        version: str,
        run_id: int,
        *,
        wheel: Path | None = None,
        attempts: int = 1,
        receipts: Sequence[int] | None = None,
        expired: Sequence[int] = (),
        event: str = "workflow_dispatch",
        head_branch: str = "main",
        path: str = WORKFLOW,
        repository: str = PRODUCER,
        head_repository: str = PRODUCER,
        tamper: Callable[[dict[str, Any], dict[str, bytes], dict[str, Any]], None] | None = None,
        wheel_for_record: Path | None = None,
        digest_override: str | None = None,
    ) -> dict[str, Any]:
        wheel = wheel or self.build(version)
        wheel_bytes = wheel.read_bytes()
        digest = digest_override or sha256_of(wheel_bytes)
        head_sha = f"{run_id:040x}"
        self.api.runs.append(
            {
                "id": run_id,
                "path": path,
                "head_branch": head_branch,
                "event": event,
                "run_attempt": attempts,
                "check_suite_node_id": f"CS_{run_id}",
                "head_sha": head_sha,
                "repository": {"full_name": repository},
                "head_repository": {"full_name": head_repository},
            }
        )
        for attempt in range(1, attempts + 1):
            name = receipt_name(version, digest)
            jobs = [{"name": "verify", "status": "completed", "conclusion": "success"}]
            if receipts is None or attempt in receipts:
                jobs.append({"name": name, "status": "completed", "conclusion": "success"})
            self.api.jobs[(run_id, attempt)] = jobs
            artifact_name = f"{self.config.artifact_prefix}{attempt}"
            record: dict[str, Any] = {
                "schema": 1,
                "kind": "benchbox-sqlglot-verified-delivery",
                "version": version,
                "forkSha": FORK_SHA,
                "upstreamSha": UPSTREAM_SHA,
                "wheel": {"filename": wheel.name, "sha256": digest, "size": len(wheel_bytes)},
                "sdist": {"filename": f"benchbox_sqlglot-{version}.tar.gz", "sha256": sha256_of(b"sdist")},
                "source": {"repository": PRODUCER, "event": "push", "ref": "refs/heads/main", "runId": 5},
                "delivery": {
                    "repository": PRODUCER,
                    "workflowPath": WORKFLOW,
                    "ref": "refs/heads/main",
                    "event": event,
                    "commit": head_sha,
                    "runId": run_id,
                    "runAttempt": attempt,
                    "jobName": name,
                    "artifactName": artifact_name,
                },
            }
            files = {wheel.name: wheel_bytes, f"benchbox_sqlglot-{version}.tar.gz": b"sdist"}
            artifact: dict[str, Any] = {"expired": attempt in expired, "workflow_run": {"id": run_id}}
            if tamper is not None:
                tamper(record, files, artifact)
            self.add_artifact(run_id, artifact_name, record, files, artifact)
        return {"wheel": wheel, "sha256": digest, "version": version, "run_id": run_id}

    def add_artifact(
        self, run_id: int, name: str, record: dict[str, Any], files: dict[str, bytes], artifact: dict[str, Any]
    ) -> None:
        sums = artifact.get("sums", "".join(f"{sha256_of(files[member])}  {member}\n" for member in sorted(files)))
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("delivery.json", json.dumps(record))
            archive.writestr("SHA256SUMS", sums)
            for member, data in files.items():
                archive.writestr(member, data)
        blob = buffer.getvalue()
        self.api.next_artifact += 1
        self.api.blobs[self.api.next_artifact] = blob
        self.api.artifacts.setdefault(run_id, []).append(
            {
                "id": self.api.next_artifact,
                "name": name,
                "expired": artifact["expired"],
                "workflow_run": artifact["workflow_run"],
                "digest": artifact.get("digest", f"sha256:{sha256_of(blob)}"),
            }
        )

    def plan(self) -> dict[str, Any]:
        (self.tmp / "plan").mkdir(exist_ok=True)
        return delivery.build_plan(self.api, self.config, self.pin, self.tmp / "plan")

    def reset(self) -> None:
        shutil.rmtree(self.tmp / "plan", ignore_errors=True)
        shutil.rmtree(self.tmp / "prepared", ignore_errors=True)
        sh(self.clone, "git", "checkout", "develop")
        for branch in sh(self.clone, "git", "branch", "--list", "chore/*", "--format=%(refname:short)").split():
            sh(self.clone, "git", "branch", "-D", branch)

    def run_plan(self) -> tuple[int, dict[str, Any]]:
        code = delivery.run_plan(self.api, self.config, self.clone, self.tmp / "plan")
        return code, json.loads((self.tmp / "plan" / delivery.PLAN_FILE).read_text(encoding="utf-8"))

    def prepare(self) -> dict[str, Any]:
        code, plan = self.run_plan()
        assert code == 0 and plan["state"] == "adopt"
        self.expected_plan = delivery.plan_digest(self.tmp / "plan", sh(self.clone, "git", "rev-parse", "HEAD"))
        return delivery.prepare(
            self.clone,
            self.tmp / "plan",
            self.tmp / "prepared",
            self.config,
            checks=None,
            recorder=self.recorder,
            reporter=self.reporter,
        )

    def publish(self, **options: Any) -> dict[str, Any]:
        options.setdefault("environ", ENABLED)
        if "binding" not in options:
            options["binding"] = delivery.verify_prepared(
                self.config, self.tmp / "prepared", self.clone, self.expected_plan, self.reporter
            )
        options.setdefault("expected_plan", self.expected_plan)
        return delivery.publish(
            self.api,
            self.config,
            self.tmp / "prepared",
            delivery.PublicationTarget(self.clone, CONSUMER, APP),
            **options,
        )

    def remote_branches(self) -> list[str]:
        out = sh(self.bare, "git", "for-each-ref", "--format=%(refname:short)", "refs/heads")
        return sorted(out.split())


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def test_pinned_delivery_with_nothing_newer_is_current(world: World) -> None:
    plan = world.plan()
    assert plan["state"] == "current"
    assert not [call for call in world.api.calls if call[0] == "DOWNLOAD"]


def test_a_newer_verified_delivery_is_planned_with_its_full_identity(world: World) -> None:
    delivered = world.deliver(NEW, 2)
    code, plan = world.run_plan()
    assert code == 0
    assert plan["state"] == "adopt"
    assert plan["expected"] == {
        "version": NEW,
        "forkSha": FORK_SHA,
        "upstreamSha": UPSTREAM_SHA,
        "sha256": delivered["sha256"],
        "wheel": delivered["wheel"].name,
    }
    assert plan["producer"]["runId"] == 2 and plan["producer"]["artifactName"] == "benchbox-sqlglot-delivery-a1"
    assert (world.tmp / "plan" / delivered["wheel"].name).read_bytes() == delivered["wheel"].read_bytes()


def test_the_newest_of_several_newer_deliveries_wins(world: World) -> None:
    world.deliver(NEW, 2)
    world.deliver(NEWER, 3)
    assert world.plan()["expected"]["version"] == NEWER


def test_tooling_only_producer_movement_is_not_a_new_adoption(world: World) -> None:
    world.deliver(OLD, 9, wheel=world.pin_wheel)
    plan = world.plan()
    assert plan["state"] == "current"


@pytest.mark.parametrize(
    "mutation",
    [
        {"path": ".github/workflows/other.yml"},
        {"head_branch": "feature"},
        {"repository": "attacker/benchbox-sqlglot"},
        {"head_repository": "attacker/benchbox-sqlglot"},
        {"event": "push"},
        {"event": "pull_request"},
    ],
)
def test_runs_that_are_not_trusted_producer_runs_are_never_adopted(world: World, mutation: dict[str, str]) -> None:
    world.deliver(NEW, 2, **mutation)
    plan = world.plan()
    assert plan["state"] == "current"
    assert plan["untrustedRuns"] == 1
    assert not [call for call in world.api.calls if call[0] == "DOWNLOAD"]


def test_a_run_path_qualified_with_the_trusted_ref_is_trusted(world: World) -> None:
    world.deliver(NEW, 2, path=f"{WORKFLOW}@refs/heads/main")
    assert world.plan()["state"] == "adopt"


def mutate(path: Sequence[str], value: Any) -> Callable[[dict[str, Any], dict[str, bytes], dict[str, Any]], None]:
    def apply(record: dict[str, Any], files: dict[str, bytes], artifact: dict[str, Any]) -> None:
        target = record
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value

    return apply


def tamper_wheel(record: dict[str, Any], files: dict[str, bytes], artifact: dict[str, Any]) -> None:
    name = record["wheel"]["filename"]
    files[name] = files[name] + b"x"
    artifact["sums"] = f"{record['wheel']['sha256']}  {name}\n{sha256_of(b'sdist')}  {record['sdist']['filename']}\n"


def tamper_sums(record: dict[str, Any], files: dict[str, bytes], artifact: dict[str, Any]) -> None:
    artifact["sums"] = (
        f"{'0' * 64}  {record['wheel']['filename']}\n{sha256_of(b'sdist')}  {record['sdist']['filename']}\n"
    )


def tamper_digest(record: dict[str, Any], files: dict[str, bytes], artifact: dict[str, Any]) -> None:
    artifact["digest"] = f"sha256:{'0' * 64}"


def tamper_member(record: dict[str, Any], files: dict[str, bytes], artifact: dict[str, Any]) -> None:
    files["extra.sh"] = b"echo"


def tamper_other_run(record: dict[str, Any], files: dict[str, bytes], artifact: dict[str, Any]) -> None:
    artifact["workflow_run"] = {"id": 999}


@pytest.mark.parametrize(
    "tamper",
    [
        mutate(("delivery", "runId"), 1),
        mutate(("delivery", "runAttempt"), 9),
        mutate(("delivery", "repository"), "attacker/x"),
        mutate(("delivery", "workflowPath"), ".github/workflows/other.yml"),
        mutate(("delivery", "commit"), "0" * 40),
        mutate(("delivery", "jobName"), "verify"),
        mutate(("delivery", "ref"), "refs/heads/feature"),
        mutate(("delivery", "event"), "push"),
        mutate(("delivery", "artifactName"), "other"),
        mutate(("source", "repository"), "attacker/x"),
        mutate(("kind",), "something-else"),
        mutate(("schema",), 2),
        mutate(("version",), "30.23.0.9"),
        mutate(("forkSha",), "not-a-commit"),
        mutate(("wheel", "sha256"), "0" * 64),
        mutate(("wheel", "size"), 1),
        mutate(("wheel", "filename"), "other.whl"),
        tamper_wheel,
        tamper_sums,
        tamper_digest,
        tamper_member,
        tamper_other_run,
    ],
)
def test_a_delivery_that_does_not_verify_is_refused_not_skipped(
    world: World, tamper: Callable[[dict[str, Any], dict[str, bytes], dict[str, Any]], None]
) -> None:
    world.deliver(NEW, 2, tamper=tamper)
    with pytest.raises(DeliveryError):
        world.plan()


def test_an_expired_artifact_for_the_newest_delivery_is_refused_loudly(world: World) -> None:
    world.deliver(NEW, 2, expired=(1,))
    with pytest.raises(DeliveryError, match="artifact"):
        world.plan()


def test_a_producer_recovery_attempt_with_the_same_version_and_hash_is_accepted(world: World) -> None:
    world.deliver(NEW, 2, attempts=2, expired=(1,))
    plan = world.plan()
    assert plan["state"] == "adopt"
    assert plan["producer"]["runAttempt"] == 2
    assert plan["producer"]["artifactName"] == "benchbox-sqlglot-delivery-a2"


def test_an_older_attempt_is_used_when_the_newer_attempt_artifact_has_expired(world: World) -> None:
    world.deliver(NEW, 2, attempts=2, expired=(2,))
    assert world.plan()["producer"]["runAttempt"] == 1


def test_a_failed_first_attempt_does_not_hide_a_successful_recovery_attempt(world: World) -> None:
    world.deliver(NEW, 2, attempts=2, receipts=(2,))
    assert world.plan()["producer"]["runAttempt"] == 2


def test_the_newest_run_carrying_the_receipt_is_preferred(world: World) -> None:
    first = world.deliver(NEW, 2)
    world.deliver(NEW, 3, wheel=first["wheel"])
    assert world.plan()["producer"]["runId"] == 3


def test_a_version_with_two_hashes_is_a_producer_exception_that_names_the_fork(world: World) -> None:
    world.deliver(NEW, 2)
    world.deliver(NEW, 3, wheel=world.build(NEW, dirty=True))
    code, plan = world.run_plan()
    assert code == delivery.EXIT_EXCEPTION
    assert plan["state"] == "exception"
    assert PRODUCER in plan["message"] and NEW in plan["message"]


def test_a_collision_on_a_version_core_will_not_adopt_does_not_block_a_newer_one(world: World) -> None:
    world.deliver("30.23.0.1", 2)
    world.deliver("30.23.0.1", 3, wheel=world.build("30.23.0.1", dirty=True))
    world.deliver(NEW, 4)
    world.deliver(NEW, 5, wheel=world.build(NEW, dirty=True))
    world.deliver(NEWER, 6)
    assert world.plan()["expected"]["version"] == NEWER


def test_a_collision_below_the_pin_leaves_core_current(world: World) -> None:
    world.deliver("30.23.0.1", 2)
    world.deliver("30.23.0.1", 3, wheel=world.build("30.23.0.1", dirty=True))
    assert world.plan()["state"] == "current"


def test_the_pinned_version_with_a_different_hash_is_a_producer_exception(world: World) -> None:
    world.api.runs.clear()
    world.deliver(OLD, 2, wheel=world.build(OLD, dirty=True))
    code, plan = world.run_plan()
    assert code == delivery.EXIT_EXCEPTION
    assert plan["state"] == "exception"


def test_a_run_listing_that_disagrees_with_its_total_count_is_refused(world: World) -> None:
    world.deliver(NEW, 2)
    world.api.runs_total = 99
    with pytest.raises(DeliveryError, match="total_count"):
        world.plan()


def test_runs_are_listed_across_every_page(world: World) -> None:
    for number in range(200, 330):
        world.deliver(OLD, number, wheel=world.pin_wheel, event="push")
    world.deliver(NEW, 2)
    assert world.plan()["expected"]["version"] == NEW


def job_reads(world: World) -> list[int]:
    found = (
        re.fullmatch(rf"repos/{PRODUCER}/actions/runs/(\d+)/attempts/\d+/jobs", path) for _, path in world.api.calls
    )
    return sorted(int(match[1]) for match in found if match)


def test_jobs_are_read_only_for_runs_that_show_a_receipt(world: World) -> None:
    for number in (1, 3, 5):
        world.deliver(NEWER, number, receipts=set())
    world.deliver(OLD, 2, wheel=world.pin_wheel)
    world.deliver(NEW, 4)
    assert world.plan()["expected"]["version"] == NEW
    assert job_reads(world) == [2, 4]


def test_a_receipt_whose_artifact_record_is_gone_still_counts_against_a_second_hash(world: World) -> None:
    world.deliver(NEW, 2)
    world.api.artifacts.pop(2)
    world.deliver(NEW, 3, wheel=world.build(NEW, dirty=True))
    assert world.plan()["state"] == "exception"


def test_a_newer_receipt_whose_artifact_is_gone_is_refused_not_skipped(world: World) -> None:
    world.deliver(NEW, 2)
    world.deliver(NEWER, 3)
    world.api.artifacts.pop(3)
    with pytest.raises(DeliveryError, match="no unexpired"):
        world.plan()


def test_a_run_whose_check_runs_cannot_be_read_is_refused(world: World) -> None:
    world.deliver(NEW, 2)
    world.api.unreadable_suites.add(2)
    with pytest.raises(DeliveryError, match="unreadable"):
        world.plan()


def test_a_rate_limited_plan_defers_without_a_proposal(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    api, _, _ = scripted_download(monkeypatch, [(1, b"", b"gh: API rate limit exceeded for installation (HTTP 403)")])
    output = world.tmp / "github-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    out_dir = world.tmp / "deferred"
    code = delivery.main(
        ["--config", str(REAL_CONFIG), "plan", "--root", str(world.clone), "--out-dir", str(out_dir)], api=api
    )
    assert code == 0
    assert output.read_text(encoding="utf-8") == "state=deferred\n"
    assert list(out_dir.iterdir()) == []
    assert "try again later" in capsys.readouterr().out


def test_a_suppressed_pair_is_skipped_for_the_next_best_delivery(world: World) -> None:
    world.deliver(NEW, 2)
    newer = world.deliver(NEWER, 3)
    entry = {"version": NEWER, "forkSha": FORK_SHA, "sha256": newer["sha256"], "reason": "reverted"}
    world.use_config(suppressed=[entry])
    plan = world.plan()
    assert plan["expected"]["version"] == NEW
    assert plan["skippedSuppressed"] == [{"version": NEWER, "forkSha": FORK_SHA, "sha256": newer["sha256"]}]


def test_a_suppressed_delivery_whose_artifact_expired_is_skipped_and_the_next_older_one_is_planned(
    world: World,
) -> None:
    world.deliver(NEW, 2)
    newer = world.deliver(NEWER, 3, expired=(1,))
    world.use_config(suppressed=[{"version": NEWER, "sha256": newer["sha256"], "reason": "reverted"}])
    plan = world.plan()
    assert plan["state"] == "adopt" and plan["expected"]["version"] == NEW
    assert plan["skippedSuppressed"] == [{"version": NEWER, "sha256": newer["sha256"]}]
    assert not [call for call in world.api.calls if "/runs/3/artifacts" in call[1]]


def test_a_suppressed_delivery_whose_record_no_longer_verifies_is_skipped(world: World) -> None:
    broken = world.deliver(NEWER, 3, tamper=mutate(("kind",), "other"))
    world.use_config(suppressed=[{"version": NEWER, "sha256": broken["sha256"], "reason": "reverted"}])
    assert world.plan()["state"] == "current"


def test_a_suppression_for_another_hash_of_the_version_does_not_hide_the_delivery(world: World) -> None:
    world.deliver(NEWER, 3)
    world.use_config(suppressed=[{"version": NEWER, "sha256": "0" * 64, "reason": "reverted"}])
    assert world.plan()["expected"]["version"] == NEWER


def test_a_suppressed_only_delivery_leaves_core_current(world: World) -> None:
    delivered = world.deliver(NEW, 2)
    world.use_config(suppressed=[{"version": NEW, "sha256": delivered["sha256"], "reason": "reverted"}])
    assert world.plan()["state"] == "current"


@pytest.mark.parametrize(
    "entry",
    [
        {"version": NEW, "sha256": "0" * 64, "reason": " "},
        {"sha256": "0" * 64, "reason": "reverted"},
        {"version": NEW, "sha256": "0" * 64, "forkSha": "not-a-commit", "reason": "reverted"},
    ],
)
def test_a_malformed_suppressed_entry_is_not_a_trust_root(world: World, entry: dict[str, str]) -> None:
    with pytest.raises(DeliveryError, match="trust root"):
        world.use_config(suppressed=[entry])


def test_prepare_emits_a_bundle_and_a_marked_pull_request_limited_to_the_adoption_paths(world: World) -> None:
    delivered = world.deliver(NEW, 2)
    prepared = world.prepare()
    assert prepared["branch"] == f"chore/sqlglot-{NEW}"
    assert prepared["title"] == f"chore(deps): adopt benchbox-sqlglot {NEW}"
    assert sorted(prepared["paths"]) == [
        "benchbox/_vendor/SQLGLOT_LICENSE.txt",
        "benchbox/_vendor/benchbox_sqlglot-30.23.0.2-py3-none-any.whl.zip",
        f"benchbox/_vendor/benchbox_sqlglot-{NEW}-py3-none-any.whl.zip",
        "benchbox/_vendor/sqlglot.json",
        delivery.fragment_for(NEW),
        "scripts/sqlglot_runtime_baseline.json",
    ]
    fragment = json.loads(sh(world.clone, "git", "show", f"{prepared['head']}:{delivery.fragment_for(NEW)}"))
    assert fragment["entries"][0]["category"] == "changed" and NEW in fragment["entries"][0]["text"]
    marker = delivery.parse_marker(prepared["body"])
    assert marker == {
        "version": NEW,
        "forkSha": FORK_SHA,
        "upstreamSha": UPSTREAM_SHA,
        "sha256": delivered["sha256"],
        "runId": 2,
        "runAttempt": 1,
        "headSha": prepared["head"],
        "baseSha": prepared["base"],
        "unexecuted": 0,
    }
    pin = json.loads(sh(world.clone, "git", "show", f"{prepared['head']}:benchbox/_vendor/sqlglot.json"))
    assert pin["sha256"] == delivered["sha256"]
    assert sh(world.clone, "git", "bundle", "verify", str(world.tmp / "prepared" / delivery.BUNDLE_FILE))
    assert sh(world.clone, "git", "status", "--porcelain") == ""


def test_prepare_refuses_a_wheel_that_does_not_match_the_plan_and_writes_no_bundle(world: World) -> None:
    world.deliver(NEW, 2)
    code, plan = world.run_plan()
    assert code == 0
    plan["expected"]["sha256"] = "0" * 64
    (world.tmp / "plan" / delivery.PLAN_FILE).write_text(json.dumps(plan))
    with pytest.raises(DeliveryError, match="plan hash"):
        delivery.prepare(
            world.clone, world.tmp / "plan", world.tmp / "prepared", world.config, checks=None, recorder=None
        )
    assert not (world.tmp / "prepared" / delivery.BUNDLE_FILE).exists()


def test_prepare_refuses_an_adopter_that_touches_anything_else(world: World) -> None:
    world.deliver(NEW, 2)
    world.run_plan()

    def stray(root: Path) -> None:
        (root / "scripts" / "stray.py").write_text("print('x')\n")

    with pytest.raises(DeliveryError, match="outside the allowed set"):
        delivery.prepare(
            world.clone, world.tmp / "plan", world.tmp / "prepared", world.config, checks=stray, recorder=None
        )
    assert not (world.tmp / "prepared" / delivery.BUNDLE_FILE).exists()


def test_prepare_refuses_an_adoption_that_changes_expected_outcomes(world: World) -> None:
    world.deliver(NEW, 2)
    world.run_plan()

    def rewrite_outcomes(root: Path) -> None:
        path = root / delivery.BASELINE
        baseline = json.loads(path.read_text(encoding="utf-8"))
        baseline["cases"] = [{"id": "changed-outcome"}]
        path.write_text(json.dumps(baseline, indent=2) + "\n", encoding="utf-8")

    with pytest.raises(DeliveryError, match="expected outcomes"):
        delivery.prepare(
            world.clone,
            world.tmp / "plan",
            world.tmp / "prepared",
            world.config,
            checks=rewrite_outcomes,
            recorder=None,
        )
    assert not (world.tmp / "prepared" / delivery.BUNDLE_FILE).exists()


CORPUS = delivery.CORPUS_DIR


def seed_corpus(world: World, area: str, recorded: dict[str, Any]) -> None:
    path = world.clone / CORPUS / f"{area}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(recorded, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    sh(world.clone, "git", "add", CORPUS)
    sh(world.clone, "git", "commit", "-m", "seed corpus")
    sh(world.clone, "git", "push", "origin", "develop")


def rewriting(area: str, recorded: dict[str, Any]) -> Callable[[Path, str], None]:
    def record(root: Path, archive: str) -> None:
        assert archive == f"benchbox_sqlglot-{NEW}-py3-none-any.whl.zip"
        assert (root / "benchbox" / "_vendor" / archive).is_file()
        (root / CORPUS / f"{area}.json").write_text(
            json.dumps(recorded, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )

    return record


def test_prepare_re_records_a_corpus_difference_in_the_one_adoption_commit_and_lists_the_case(world: World) -> None:
    seed_corpus(world, "area_adapters", {"case_a": {"fork": "SELECT 1 FROM `t`", "legacy": "SELECT 1 FROM t"}})
    world.deliver(NEW, 2)
    world.recorder = rewriting("area_adapters", {"case_a": {"fork": "SELECT 1 FROM t", "legacy": "SELECT 1 FROM t"}})
    prepared = world.prepare()
    assert f"{CORPUS}/area_adapters.json" in prepared["paths"]
    assert sh(world.clone, "git", "rev-list", "--count", f"{prepared['base']}..{prepared['head']}") == "1"
    committed = json.loads(sh(world.clone, "git", "show", f"{prepared['head']}:{CORPUS}/area_adapters.json"))
    assert committed["case_a"]["fork"] == "SELECT 1 FROM t"
    body = prepared["body"]
    assert "## Golden corpus changes" in body
    assert "`area_adapters` / `case_a` (changed)" in body
    assert "fork, before:\n```\nSELECT 1 FROM `t`\n```" in body
    assert "fork, after:\n```\nSELECT 1 FROM t\n```" in body
    assert "legacy, before" not in body
    assert delivery.parse_marker(body)["headSha"] == prepared["head"]


def test_a_published_adoption_with_a_corpus_change_is_still_owned_and_armable(world: World) -> None:
    seed_corpus(world, "area_adapters", {"case_a": {"fork": "x", "legacy": "y"}})
    world.deliver(NEW, 2)
    world.recorder = rewriting("area_adapters", {"case_a": {"fork": "z", "legacy": "y"}})
    world.prepare()
    world.publish()
    assert len(world.api.pulls) == 1 and "Golden corpus changes" in world.api.pulls[0]["body"]
    owned, foreign = delivery.open_adoptions(world.api, world.config, CONSUMER, APP)
    assert len(owned) == 1 and not foreign


def test_prepare_with_no_corpus_difference_leaves_the_corpus_and_the_body_untouched(world: World) -> None:
    recorded = {"case_a": {"fork": "SELECT 1", "legacy": "SELECT 1"}}
    seed_corpus(world, "area_adapters", recorded)
    world.deliver(NEW, 2)
    world.recorder = rewriting("area_adapters", recorded)
    prepared = world.prepare()
    assert not [path for path in prepared["paths"] if path.startswith(CORPUS)]
    assert "Golden corpus" not in prepared["body"]
    assert "recorded golden corpus" not in prepared["body"]


def test_prepare_lists_added_and_removed_cases(world: World) -> None:
    seed_corpus(world, "area_ddl", {"gone": {"fork": "a", "legacy": "b"}})
    world.deliver(NEW, 2)
    world.recorder = rewriting("area_ddl", {"fresh": {"fork": "c", "legacy": "d"}})
    body = world.prepare()["body"]
    assert "`area_ddl` / `fresh` (added)" in body and "`area_ddl` / `gone` (removed)" in body


def test_prepare_bounds_the_listed_corpus_cases_and_says_so(world: World) -> None:
    seed_corpus(world, "area_ddl", {})
    world.deliver(NEW, 2)
    many = {f"case_{index:03d}": {"fork": "f" * 5000, "legacy": "l"} for index in range(60)}
    world.recorder = rewriting("area_ddl", many)
    body = world.prepare()["body"]
    assert "60 recorded case(s)" in body and "area_ddl: 60" in body
    assert f"the first {delivery.MAX_LISTED_CASES} follow" in body
    assert body.count("### `area_ddl`") == delivery.MAX_LISTED_CASES
    assert "5000 characters in all" in body
    assert len(body) < 60000


def test_the_corpus_section_never_exceeds_its_overall_cap(world: World) -> None:
    changes = [
        {
            "area": "a" * 5000,
            "case": f"case_{index}" + "c" * 5000,
            "before": {"fork": "f" * 600, "legacy": "l" * 600, "classification": "x" * 600, "reason": "r" * 600},
            "after": {"fork": "g" * 600, "legacy": "m" * 600, "classification": "y" * 600, "reason": "s" * 600},
        }
        for index in range(delivery.MAX_LISTED_CASES)
    ]
    section = delivery.render_corpus_changes(changes)
    assert len(section) <= delivery.MAX_SECTION_CHARS + 2
    listed = section.count("### `")
    assert 0 < listed < len(changes)
    assert f"the first {listed} follow" in section


def test_a_prepared_body_that_hides_the_corpus_changes_is_refused_before_any_mutation(world: World) -> None:
    seed_corpus(world, "area_adapters", {"case_a": {"fork": "x", "legacy": "y"}})
    world.deliver(NEW, 2)
    world.recorder = rewriting("area_adapters", {"case_a": {"fork": "z", "legacy": "y"}})
    world.prepare()
    path = world.tmp / "prepared" / delivery.PULL_REQUEST_FILE
    pull = json.loads(path.read_text(encoding="utf-8"))
    start = pull["body"].index("## Golden corpus changes")
    end = pull["body"].index("<!-- sqlglot-delivery:")
    pull["body"] = pull["body"][:start] + pull["body"][end:]
    path.write_text(json.dumps(pull))
    with pytest.raises(DeliveryError, match="body differs"):
        world.publish()
    assert not world.api.mutations and world.remote_branches() == ["develop"]


def translation_change(
    platform: str = "questdb", benchmark: str = "tpchavoc", query: str = "18_v10", before: str | None = None
) -> delivery.TranslationChange:
    return {
        "platform": platform,
        "benchmark": benchmark,
        "query": query,
        "before": "SELECT a FROM t WHERE x = 1 AND y IN (SELECT 1)" if before is None else before,
        "after": "SELECT a FROM t WHERE x = 1 AND CASE WHEN y IN (SELECT 1) THEN 1 ELSE 0 END = 1",
    }


def test_prepare_reports_every_changed_translation_between_the_base_and_the_adoption_commit(world: World) -> None:
    world.deliver(NEW, 2)
    calls: list[tuple[Path, str, str]] = []
    changes = [translation_change(), translation_change("spark,glue", "tpch", "7")]

    def reporter(root: Path, base: str, head: str) -> list[delivery.TranslationChange]:
        calls.append((root, base, head))
        return changes

    world.reporter = reporter
    prepared = world.prepare()
    assert calls == [(world.clone, prepared["base"], prepared["head"])]
    body = prepared["body"]
    assert "## Translated query changes" in body and "2 (platform, benchmark, query) entries" in body
    assert "- `questdb` / `tpchavoc` / `18_v10`" in body and "- `spark,glue` / `tpch` / `7`" in body
    assert "### `questdb` / `tpchavoc` / `18_v10`" in body
    assert "- a FROM t WHERE x = 1 AND y IN (SELECT 1)" in body
    assert "+ a FROM t WHERE x = 1 AND CASE WHEN y IN (SELECT 1)" in body
    saved = json.loads((world.tmp / "prepared" / delivery.TRANSLATION_FILE).read_text(encoding="utf-8"))
    assert saved == changes
    assert "acknowledges nothing" in body
    assert delivery.TRANSLATION_FILE not in prepared["paths"]


def test_prepare_states_that_no_translation_changed(world: World) -> None:
    world.deliver(NEW, 2)
    body = world.prepare()["body"]
    assert "changes no translated query on any platform" in body


def test_prepare_bounds_the_translation_report_and_keeps_the_full_list_in_the_artifact(world: World) -> None:
    world.deliver(NEW, 2)
    many = [translation_change("questdb", "tpchavoc", f"{index}_v{index}", "b" * 4000) for index in range(900)]
    world.reporter = lambda root, base, head: many
    body = world.prepare()["body"]
    assert "900 (platform, benchmark, query) entries" in body
    assert delivery.TRANSLATION_FILE in body and "There are too many to list" in body
    assert body.count("### `questdb`") <= delivery.MAX_LISTED_CASES
    assert len(body) < 60000
    assert len(json.loads((world.tmp / "prepared" / delivery.TRANSLATION_FILE).read_text(encoding="utf-8"))) == 900


def test_publish_accepts_a_body_matching_the_recomputed_translation_report(world: World) -> None:
    world.deliver(NEW, 2)
    world.reporter = lambda root, base, head: [translation_change()]
    world.prepare()
    assert world.publish(dry_run=True)["outcome"] == "created"


def test_publish_refuses_a_body_whose_translation_report_differs_from_the_recomputed_one(world: World) -> None:
    world.deliver(NEW, 2)
    world.reporter = lambda root, base, head: [translation_change()]
    world.prepare()
    world.reporter = lambda root, base, head: [translation_change(), translation_change("duckdb", "tpch", "1")]
    with pytest.raises(DeliveryError, match="does not list the translated query changes"):
        world.publish()
    assert not world.api.mutations and world.remote_branches() == ["develop"]


def test_publish_refuses_a_body_that_hides_the_translation_report(world: World) -> None:
    world.deliver(NEW, 2)
    world.reporter = lambda root, base, head: [translation_change()]
    world.prepare()
    path = world.tmp / "prepared" / delivery.PULL_REQUEST_FILE
    pull = json.loads(path.read_text(encoding="utf-8"))
    start = pull["body"].index(delivery.TRANSLATION_HEADING)
    end = pull["body"].index("<!-- sqlglot-delivery:")
    pull["body"] = pull["body"][:start] + pull["body"][end:]
    path.write_text(json.dumps(pull))
    with pytest.raises(DeliveryError, match="body differs"):
        world.publish()
    assert not world.api.mutations and world.remote_branches() == ["develop"]


def test_publish_refuses_a_body_with_a_second_translation_section(world: World) -> None:
    world.deliver(NEW, 2)
    world.reporter = lambda root, base, head: [translation_change()]
    world.prepare()
    path = world.tmp / "prepared" / delivery.PULL_REQUEST_FILE
    pull = json.loads(path.read_text(encoding="utf-8"))
    pull["body"] = pull["body"].replace(
        "<!-- sqlglot-delivery:", f"{delivery.TRANSLATION_HEADING}\n\n<!-- sqlglot-delivery:"
    )
    path.write_text(json.dumps(pull))
    with pytest.raises(DeliveryError, match="body differs"):
        world.publish()


def test_publish_fails_closed_when_the_translation_report_cannot_be_recomputed(world: World) -> None:
    world.deliver(NEW, 2)
    world.prepare()

    def broken(root: Path, base: str, head: str) -> list[delivery.TranslationChange]:
        raise RuntimeError("emission failed")

    world.reporter = broken
    with pytest.raises(DeliveryError, match="could not be recomputed: emission failed"):
        world.publish()
    assert not world.api.mutations


def test_prepare_fails_when_the_translation_report_cannot_be_computed(world: World) -> None:
    world.deliver(NEW, 2)

    def broken(root: Path, base: str, head: str) -> list[delivery.TranslationChange]:
        raise RuntimeError("emission failed")

    world.reporter = broken
    with pytest.raises(DeliveryError, match="translation report failed: emission failed"):
        world.prepare()


def amend_bundle(world: World, prepared: dict[str, Any], path_to_change: Path) -> None:
    sh(world.clone, "git", "add", str(path_to_change))
    env = {
        "GIT_AUTHOR_NAME": "b",
        "GIT_AUTHOR_EMAIL": delivery.BOT_EMAIL,
        "GIT_COMMITTER_NAME": "b",
        "GIT_COMMITTER_EMAIL": delivery.BOT_EMAIL,
    }
    subprocess.check_call(["git", "commit", "--amend", "--no-edit"], cwd=world.clone, env={**os.environ, **env})
    head = sh(world.clone, "git", "rev-parse", "HEAD")
    bundle = world.tmp / "prepared" / delivery.BUNDLE_FILE
    bundle.unlink()
    sh(world.clone, "git", "bundle", "create", str(bundle), prepared["branch"], f"^{prepared['base']}")
    path = world.tmp / "prepared" / delivery.PULL_REQUEST_FILE
    pull = json.loads(path.read_text(encoding="utf-8"))
    pull["body"] = pull["body"].replace(prepared["head"], head)
    pull["head"] = head
    path.write_text(json.dumps(pull))


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "[]\n",
        json.dumps({"c": {"fork": "a"}}, indent=2) + "\n",
        json.dumps({"c": {"fork": "a", "legacy": 1}}, indent=2) + "\n",
        json.dumps({"c": {"fork": "a", "legacy": "b"}}),
        json.dumps({"c": {"legacy": "b", "fork": "a"}}, indent=4) + "\n",
    ],
)
def test_a_prepared_corpus_file_that_is_not_a_canonical_recording_is_refused(world: World, text: str) -> None:
    seed_corpus(world, "area_adapters", {"case_a": {"fork": "x", "legacy": "y"}})
    world.deliver(NEW, 2)
    world.recorder = rewriting("area_adapters", {"case_a": {"fork": "z", "legacy": "y"}})
    prepared = world.prepare()
    recording = world.clone / CORPUS / "area_adapters.json"
    recording.write_text(text, encoding="utf-8")
    amend_bundle(world, prepared, recording)
    with pytest.raises(DeliveryError, match="not publishable"):
        world.publish()
    assert not world.api.mutations and world.remote_branches() == ["develop"]


@pytest.mark.parametrize(
    "path",
    [
        f"{CORPUS}/nested/area_x.json",
        f"{CORPUS}/area_x.py",
        "tests/unit/sql_compat/golden_corpus/area_adapters.py",
        "tests/unit/sql_compat/golden_corpus/frozen/area_adapters.json",
        "tests/unit/sql_compat/recorded/area_x.json",
    ],
)
def test_only_the_recorded_corpus_directory_is_allowed_beyond_the_adoption_paths(path: str) -> None:
    base = [
        delivery.PIN,
        delivery.BASELINE,
        delivery.fragment_for(NEW),
        f"benchbox/_vendor/benchbox_sqlglot-{NEW}-py3-none-any.whl.zip",
    ]
    delivery.check_adoption_paths([*base, f"{CORPUS}/area_x.json"], NEW)
    with pytest.raises(DeliveryError, match="outside the allowed set"):
        delivery.check_adoption_paths([*base, path], NEW)


def recorder_root(world: World, main: str) -> Path:
    root = world.tmp / "recorder-root"
    vendor = root / "benchbox" / "_vendor"
    vendor.mkdir(parents=True)
    (root / "benchbox" / "__init__.py").write_text("")
    shutil.copyfile(REPO / "benchbox" / "_vendor" / "__init__.py", vendor / "__init__.py")
    adopt_wheel(world.build(NEW), vendor)
    package = root.joinpath(*delivery.CORPUS_MODULE.split("."))
    package.mkdir(parents=True)
    for parent in [package, *package.parents]:
        if parent == root:
            break
        (parent / "__init__.py").write_text("")
    (package / "__main__.py").write_text(main)
    return root


ARCHIVE = f"benchbox_sqlglot-{NEW}-py3-none-any.whl.zip"


def test_the_real_recorder_runs_the_corpus_module_from_the_checkout_against_the_pinned_archive(world: World) -> None:
    root = recorder_root(
        world,
        "import json, pathlib\n"
        "import benchbox._vendor as v\n"
        "d = pathlib.Path(__file__).parent / 'recorded'\n"
        "d.mkdir(exist_ok=True)\n"
        "(d / 'area_x.json').write_text(json.dumps({'case': {'fork': v.__path__[-1], 'legacy': 'l'}}))\n",
    )
    delivery.record_corpus(root, ARCHIVE)
    recorded = json.loads(root.joinpath(CORPUS, "area_x.json").read_text(encoding="utf-8"))
    assert ARCHIVE in recorded["case"]["fork"] and str(root) in recorded["case"]["fork"]


def test_the_real_recorder_refuses_a_runtime_that_is_not_the_delivered_archive(world: World) -> None:
    root = recorder_root(world, "raise SystemExit(0)\n")
    with pytest.raises(DeliveryError, match="would not load the delivered runtime"):
        delivery.record_corpus(root, "benchbox_sqlglot-9.9.9.9-py3-none-any.whl.zip")


def test_the_real_recorder_fails_loudly_when_the_corpus_module_fails(world: World) -> None:
    root = recorder_root(world, "raise RuntimeError('boom')\n")
    with pytest.raises(DeliveryError, match="(?s)recording the golden corpus failed.*boom"):
        delivery.record_corpus(root, ARCHIVE)


def test_prepare_refuses_a_recorder_that_writes_outside_the_corpus_directory(world: World) -> None:
    world.deliver(NEW, 2)
    world.run_plan()

    def stray(root: Path, archive: str) -> None:
        (root / "tests").mkdir(exist_ok=True)
        (root / "tests" / "golden.py").write_text("x = 1\n")

    with pytest.raises(DeliveryError, match="outside the allowed set"):
        delivery.prepare(
            world.clone, world.tmp / "plan", world.tmp / "prepared", world.config, checks=None, recorder=stray
        )
    assert not (world.tmp / "prepared" / delivery.BUNDLE_FILE).exists()


def test_a_wheel_built_for_another_version_is_refused(world: World) -> None:
    world.deliver(NEWER, 2, wheel=world.build(NEW))
    with pytest.raises(DeliveryError):
        world.plan()


def test_publish_pushes_the_branch_and_opens_one_marked_pull_request(world: World) -> None:
    world.deliver(NEW, 2)
    prepared = world.prepare()
    result = world.publish()
    assert result["outcome"] == "created"
    assert world.remote_branches() == ["chore/sqlglot-30.23.0.3", "develop"]
    assert world.api.branch_sha(prepared["branch"]) == prepared["head"]
    posts = world.api.mutated("POST")
    assert [path for _, path, _ in posts] == [f"repos/{CONSUMER}/pulls"]
    body = posts[0][2]
    assert body["base"] == "develop" and body["head"] == prepared["branch"] and body["title"] == prepared["title"]
    assert delivery.parse_marker(body["body"])["sha256"] == world.plan()["expected"]["sha256"]


def test_a_duplicate_poll_changes_nothing(world: World) -> None:
    world.deliver(NEW, 2)
    world.prepare()
    world.publish()
    world.api.mutations.clear()
    again = world.publish()
    assert again["outcome"] == "exists"
    assert not world.api.mutations
    assert len(world.api.pulls) == 1


def test_a_tooling_only_producer_run_after_publication_changes_nothing(world: World) -> None:
    first = world.deliver(NEW, 2)
    world.prepare()
    world.publish()
    world.api.mutations.clear()
    world.deliver(NEW, 3, wheel=first["wheel"])
    world.reset()
    world.prepare()
    assert world.publish()["outcome"] == "exists"
    assert not world.api.mutations


def test_an_interrupted_run_resumes_from_the_pushed_branch(world: World) -> None:
    world.deliver(NEW, 2)
    world.prepare()
    world.api.fail_once.add(("POST", f"repos/{CONSUMER}/pulls"))
    with pytest.raises(DeliveryError, match="injected"):
        world.publish()
    assert "chore/sqlglot-30.23.0.3" in world.remote_branches() and not world.api.pulls
    pushed = world.api.branch_sha("chore/sqlglot-30.23.0.3")
    resumed = world.publish()
    assert resumed["actions"][0]["do"] == "resume-branch"
    assert len(world.api.pulls) == 1
    assert world.api.branch_sha("chore/sqlglot-30.23.0.3") == pushed


def test_a_fresh_preparation_on_an_unmoved_develop_resumes_the_same_commit(world: World) -> None:
    world.deliver(NEW, 2)
    prepared = world.prepare()
    world.api.fail_once.add(("POST", f"repos/{CONSUMER}/pulls"))
    with pytest.raises(DeliveryError):
        world.publish()
    world.reset()
    assert world.prepare()["head"] == prepared["head"]
    assert world.publish()["actions"][0]["do"] == "resume-branch"
    assert world.api.branch_sha("chore/sqlglot-30.23.0.3") == prepared["head"]
    assert len(world.api.pulls) == 1


def test_a_branch_left_by_a_preparation_on_an_older_develop_is_refused_not_overwritten(world: World) -> None:
    world.deliver(NEW, 2)
    world.prepare()
    world.api.fail_once.add(("POST", f"repos/{CONSUMER}/pulls"))
    with pytest.raises(DeliveryError):
        world.publish()
    pushed = world.api.branch_sha("chore/sqlglot-30.23.0.3")
    world.reset()
    sh(world.clone, "git", "commit", "--allow-empty", "-m", "unrelated develop movement")
    sh(world.clone, "git", "push", "origin", "develop")
    world.prepare()
    with pytest.raises(DeliveryError, match="not a clean adoption"):
        world.publish()
    assert world.api.branch_sha("chore/sqlglot-30.23.0.3") == pushed
    assert not world.api.pulls


def test_an_interruption_before_the_old_pull_request_is_closed_resumes_the_closure(world: World) -> None:
    world.deliver(NEW, 2)
    world.deliver(NEWER, 3)
    sha = sh(world.clone, "git", "rev-parse", "HEAD")
    world.api.add_pull(41, f"chore/sqlglot-{NEW}", sha)
    world.prepare()
    world.api.fail_once.add(("PATCH", f"repos/{CONSUMER}/pulls/41"))
    with pytest.raises(DeliveryError, match="injected"):
        world.publish()
    assert [pull["state"] for pull in world.api.pulls if pull["number"] == 41] == ["open"]
    again = world.publish()
    assert again["outcome"] == "exists"
    assert world.api.pull(41)["state"] == "closed"


def reconcile(world: World, dry_run: bool = False) -> list[dict[str, Any]]:
    return delivery.reconcile(
        world.api, world.config, world.clone, repo=CONSUMER, login=APP, dry_run=dry_run, environ=ENABLED
    )


@pytest.fixture
def api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    monkeypatch.setattr(delivery, "live_pin", lambda *args: {"version": OLD, "sha256": "1" * 64})
    monkeypatch.setattr(delivery, "git", lambda *args, **kwargs: BASE_SHA)
    return FakeGitHub(tmp_path)


def obstacle(api: FakeGitHub) -> str | None:
    return delivery.publication_obstacle(
        api, delivery.load_config(REAL_CONFIG), CONSUMER, api.bare, "origin", {}, NEW, "2" * 64
    )


def reconcile_pulls(api: FakeGitHub, *, suppressed: bool = False) -> list[dict[str, Any]]:
    config = delivery.load_config(REAL_CONFIG)
    if suppressed:
        config = replace(config, suppressed=(delivery.Suppression(NEWER, "3" * 64, None),))
    return delivery.reconcile(api, config, api.bare, repo=CONSUMER, login=APP, environ=ENABLED)


@pytest.mark.parametrize("protection", ["armed", "held", "green", "edited", "retargeted", "moved"])
def test_reconcile_rechecks_ownership_and_protection_before_closing(api: FakeGitHub, protection: str) -> None:
    api.add_pull(41, f"chore/sqlglot-{OLD}", "1" * 40, digest="1" * 64)

    def protect(pull: dict[str, Any]) -> None:
        if protection == "armed":
            pull["auto_merge"] = {"merge_method": "squash"}
        elif protection == "held":
            pull["labels"] = [{"name": "no-auto-merge"}]
        elif protection == "green":
            api.checks[pull["head"]["sha"]] = [{"status": "completed", "conclusion": "success"}]
        elif protection == "edited":
            api.edits[41] = ["human"]
        elif protection == "retargeted":
            pull["base"]["ref"] = "release"
        else:
            api.forge_push(41)

    api.on_read[41] = [protect]
    action = {"number": 41, "head": "1" * 40, "do": "close-pull-request"}
    assert not delivery.close_superseded(api, delivery.load_config(REAL_CONFIG), CONSUMER, APP, action, "Superseded")
    assert not api.mutations and api.pull(41)["state"] == "open"


def obsolete_pull(api: FakeGitHub, protection: str, *, version: str = OLD) -> dict[str, Any]:
    api.add_pull(41, f"chore/sqlglot-{version}", "1" * 40, digest="1" * 64, auto_merge=protection == "armed")
    if protection == "green":
        api.checks["1" * 40] = [{"status": "completed", "conclusion": "success"}]
    return api.pull(41)


@pytest.mark.parametrize("protection", ["armed", "green"])
def test_reconcile_closes_a_green_or_armed_proposal_the_live_pin_covers(api: FakeGitHub, protection: str) -> None:
    pull = obsolete_pull(api, protection)
    actions = reconcile_pulls(api)
    assert [(action["do"], action["number"]) for action in actions] == [("close-pull-request", 41)]
    assert pull["state"] == "closed"


@pytest.mark.parametrize("protection", ["armed", "green"])
def test_reconcile_leaves_a_green_or_armed_proposal_that_can_still_land(api: FakeGitHub, protection: str) -> None:
    pull = obsolete_pull(api, protection, version=NEWER)
    assert not reconcile_pulls(api)
    assert not api.mutations and pull["state"] == "open"


@pytest.mark.parametrize("protection", ["armed", "green"])
@pytest.mark.parametrize("change", ["held", "moved", "uncovered"])
def test_reconcile_rechecks_an_obsolete_proposal_before_closing(
    api: FakeGitHub, monkeypatch: pytest.MonkeyPatch, protection: str, change: str
) -> None:
    pull = obsolete_pull(api, protection)
    if change == "held":
        api.on_read[41] = [lambda live: live["labels"].append({"name": delivery.HOLD_LABEL})]
    elif change == "moved":
        api.on_read[41] = [lambda live: api.forge_push(41)]
    else:
        pins = iter([{"version": OLD, "sha256": "1" * 64}, {"version": "30.23.0.1", "sha256": "1" * 64}])
        monkeypatch.setattr(delivery, "live_pin", lambda *args: next(pins))
    assert not reconcile_pulls(api)
    assert not api.mutations and pull["state"] == "open"


def test_the_open_pull_scan_skips_a_pull_request_that_removes_the_pin(api: FakeGitHub) -> None:
    api.add_pull(41, "release/update", "1" * 40, author="human", title="Drop the pin", body="")
    api.pin_changes["1" * 40] = None
    assert obstacle(api) is None


@pytest.mark.parametrize(
    "pin",
    [
        b"not json",
        b"\xff",
        [],
        {"version": NEW},
        {"version": 30, "sha256": "2" * 64},
        {"version": "latest", "sha256": "2" * 64},
        {"version": NEW, "sha256": "short"},
    ],
)
def test_the_open_pull_scan_names_a_malformed_pin(api: FakeGitHub, pin: object) -> None:
    api.add_pull(41, "release/update", "1" * 40, author="human", title="Refresh", body="")
    api.pin_changes["1" * 40] = pin
    with pytest.raises(DeliveryError, match="pull request #41 is malformed"):
        obstacle(api)
    assert not api.mutations


def test_reconciliation_refuses_a_different_hash_at_the_same_version(api: FakeGitHub) -> None:
    api.add_pull(41, f"chore/sqlglot-{OLD}", "1" * 40, digest="0" * 64)
    with pytest.raises(DeliveryError, match="conflicting wheel hashes"):
        reconcile_pulls(api)
    assert not api.mutations


@pytest.mark.parametrize("conflict", [False, True])
def test_manual_adoption_is_recognized_by_pin_not_title_or_branch(api: FakeGitHub, conflict: bool) -> None:
    api.add_pull(41, "release/update", "1" * 40, author="human", title="Refresh", body="")
    api.pin_changes["1" * 40] = {"version": NEW, "sha256": "0" * 64 if conflict else "2" * 64}
    if conflict:
        with pytest.raises(DeliveryError, match="conflicting wheel hashes"):
            obstacle(api)
    else:
        assert obstacle(api) == "occupied"
    assert not api.mutations


@pytest.mark.parametrize("association", ["CONTRIBUTOR", "MEMBER"])
def test_a_fork_pull_reserves_an_adoption_only_when_a_maintainer_opened_it(api: FakeGitHub, association: str) -> None:
    api.add_pull(41, "other", "1" * 40, author="human", title=delivery.title_for(NEW))
    api.add_pull(42, "fork", "2" * 40, author="human", association=association)
    api.pull(42)["head"]["repo"]["full_name"] = "other/BenchBox"
    api.pin_changes["2" * 40] = {"version": NEW, "sha256": "2" * 64}
    assert obstacle(api) == ("occupied" if association == "MEMBER" else None)
    assert ("GET", f"repos/other/BenchBox/contents/{delivery.PIN}") in api.calls or association != "MEMBER"
    assert api.pull(41)["state"] == api.pull(42)["state"] == "open"


def test_a_hash_conflict_is_refused_even_after_an_open_pull_already_covers_the_version(api: FakeGitHub) -> None:
    api.add_pull(41, "first", "1" * 40, author="human", title="Refresh", body="")
    api.add_pull(42, "second", "2" * 40, author="human", title="Refresh", body="")
    api.pin_changes["1" * 40] = {"version": NEWER, "sha256": "9" * 64}
    api.pin_changes["2" * 40] = {"version": NEW, "sha256": "0" * 64}
    with pytest.raises(DeliveryError, match="conflicting wheel hashes"):
        obstacle(api)
    assert not api.mutations


def test_a_newer_delivery_supersedes_an_older_unarmed_unheld_automation_pull_request(world: World) -> None:
    world.deliver(NEW, 2)
    world.deliver(NEWER, 3)
    old = world.api.add_pull(41, f"chore/sqlglot-{NEW}", "1" * 40)
    world.prepare()
    result = world.publish()
    assert result["outcome"] == "created"
    assert world.api.pull(41)["state"] == "closed"
    open_numbers = [pull["number"] for pull in world.api.pulls if pull["state"] == "open"]
    assert len(open_numbers) == 1 and open_numbers != [old["number"]]
    assert any(path.endswith("/issues/41/comments") for _, path, _ in world.api.mutations)


@pytest.mark.parametrize("protection", ["none", "armed", "green", "held", "late-hold", "moved"])
def test_rollback_closes_even_armed_or_green_proposals_but_respects_holds_and_head_changes(
    api: FakeGitHub, protection: str
) -> None:
    suppressed = 41
    api.add_pull(suppressed, f"chore/sqlglot-{NEWER}", "1" * 40, digest="3" * 64)
    pull = api.pull(suppressed)
    if protection == "armed":
        pull["auto_merge"] = {"merge_method": "squash"}
    elif protection == "green":
        api.checks[pull["head"]["sha"]] = [{"status": "completed", "conclusion": "success"}]
    elif protection == "held":
        pull["labels"] = [{"name": delivery.HOLD_LABEL}]
    elif protection == "late-hold":
        api.on_read[suppressed] = [lambda live: live["labels"].append({"name": delivery.HOLD_LABEL})]
    elif protection == "moved":
        api.on_read[suppressed] = [lambda live: api.forge_push(suppressed)]

    actions = reconcile_pulls(api, suppressed=True)
    if protection in {"held", "late-hold", "moved"}:
        assert not actions and not api.mutations and pull["state"] == "open"
    else:
        assert [(action["do"], action["number"]) for action in actions] == [("close-suppressed", suppressed)]
        assert pull["state"] == "closed"


def test_a_rollback_between_the_scan_and_the_close_keeps_the_pull_request_open(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.api.add_pull(41, f"chore/sqlglot-{OLD}", "1" * 40, digest=world.pin["sha256"])
    original = delivery.live_pin
    reads: list[int] = []

    def rolled_back(*args: Any) -> dict[str, Any]:
        pin = original(*args)
        reads.append(1)
        return pin if len(reads) == 1 else {**pin, "version": "30.23.0.1", "sha256": "5" * 64}

    monkeypatch.setattr(delivery, "live_pin", rolled_back)
    assert not reconcile(world)
    assert len(reads) == 2 and not world.api.mutations and world.api.pull(41)["state"] == "open"


@pytest.mark.parametrize("preserved", ["armed", "green", "held"])
def test_an_older_armed_green_or_held_pull_request_is_preserved_and_the_newer_delivery_waits(
    world: World, preserved: str
) -> None:
    world.deliver(NEW, 2)
    world.deliver(NEWER, 3)
    world.api.add_pull(
        41,
        f"chore/sqlglot-{NEW}",
        "1" * 40,
        auto_merge=preserved == "armed",
        labels=("no-auto-merge",) if preserved == "held" else (),
    )
    if preserved == "green":
        world.api.checks["1" * 40] = [{"status": "completed", "conclusion": "success"}]
    world.prepare()
    result = world.publish()
    assert result["outcome"] == "waiting" and result["preserved"] == [41]
    assert not world.api.mutations
    assert world.remote_branches() == ["develop"]


def test_a_burst_of_deliveries_keeps_one_active_pull_request(world: World) -> None:
    world.deliver(NEW, 2)
    world.prepare()
    world.publish()
    created = [pull["number"] for pull in world.api.pulls]
    for version, run_id in ((NEWER, 3), ("30.23.0.5", 4)):
        world.deliver(version, run_id)
        world.reset()
        world.prepare()
        world.publish()
        opened = [pull for pull in world.api.pulls if pull["state"] == "open"]
        assert len(opened) == 1 and opened[0]["number"] not in created
        created.append(opened[0]["number"])


def test_human_authored_and_human_modified_pull_requests_are_never_touched(world: World) -> None:
    world.deliver(NEW, 2)
    world.deliver(NEWER, 3)
    world.api.add_pull(41, "chore/sqlglot-30.23.0.1", "1" * 40, author="a-human")
    world.api.add_pull(42, f"chore/sqlglot-{NEW}", "2" * 40)
    world.api.forge_push(42)
    world.api.add_pull(44, "chore/sqlglot-30.23.0.1-c", "4" * 40)
    world.api.edits[44] = ["a-human"]
    world.api.add_pull(43, "chore/sqlglot-30.23.0.1-b", "3" * 40, title="chore: my own title")
    world.prepare()
    result = world.publish()
    assert result["outcome"] == "created"
    touched = {path for _, path, _ in world.api.mutations}
    assert not [path for path in touched if re.search(r"/(41|42|43)(/|$)", path)]
    assert all(world.api.pull(number)["state"] == "open" for number in (41, 42, 43))


def test_a_pull_request_that_lost_its_marker_is_not_automation(world: World) -> None:
    world.deliver(NEW, 2)
    world.deliver(NEWER, 3)
    world.api.add_pull(41, f"chore/sqlglot-{NEW}", "1" * 40, body="edited by hand")
    world.prepare()
    world.publish()
    assert world.api.pull(41)["state"] == "open"


def test_a_pair_whose_pull_request_was_closed_unmerged_is_never_reproposed(world: World) -> None:
    delivered = world.deliver(NEW, 2)
    world.api.add_pull(41, f"chore/sqlglot-{NEW}", "1" * 40, state="closed", digest=delivered["sha256"])
    world.prepare()
    result = world.publish()
    assert result["outcome"] == "closed-unmerged"
    assert not world.api.mutations and world.remote_branches() == ["develop"]


def test_an_explicit_retry_proposes_a_closed_pair_again_on_a_fresh_branch(world: World) -> None:
    delivered = world.deliver(NEW, 2)
    world.api.add_pull(41, f"chore/sqlglot-{NEW}", "1" * 40, state="closed", digest=delivered["sha256"])
    world.prepare()
    result = world.publish(retry=True)
    assert result["outcome"] == "created"
    assert f"chore/sqlglot-{NEW}-retry1" in world.remote_branches()
    assert world.api.pull(41)["state"] == "closed"
    opened = [pull for pull in world.api.pulls if pull["state"] == "open"]
    assert [pull["head"]["ref"] for pull in opened] == [f"chore/sqlglot-{NEW}-retry1"]


@pytest.mark.parametrize("retry", [False, True])
def test_a_reverted_adoption_is_never_reproposed_even_on_retry(world: World, retry: bool) -> None:
    delivered = world.deliver(NEW, 2)
    world.api.add_pull(41, f"chore/sqlglot-{NEW}", "1" * 40, state="closed", merged=True, digest=delivered["sha256"])
    world.prepare()
    assert world.publish(retry=retry)["outcome"] == "already-merged"
    assert not world.api.mutations


def test_a_foreign_open_pull_request_on_the_target_branch_blocks_publication(world: World) -> None:
    world.deliver(NEW, 2)
    world.api.add_pull(41, f"chore/sqlglot-{NEW}", "1" * 40, author="a-human")
    world.prepare()
    assert world.publish(retry=True)["outcome"] == "occupied"
    assert not world.api.mutations


def test_a_branch_that_exists_without_a_pull_request_and_is_not_our_adoption_is_refused(world: World) -> None:
    world.deliver(NEW, 2)
    world.prepare()
    sh(world.clone, "git", "checkout", "-q", "-b", "scratch", "develop")
    (world.clone / "note.txt").write_text("human work\n")
    sh(world.clone, "git", "add", "note.txt")
    sh(world.clone, "git", "commit", "-m", "human work")
    sh(world.clone, "git", "push", "origin", f"scratch:refs/heads/chore/sqlglot-{NEW}")
    with pytest.raises(DeliveryError, match="not a clean adoption"):
        world.publish()
    assert not world.api.mutations


def test_a_prepared_bundle_that_touches_other_paths_is_refused_before_any_mutation(world: World) -> None:
    world.deliver(NEW, 2)
    prepared = world.prepare()
    extra = world.clone / "scripts" / "evil.py"
    extra.write_text("print('x')\n")
    amend_bundle(world, prepared, extra)
    with pytest.raises(DeliveryError, match="not publishable"):
        world.publish()
    assert not world.api.mutations and world.remote_branches() == ["develop"]


def test_a_marker_that_disagrees_with_the_plan_is_refused(world: World) -> None:
    world.deliver(NEW, 2)
    world.prepare()
    path = world.tmp / "prepared" / delivery.PULL_REQUEST_FILE
    pull = json.loads(path.read_text(encoding="utf-8"))
    pull["body"] = pull["body"].replace(FORK_SHA, "c" * 40)
    path.write_text(json.dumps(pull))
    with pytest.raises(DeliveryError, match="marker"):
        world.publish()
    assert not world.api.mutations


def test_dry_run_prints_the_actions_and_performs_no_hosted_mutation(world: World) -> None:
    world.deliver(NEW, 2)
    world.deliver(NEWER, 3)
    world.api.add_pull(41, f"chore/sqlglot-{NEW}", "1" * 40)
    world.prepare()
    result = world.publish(dry_run=True)
    assert [action["do"] for action in result["actions"]] == ["push", "create-pull-request", "close-pull-request"]
    assert not world.api.mutations
    assert world.remote_branches() == ["develop"]


def test_the_kill_switch_stops_everything_before_any_hosted_read(world: World) -> None:
    world.deliver(NEW, 2)
    world.prepare()
    world.api.calls.clear()
    for environ in ({}, {"SQLGLOT_DELIVERY_ENABLED": "false"}, {"SQLGLOT_DELIVERY_ENABLED": "TRUE"}):
        assert world.publish(environ=environ)["outcome"] == "disabled"
        assert delivery.arm(world.api, world.config, world.clone, repo=CONSUMER, login=APP, environ=environ) == [
            {"outcome": "disabled"}
        ]
    assert not world.api.calls and world.remote_branches() == ["develop"]


def test_publishing_is_restricted_to_the_consumer_repository(world: World) -> None:
    world.deliver(NEW, 2)
    world.prepare()
    with pytest.raises(DeliveryError, match="restricted"):
        delivery.publish(
            world.api,
            world.config,
            world.tmp / "prepared",
            delivery.PublicationTarget(world.clone, "attacker/BenchBox", APP),
            binding="",
            expected_plan="",
            environ=ENABLED,
        )


class FakeRunner:
    def __init__(self, codes: Mapping[str, int] | None = None, stdout: str = "") -> None:
        self.codes = dict(codes or {})
        self.stdout = stdout
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self, args: Sequence[str], cwd: Path | None = None, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        assert cwd is not None
        script = Path(args[1]).name
        self.calls.append(
            {
                "script": script,
                "args": list(args[2:]),
                "head": sh(cwd, "git", "rev-parse", "HEAD"),
                "upstream": sh(cwd, "git", "rev-parse", "--abbrev-ref", "@{u}"),
                "dirty": sh(cwd, "git", "status", "--porcelain"),
                "env": dict(env or {}),
            }
        )
        return subprocess.CompletedProcess(list(args), self.codes.get(script, 0), self.stdout, "refused")


@pytest.fixture
def published(world: World) -> World:
    world.deliver(NEW, 2)
    world.prepare()
    world.publish()
    world.api.mutations.clear()
    return world


def arm(world: World, runner: FakeRunner, **options: Any) -> list[dict[str, Any]]:
    options.setdefault("environ", ENABLED)
    return delivery.arm(
        world.api, world.config, world.clone, repo=CONSUMER, login=APP, token="app-token", runner=runner, **options
    )


def test_arm_uses_the_repository_arming_rules_on_the_exact_head(published: World) -> None:
    runner = FakeRunner()
    pull = published.api.pulls[0]
    outcome = arm(published, runner)
    assert outcome == [{"pullRequest": pull["number"], "head": pull["head"]["sha"], "outcome": "armed"}]
    assert [call["script"] for call in runner.calls] == ["trunk_revert.py", "pr_arm.py"]
    gate, arming = runner.calls
    assert gate["args"][:3] == ["arm-gate", "--pr", str(pull["number"])]
    assert arming["args"] == ["--pr", str(pull["number"]), "--head", pull["head"]["sha"], "--repo", CONSUMER]
    assert arming["head"] == pull["head"]["sha"] and arming["dirty"] == ""
    assert arming["upstream"].startswith("origin/chore/sqlglot-")
    assert arming["env"] == {"GH_TOKEN": "app-token"}
    assert not published.api.mutations


def test_an_already_mergeable_pull_request_merged_by_arming_is_reported_as_merged(published: World) -> None:
    runner = FakeRunner(stdout="pr-arm: outcome: merged: PR #7 was already mergeable and merged at head abc\n")
    pull = published.api.pulls[0]
    outcome = arm(published, runner)
    assert outcome == [{"pullRequest": pull["number"], "head": pull["head"]["sha"], "outcome": "merged"}]


@pytest.mark.parametrize("failing", ["trunk_revert.py", "pr_arm.py"])
def test_a_refused_arming_is_reported_not_forced(published: World, failing: str) -> None:
    runner = FakeRunner({failing: 2})
    assert arm(published, runner)[0]["outcome"] == "not-armed"
    assert [call["script"] for call in runner.calls] == (
        ["trunk_revert.py"] if failing == "trunk_revert.py" else ["trunk_revert.py", "pr_arm.py"]
    )


@pytest.mark.parametrize(
    "history",
    [
        [{"event": "labeled", "label": {"name": "no-auto-merge"}, "actor": {"login": "a-human"}}],
        [
            {"event": "labeled", "label": {"name": "no-auto-merge"}, "actor": {"login": "a-human"}},
            {"event": "unlabeled", "label": {"name": "no-auto-merge"}, "actor": {"login": "a-human"}},
        ],
        [{"event": "auto_merge_disabled", "actor": {"login": "a-human"}}],
        [
            {"event": "auto_merge_disabled", "actor": {"login": "github-actions[bot]"}},
            {"event": "auto_merge_enabled", "actor": {"login": APP}},
            {"event": "auto_merge_disabled", "actor": {"login": "a-human"}},
        ],
        [{"event": "auto_merge_disabled", "actor": None}],
    ],
)
def test_a_human_disarm_or_hold_is_never_rearmed(published: World, history: list[dict[str, Any]]) -> None:
    published.api.timeline[published.api.pulls[0]["number"]] = history
    runner = FakeRunner()
    assert arm(published, runner)[0]["outcome"] == "not-armed"
    assert not runner.calls


def adoption_translating(world: World, *changes: delivery.TranslationChange) -> dict[str, Any]:
    world.deliver(NEW, 2)
    world.reporter = lambda root, base, head: list(changes)
    world.prepare()
    world.publish()
    return world.api.pulls[0]


def test_a_changed_translation_ci_never_executes_is_held_and_named_until_the_owner_clears_it(world: World) -> None:
    pull = adoption_translating(
        world,
        translation_change("bigquery", "tpchavoc", "18_v10"),
        translation_change("duckdb", "clickbench", "2"),
        translation_change("duckdb", "tpch", "1"),
    )
    section = pull["body"].split(delivery.EVIDENCE_HEADING)[1].split(delivery.TRANSLATION_HEADING)[0]
    assert "- `tpchavoc` on `bigquery`: `18_v10`" in section and "- `clickbench` on `duckdb`: `2`" in section
    assert "tpch` on" not in section
    world.api.mutations.clear()
    runner = FakeRunner()
    assert arm(world, runner, dry_run=True)[0]["outcome"] == "not-armed" and not world.api.mutations
    assert arm(world, runner)[0]["outcome"] == "not-armed"
    assert world.api.mutations == [
        ("POST", f"repos/{CONSUMER}/issues/{pull['number']}/labels", {"labels": [delivery.HOLD_LABEL]})
    ]

    pull["labels"] = []
    world.api.timeline[pull["number"]].append(
        {"event": "unlabeled", "label": {"name": delivery.HOLD_LABEL}, "actor": {"login": "owner"}}
    )
    world.api.mutations.clear()
    assert arm(world, runner)[0]["outcome"] == "not-armed"
    assert not world.api.mutations and not pull["labels"] and not runner.calls


@pytest.mark.parametrize(
    "platforms",
    [(), ("sqlite", "duckdb", "datafusion", "postgresql,timescaledb")],
)
def test_an_adoption_changing_only_sql_ci_executes_still_arms(world: World, platforms: tuple[str, ...]) -> None:
    pull = adoption_translating(world, *(translation_change(platform, "tpch", "1") for platform in platforms))
    world.api.mutations.clear()
    assert delivery.EVIDENCE_HEADING not in pull["body"]
    assert arm(world, FakeRunner())[0]["outcome"] == "armed"
    assert not world.api.mutations


def test_every_benchmark_the_execution_gate_runs_is_named_as_the_translation_report_names_it() -> None:
    assert set(delivery.DEFAULT_BENCHMARKS) <= set(list_benchmark_ids())


def test_the_hold_label_blocks_arming(published: World) -> None:
    published.api.pulls[0]["labels"] = [{"name": "no-auto-merge"}]
    runner = FakeRunner()
    assert arm(published, runner)[0]["outcome"] == "not-armed" and not runner.calls


def test_only_the_documented_trunk_red_disarm_is_rearmed(published: World) -> None:
    number = published.api.pulls[0]["number"]
    published.api.timeline[number] = [
        {"event": "auto_merge_enabled", "actor": {"login": APP}},
        {"event": "auto_merge_disabled", "actor": {"login": "github-actions[bot]"}},
    ]
    runner = FakeRunner()
    assert arm(published, runner)[0]["outcome"] == "armed"
    assert [call["script"] for call in runner.calls] == ["trunk_revert.py", "pr_arm.py"]


def test_an_already_armed_pull_request_is_left_alone(published: World) -> None:
    published.api.pulls[0]["auto_merge"] = {"merge_method": "squash"}
    runner = FakeRunner()
    assert arm(published, runner)[0]["outcome"] == "not-armed" and not runner.calls


@pytest.mark.parametrize("replace", [False, True])
def test_a_commit_pushed_by_a_human_carrying_the_bot_email_is_never_armed(published: World, replace: bool) -> None:
    published.api.forge_push(published.api.pulls[0]["number"], replace=replace)
    runner = FakeRunner()
    assert arm(published, runner) == []
    assert not runner.calls


def test_a_pull_request_body_edited_by_a_person_is_never_armed(published: World) -> None:
    published.api.edits[published.api.pulls[0]["number"]] = ["a-human"]
    runner = FakeRunner()
    assert arm(published, runner) == []
    assert not runner.calls


def test_a_body_edit_by_the_app_alone_does_not_block_arming(published: World) -> None:
    published.api.edits[published.api.pulls[0]["number"]] = ["benchbox-sqlglot-delivery"]
    assert arm(published, FakeRunner())[0]["outcome"] == "armed"


def test_a_suppressed_pair_is_never_armed(published: World) -> None:
    marker = delivery.parse_marker(published.api.pulls[0]["body"])
    published.use_config(suppressed=[{"version": marker["version"], "sha256": marker["sha256"], "reason": "reverted"}])
    runner = FakeRunner()
    assert arm(published, runner)[0]["outcome"] == "not-armed" and not runner.calls


@pytest.mark.parametrize("unreadable", ["error", "anonymous-editor"])
def test_an_unreadable_or_anonymous_edit_history_refuses(published: World, unreadable: str) -> None:
    number = published.api.pulls[0]["number"]
    if unreadable == "error":
        published.api.edits_unreadable = True
        runner = FakeRunner()
        with pytest.raises(DeliveryError, match="cannot be read"):
            arm(published, runner)
    else:
        published.api.edits[number] = [None]
        runner = FakeRunner()
        assert arm(published, runner) == []
    assert not runner.calls


def test_arm_dry_run_runs_no_arming_command(published: World) -> None:
    runner = FakeRunner()
    assert arm(published, runner, dry_run=True)[0]["outcome"] == "would-arm"
    assert not runner.calls


def test_a_head_that_moved_after_publication_is_not_armed(published: World) -> None:
    published.api.pulls[0]["head"]["sha"] = "9" * 40
    runner = FakeRunner()
    assert arm(published, runner) == []
    assert not runner.calls


def test_a_head_forged_between_listing_and_arming_is_not_armed(published: World) -> None:
    number = published.api.pulls[0]["number"]
    published.api.on_read[number] = [lambda pull: published.api.forge_push(number)]
    runner = FakeRunner()
    outcome = arm(published, runner)
    assert outcome[0]["outcome"] == "not-armed" and "no longer points" in outcome[0]["reason"]
    assert not runner.calls


def test_a_head_forged_after_the_trunk_gate_is_not_armed(published: World) -> None:
    number = published.api.pulls[0]["number"]
    published.api.on_read[number] = [None, lambda pull: published.api.forge_push(number)]
    runner = FakeRunner()
    assert arm(published, runner)[0]["outcome"] == "not-armed"
    assert [call["script"] for call in runner.calls] == ["trunk_revert.py"]


def test_arming_leaves_no_worktree_behind(published: World) -> None:
    arm(published, FakeRunner())
    assert sh(published.clone, "git", "worktree", "list").count("\n") == 0
    assert "sqlglot-delivery-arm" not in sh(published.clone, "git", "branch", "--list")


def test_the_cli_plan_exits_nonzero_for_a_producer_exception(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    world.deliver(NEW, 2)
    world.deliver(NEW, 3, wheel=world.build(NEW, dirty=True))
    code = delivery.main(
        ["--config", str(REAL_CONFIG), "plan", "--root", str(world.clone), "--out-dir", str(world.tmp / "plan")],
        api=world.api,
    )
    assert code == delivery.EXIT_EXCEPTION
    assert "Producer exception" in capsys.readouterr().err


def test_the_cli_reports_a_refusal_as_a_failure(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    world.deliver(NEW, 2, tamper=mutate(("kind",), "other"))
    code = delivery.main(
        ["--config", str(REAL_CONFIG), "plan", "--root", str(world.clone), "--out-dir", str(world.tmp / "plan")],
        api=world.api,
    )
    assert code == 1
    assert "kind" in capsys.readouterr().err


EGRESS = b"gh: HTTP 503: Egress is over the account limit. (https://api.github.com/x)"


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def scripted_download(
    monkeypatch: pytest.MonkeyPatch, replies: list[tuple[int, bytes, bytes]]
) -> tuple[delivery.GhApi, FakeClock, list[list[str]]]:
    clock = FakeClock()
    calls: list[list[str]] = []
    queue = list(replies)

    def run(command: list[str], payload: str | None) -> tuple[int, bytes, str]:
        calls.append(command)
        code, stdout, stderr = queue.pop(0) if len(queue) > 1 else queue[0]
        return code, stdout, stderr.decode()

    def budget() -> delivery.gh_transient.Budget:
        return delivery.gh_transient.Budget(90.0, clock=clock, sleep=clock.sleep)

    return delivery.GhApi(budget, run), clock, calls


def test_an_artifact_download_that_hits_the_egress_limit_recovers_after_the_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api, clock, calls = scripted_download(monkeypatch, [(1, b"", EGRESS), (0, b"zip-bytes", b"")])
    assert api.download("repos/o/r/actions/artifacts/7/zip") == b"zip-bytes"
    assert len(calls) == 2 and clock.sleeps == [5.0]


def test_an_artifact_download_that_stays_transient_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    api, clock, calls = scripted_download(monkeypatch, [(1, b"", EGRESS)])
    with pytest.raises(DeliveryError, match="did not clear after 4 attempt"):
        api.download("repos/o/r/actions/artifacts/7/zip")
    assert len(calls) == 4 and clock.sleeps == [5.0, 15.0, 45.0]


def test_an_artifact_download_with_a_permanent_failure_is_refused_without_a_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api, clock, calls = scripted_download(monkeypatch, [(1, b"", b"gh: HTTP 404: Not Found")])
    with pytest.raises(DeliveryError, match="HTTP 404"):
        api.download("repos/o/r/actions/artifacts/7/zip")
    assert len(calls) == 1 and clock.sleeps == []


def test_a_rate_limited_download_waits_for_the_reset_reported_by_gh(monkeypatch: pytest.MonkeyPatch) -> None:
    api, clock, calls = scripted_download(
        monkeypatch,
        [
            (1, b"", b"gh: API rate limit exceeded for installation"),
            (0, b'{"resources": {"core": {"remaining": 0, "reset": 1030}}}', b""),
            (0, b"zip-bytes", b""),
        ],
    )
    api.new_budget = lambda: delivery.gh_transient.Budget(90.0, clock=clock, sleep=clock.sleep, wall=lambda: 1000.0)
    assert api.download("repos/o/r/actions/artifacts/7/zip") == b"zip-bytes"
    assert calls[1] == ["gh", "api", "rate_limit"]
    assert clock.sleeps == [31.0]


BAD_GATEWAY = b"gh: Server Error (HTTP 502)"


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [("GET", "repos/o/r/pulls", None), ("POST", "graphql", {"query": delivery.EDIT_HISTORY_QUERY})],
)
def test_a_read_only_request_survives_one_bad_gateway(
    monkeypatch: pytest.MonkeyPatch, method: str, path: str, body: dict | None
) -> None:
    api, clock, calls = scripted_download(monkeypatch, [(1, b"", BAD_GATEWAY), (0, b'{"ok": 1}', b"")])
    assert api.request(method, path, body=body) == {"ok": 1}
    assert len(calls) == 2 and clock.sleeps == [5.0]


def test_a_read_that_keeps_failing_gives_up_after_four_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    api, _, calls = scripted_download(monkeypatch, [(1, b"", BAD_GATEWAY)])
    with pytest.raises(DeliveryError, match="HTTP 502"):
        api.request("GET", "repos/o/r/pulls")
    assert len(calls) == 4


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "repos/o/r/pulls", {"title": "t"}),
        ("PATCH", "repos/o/r/pulls/1", {"state": "closed"}),
        ("POST", "graphql", {"query": "mutation{x}"}),
    ],
)
def test_a_write_is_never_retried(monkeypatch: pytest.MonkeyPatch, method: str, path: str, body: dict) -> None:
    api, clock, calls = scripted_download(monkeypatch, [(1, b"", BAD_GATEWAY), (0, b"{}", b"")])
    with pytest.raises(DeliveryError, match="HTTP 502"):
        api.request(method, path, body=body)
    assert len(calls) == 1 and clock.sleeps == []


@pytest.mark.parametrize(
    "stderr",
    [
        b"gh: Not Found (HTTP 404)",
        b"gh: API rate limit exceeded (HTTP 403)",
        b"gh: You have exceeded a secondary rate limit (HTTP 429)",
    ],
)
def test_a_read_answered_with_a_4xx_is_not_retried(monkeypatch: pytest.MonkeyPatch, stderr: bytes) -> None:
    api, clock, calls = scripted_download(monkeypatch, [(1, b"", stderr), (0, b"{}", b"")])
    with pytest.raises(DeliveryError, match="HTTP 4"):
        api.request("GET", "repos/o/r/pulls")
    assert len(calls) == 1 and clock.sleeps == []
