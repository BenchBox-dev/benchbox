from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
    pytest.mark.skipif(
        sys.platform == "win32" or shutil.which("git") is None or shutil.which("jq") is None,
        reason="the intake step is a POSIX shell script that runs under git and jq",
    ),
]

WORKFLOW = Path(__file__).resolve().parents[3] / ".github" / "workflows" / "verify-seed-intake.yml"
RUN_ID = "777"
GH_STUB = """#!/usr/bin/env bash
case "$*" in
  *workflows/seed-corpus.yml/runs*)
    echo '[{"workflow_runs":[{"id":777,"run_number":5,"event":"schedule"}]}]' ;;
  *runs/777/attempts/*/jobs*)
    if [ "$RECUT_JOB" = yes ]; then
      echo '[{"jobs":[{"name":"Open PR with seed corpus bundles","conclusion":"success"},{"name":"seed / tpch","conclusion":"success","steps":[{"name":"Fetch the recut source cell artifacts","conclusion":"success"},{"name":"Re-publish the recut cell status","conclusion":"success"}]}]}]'
    else
      echo '[{"jobs":[{"name":"Open PR with seed corpus bundles","conclusion":"success"},{"name":"seed / tpch","conclusion":"success","steps":[{"name":"Run benchmark","conclusion":"success"},{"name":"Upload cell status","conclusion":"success"}]}]}]'
    fi ;;
  *--jq*.status*) echo completed ;;
  *runs/777) printf '{"status":"completed","head_sha":"%s","head_branch":"develop","event":"schedule","path":".github/workflows/seed-corpus.yml","head_repository":{"full_name":"o/r"},"run_attempt":1}' "$PRODUCER_SHA" ;;
  *runs/777/artifacts*)
    echo '[{"artifacts":[{"id":1,"name":"seed-status--seed--tpch","expired":false,"digest":"sha256:0000000000000000000000000000000000000000000000000000000000000000"}]}]' ;;
  *artifacts/1/zip*) echo "reached-download" >&2; exit 97 ;;
esac
"""


def _step_script(step_name_prefix: str, job: str = "verify") -> str:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    for step in workflow["jobs"][job]["steps"]:
        if step.get("name", "").startswith(step_name_prefix):
            return step["run"]
    raise AssertionError(step_name_prefix)


def _bash(script: str, directory: Path, **kwargs):
    path = directory / "step.sh"
    path.write_text("#!/usr/bin/env bash\n" + script, encoding="utf-8")
    path.chmod(0o755)
    return subprocess.run([str(path)], capture_output=True, encoding="utf-8", check=False, **kwargs)


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.test",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.test",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    return subprocess.run(
        ["git", *args], cwd=repo, env=env, check=True, capture_output=True, encoding="utf-8"
    ).stdout.strip()


def _commit(repo: Path, message: str, name: str) -> str:
    (repo / name).write_text(name, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _run_step(
    tmp_path: Path, *, branch: str, head_message: str, topology: str = "linear", recut: bool = False
) -> subprocess.CompletedProcess:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "develop")
    _git(repo, "remote", "add", "origin", str(repo))
    producer = _commit(repo, "producer", "a")
    if topology == "unrelated-base":
        _git(repo, "checkout", "--orphan", "other")
        base = _commit(repo, "other base", "b")
        _git(repo, "checkout", "develop")
    else:
        base = producer
    _git(repo, "checkout", "-b", "candidate", producer)
    if topology == "two-parent":
        _git(repo, "checkout", "-b", "side", producer)
        _commit(repo, "side", "s")
        _git(repo, "checkout", "candidate")
        _git(repo, "merge", "--no-ff", "-m", head_message, "side")
        head = _git(repo, "rev-parse", "HEAD")
    else:
        head = _commit(repo, head_message, "c")
    _git(repo, "update-ref", "refs/pull/9/head", head)
    _git(repo, "checkout", "--detach", base)
    _git(repo, "update-ref", "refs/heads/develop", producer)
    gh = tmp_path / "bin" / "gh"
    gh.parent.mkdir()
    gh.write_text(GH_STUB, encoding="utf-8")
    gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
    env = {
        **os.environ,
        "PATH": f"{gh.parent}{os.pathsep}{os.environ['PATH']}",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "HEAD_SHA": head,
        "BASE_SHA": base,
        "PR_NUMBER": "9",
        "PR_BRANCH": branch,
        "GITHUB_REPOSITORY": "o/r",
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(tmp_path / "out"),
        "PRODUCER_SHA": producer,
        "RECUT_JOB": "yes" if recut else "no",
    }
    return _bash(_step_script("Resolve the seed-corpus producer run"), tmp_path, cwd=repo, env=env)


GOOD_BRANCH = "chore/seed-corpus-20260101-5"
GOOD_TRAILERS = "seed\n\nSeed-Run: 777\nSeed-Attempt: 1\n"


def test_recut_cannot_omit_original_measurement_run(tmp_path: Path) -> None:
    process = _run_step(tmp_path, branch=GOOD_BRANCH, head_message=GOOD_TRAILERS, recut=True)
    assert process.returncode == 1
    assert "expected one original measurement run for the re-cut" in process.stderr
    assert "reached-download" not in process.stderr


def test_direct_run_cannot_claim_a_recut_by_trailer(tmp_path: Path) -> None:
    process = _run_step(tmp_path, branch=GOOD_BRANCH, head_message=GOOD_TRAILERS + "Seed-Source-Run: 123\n")
    assert process.returncode == 1
    assert "a measurement run must not have a Seed-Source-Run trailer" in process.stderr
    assert "reached-download" not in process.stderr


