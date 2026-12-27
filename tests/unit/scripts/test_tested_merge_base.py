from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml
from path_filter_decision import git_changed_paths

from scripts.publication import check_tpcdi_digest_acceptance as acceptance
from tests.utilities.posix_shell import run_posix_shell, skip_without_posix_shell

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
ACTION = REPO_ROOT / ".github" / "actions" / "tested-base" / "action.yml"
KEY = "duckdb:sql"
ADAPTER = "benchbox/platforms/athena.py"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        check=True,
        capture_output=True,
        encoding="utf-8",
    ).stdout.strip()


def commit(repo: Path, path: str, text: str) -> str:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    git(repo, "add", path)
    git(repo, "commit", "-qm", path)
    return git(repo, "rev-parse", "HEAD")


def digests(*accepted: str) -> str:
    return json.dumps({"tpcdi_etl": {"accepted_sql_sha256": {KEY: list(accepted)}}})


def merged_pull_request(repo: Path, change: tuple[str, str]) -> tuple[str, str, str]:
    git(repo, "init", "-qb", "develop")
    event_base = commit(repo, acceptance.DATA_PATH, digests("old"))
    git(repo, "checkout", "-qb", "topic")
    head = commit(repo, *change)
    git(repo, "checkout", "-q", "develop")
    tested_base = commit(repo, acceptance.DATA_PATH, digests("old", "other-pull-request"))
    git(repo, "checkout", "-qb", "merge")
    git(repo, "merge", "-q", "--no-ff", "-m", "merge", head)
    return event_base, tested_base, head


def resolve_base(checkout: Path, head: str, tmp_path: Path) -> tuple[int, str]:
    skip_without_posix_shell()
    (step,) = yaml.safe_load(ACTION.read_text(encoding="utf-8"))["runs"]["steps"]
    output = tmp_path / "output"
    output.write_text("", encoding="utf-8")
    result = run_posix_shell(
        step["run"],
        check=False,
        cwd=checkout,
        env={**os.environ, "HEAD_SHA": head, "GITHUB_OUTPUT": str(output)},
        capture_output=True,
        encoding="utf-8",
    )
    return result.returncode, output.read_text(encoding="utf-8").strip().removeprefix("sha=")


def added(repo: Path, base: str, capsys: pytest.CaptureFixture[str]) -> str:
    assert acceptance.main(["--root", str(repo), "--added", base]) == 0
    return capsys.readouterr().out.strip()


def test_a_change_behind_the_tested_base_does_not_inherit_its_digests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    event_base, tested_base, head = merged_pull_request(repo, (ADAPTER, "athena\n"))

    assert resolve_base(repo, head, tmp_path) == (0, tested_base)
    assert added(repo, event_base, capsys) == "true"
    assert added(repo, tested_base, capsys) == "false"
    monkeypatch.chdir(repo)
    assert git_changed_paths(tested_base) == [ADAPTER]


def test_a_digest_the_pull_request_adds_still_selects_evidence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-qb", "develop")
    base = commit(repo, acceptance.DATA_PATH, digests("old"))
    git(repo, "checkout", "-qb", "topic")
    head = commit(repo, acceptance.DATA_PATH, digests("old", "new"))
    git(repo, "checkout", "-q", "develop")
    git(repo, "checkout", "-qb", "merge")
    git(repo, "merge", "-q", "--no-ff", "-m", "merge", head)

    code, tested_base = resolve_base(repo, head, tmp_path)

    assert (code, tested_base) == (0, base)
    assert added(repo, tested_base, capsys) == "true"


def test_a_checkout_that_is_not_the_merge_of_the_pull_request_head_fails(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _, tested_base, head = merged_pull_request(repo, (ADAPTER, "athena\n"))

    assert resolve_base(repo, tested_base, tmp_path) == (1, "")
    git(repo, "checkout", "-q", "topic")
    assert resolve_base(repo, head, tmp_path) == (1, "")


def test_a_checkout_without_the_parent_commits_fails(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _, _, head = merged_pull_request(repo, (ADAPTER, "athena\n"))
    shallow = tmp_path / "shallow"
    git(tmp_path, "clone", "-q", "--depth", "1", "--branch", "merge", repo.as_uri(), str(shallow))

    assert resolve_base(shallow, head, tmp_path) == (1, "")


@pytest.mark.parametrize(
    ("merge_ref", "expected"),
    [("current", "tested"), ("stale", "event"), ("absent", "event")],
)
def test_the_submission_validator_exports_the_base_of_the_merge_it_reads(
    tmp_path: Path, merge_ref: str, expected: str
) -> None:
    skip_without_posix_shell()
    origin = tmp_path / "origin"
    origin.mkdir()
    event_base, tested_base, head = merged_pull_request(origin, (ADAPTER, "athena\n"))
    git(origin, "update-ref", "refs/pull/7/head", head)
    merged = git(origin, "rev-parse", "merge")
    if merge_ref != "absent":
        git(origin, "update-ref", "refs/pull/7/merge", merged if merge_ref == "current" else tested_base)
    checkout = tmp_path / "checkout"
    git(tmp_path, "clone", "-q", "--branch", "develop", origin.as_uri(), str(checkout))
    workflow = yaml.safe_load((WORKFLOWS / "validate-submission.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["validate"]["steps"]
    (shas,) = [step for step in steps if step.get("id") == "shas"]
    exported = tmp_path / "env"
    outputs = tmp_path / "outputs"

    run_posix_shell(
        shas["run"],
        check=True,
        cwd=checkout,
        env={
            **os.environ,
            "BASE_SHA_INPUT": event_base,
            "HEAD_SHA": head,
            "PR_NUMBER": "7",
            "GITHUB_ENV": str(exported),
            "GITHUB_OUTPUT": str(outputs),
        },
        capture_output=True,
        encoding="utf-8",
    )

    base = {"tested": tested_base, "event": event_base}[expected]
    assert f"BASE_SHA={base}" in exported.read_text(encoding="utf-8").splitlines()
    assert f"base_sha={base}" in outputs.read_text(encoding="utf-8").splitlines()
    bases = [step["env"]["BASE_SHA"] for step in steps if "BASE_SHA" in step.get("env", {})]
    assert bases
    assert set(bases) <= {"${{ steps.shas.outputs.base_sha }}", "${{ env.BASE_SHA }}"}


@pytest.mark.parametrize("workflow", ["ci.yml", "gitignore-lint.yml", "pr-hold.yml"])
def test_jobs_on_the_merge_checkout_resolve_the_tested_base_before_using_it(workflow: str) -> None:
    jobs = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))["jobs"]
    for name, job in jobs.items():
        steps = job.get("steps", [])
        users = [index for index, step in enumerate(steps) if "steps.merge-base.outputs.sha" in str(step)]
        if users:
            resolver = [step.get("id") for step in steps].index("merge-base")
            assert steps[resolver]["uses"] == "./.github/actions/tested-base", name
            assert resolver < users[0], name
        if name not in ("reproduce-fast-baseline", "results-data"):
            compared = [step for step in steps if step.get("id") != "comment-policy"]
            assert "pull_request.base.sha" not in str(compared), name