@pytest.mark.parametrize("missing", ["Run benchmark", "seed-status--seed--tpch"])
def test_missing_mode_or_benchmark_scope_prevents_download(tmp_path: Path, monkeypatch, missing: str) -> None:
    monkeypatch.setitem(globals(), "GH_STUB", GH_STUB.replace(missing, "unknown"))
    process = _run_step(tmp_path, branch=GOOD_BRANCH, head_message=GOOD_TRAILERS)
    assert process.returncode == 1
    assert "reached-download" not in process.stderr


@pytest.mark.parametrize("uploaded", [True, False])
def test_setup_failure_requires_its_status_before_download(tmp_path: Path, monkeypatch, uploaded: bool) -> None:
    job = '{"name":"other / cell","steps":[{"name":"Run benchmark","conclusion":"skipped"},{"name":"Upload cell status","conclusion":"success"}]}'
    stub = GH_STUB.replace('"jobs":[', '"jobs":[' + job + ",")
    if uploaded:
        extra = '{"id":2,"name":"seed-status--other--cell","expired":false,"digest":"sha256:' + "0" * 64 + '"}'
        stub = stub.replace('"artifacts":[', '"artifacts":[' + extra + ",").replace(
            "artifacts/1/zip", "artifacts/*/zip"
        )
    monkeypatch.setitem(globals(), "GH_STUB", stub)
    process = _run_step(tmp_path, branch=GOOD_BRANCH, head_message=GOOD_TRAILERS)
    if uploaded:
        assert "reached-download" in process.stderr
    else:
        assert "do not match the status jobs" in process.stderr
        assert "reached-download" not in process.stderr


def test_failed_status_upload_cannot_hide_a_measured_cell(tmp_path: Path, monkeypatch) -> None:
    extra = '{"name":"other / cell","steps":[{"name":"Run benchmark","conclusion":"success"},{"name":"Upload cell status","conclusion":"failure"}]}'
    monkeypatch.setitem(globals(), "GH_STUB", GH_STUB.replace('"jobs":[', '"jobs":[' + extra + ","))
    process = _run_step(tmp_path, branch=GOOD_BRANCH, head_message=GOOD_TRAILERS)
    assert process.returncode == 1
    assert "do not match the status jobs" in process.stderr
    assert "reached-download" not in process.stderr


def test_a_valid_head_passes_every_check_up_to_artifact_download(tmp_path: Path) -> None:
    process = _run_step(tmp_path, branch=GOOD_BRANCH, head_message=GOOD_TRAILERS)

    assert "::error::" not in process.stderr
    assert process.returncode == 97
    assert "reached-download" in process.stderr


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"branch": "chore/seed-corpus-2026-5"}, "branch name: observed 'chore/seed-corpus-2026-5'"),
        ({"branch": GOOD_BRANCH, "topology": "two-parent"}, "single-parent"),
        ({"branch": GOOD_BRANCH, "topology": "unrelated-base"}, "merge-base of head and base"),
        ({"branch": GOOD_BRANCH, "head_message": "seed\n\nSeed-Attempt: 1\n"}, "Seed-Run trailer must equal"),
        (
            {"branch": GOOD_BRANCH, "head_message": "seed\n\nSeed-Run: 778\nSeed-Attempt: 1\n"},
            "Seed-Run trailer must equal the producer run id: observed '778', expected '777'",
        ),
        (
            {"branch": GOOD_BRANCH, "head_message": "seed\n\nSeed-Run: 777\nSeed-Attempt: 2\n"},
            "Seed-Attempt trailer must equal the producer run attempt: observed '2', expected '1'",
        ),
    ],
)
def test_each_refusal_names_its_failed_condition(tmp_path: Path, kwargs: dict[str, str], reason: str) -> None:
    kwargs.setdefault("head_message", GOOD_TRAILERS)
    process = _run_step(tmp_path, **kwargs)

    assert process.returncode == 1
    errors = [line for line in process.stderr.splitlines() if line.startswith("::error::")]
    assert len(errors) == 1
    assert reason in errors[0]


def test_the_validator_checkout_refusal_reports_both_shas(tmp_path: Path) -> None:
    script = _step_script("Compare the candidate")
    head = script.split("uv run", 1)[0]
    result = _bash(head, tmp_path, env={**os.environ, "BASE_SHA": "0" * 40}, cwd=WORKFLOW.parents[2])

    assert result.returncode == 1
    assert "::error::validator checkout must equal the base SHA: observed '" in result.stderr


def test_the_receipt_size_refusal_reports_the_observed_size(tmp_path: Path) -> None:
    script = _step_script("Preserve the exact-head receipt", job="record").split("\n{\n", 1)[0]
    receipt = tmp_path / "receipt" / "seed-receipt.json"
    receipt.parent.mkdir()
    receipt.write_text("x" * 62000, encoding="utf-8")
    result = _bash(script, tmp_path, env={**os.environ, "RUNNER_TEMP": str(tmp_path)})

    assert result.returncode == 1
    assert "::error::receipt size: observed 62000 bytes, expected fewer than 62000" in result.stderr


def test_no_bare_test_commands_remain_in_the_workflow() -> None:
    lines = WORKFLOW.read_text(encoding="utf-8").splitlines()

    assert [line for line in lines if line.strip().startswith("test ")] == []


def test_observed_values_cannot_inject_workflow_commands(tmp_path: Path) -> None:
    script = _step_script("Resolve the seed-corpus producer run")
    helpers = script[: script.index("[[ ")]
    hostile = "x%0A::set-output name=a::b\r\n::warning::injected"
    result = _bash(helpers + f"refuse '{hostile}'\n", tmp_path)

    assert result.returncode == 1
    assert result.stderr == "::error::x%250A::set-output name=a::b%0D%0A::warning::injected\n"
