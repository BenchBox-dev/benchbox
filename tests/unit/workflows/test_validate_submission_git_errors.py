from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.utilities.posix_shell import run_posix_shell, skip_without_posix_shell

pytestmark = [pytest.mark.unit, pytest.mark.medium]

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "validate-submission.yml"
MISSING_SHA = "0" * 40


def _steps() -> list[dict]:
    return yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))["jobs"]["validate"]["steps"]


def _step_run(*, name: str | None = None, step_id: str | None = None) -> str:
    return next(s for s in _steps() if (name and s.get("name") == name) or (step_id and s.get("id") == step_id))["run"]


def _between(script: str, start: str, end: str) -> str:
    return "set -euo pipefail\n" + script[script.index(start) : script.index(end)]


SCRIPTS = {
    "guard": _step_run(name="Reject validator or workflow changes in a submission PR"),
    "vendor": _step_run(name="Reject non-maintainer vendor/ additions"),
    "discovery": _between(_step_run(step_id="changed"), 'EFFECTIVE_MERGE="${MERGE_SHA:-HEAD}"', 'if [ -z "$CHANGED" ]'),
    "overrides": _between(
        _step_run(name="Check override approvals"), 'EFFECTIVE_MERGE="${MERGE_SHA:-HEAD}"', 'ASSOCIATED=""'
    ),
}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, encoding="utf-8", errors="strict"
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, str]:
    _git(tmp_path, "init", "--quiet")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "user.email", "test@example.invalid")
    readme = tmp_path / "README.md"
    readme.write_text("base\n", encoding="utf-8")
    _git(tmp_path, "add", "README.md")
    _git(tmp_path, "commit", "--quiet", "-m", "base")
    base = _git(tmp_path, "rev-parse", "HEAD")
    readme.write_text("change\n", encoding="utf-8")
    _git(tmp_path, "commit", "--quiet", "-am", "unrelated change")
    return tmp_path, base


def _run(script: str, repo: Path, base_sha: str) -> subprocess.CompletedProcess[str]:
    skip_without_posix_shell()
    env = os.environ.copy()
    env.update({"BASE_SHA": base_sha, "MERGE_SHA": _git(repo, "rev-parse", "HEAD"), "AUTHOR_ASSOCIATION": "NONE"})
    return run_posix_shell(script, cwd=repo, check=False, capture_output=True, text=True, env=env)


@pytest.mark.parametrize("step", sorted(SCRIPTS))
def test_git_error_fails_the_step(step: str, repo: tuple[Path, str]) -> None:
    path, _ = repo
    result = _run(SCRIPTS[step], path, MISSING_SHA)
    assert result.returncode != 0, f"{step} treated a failed git command as an empty change list"


@pytest.mark.parametrize("step", sorted(SCRIPTS))
def test_valid_empty_change_list_passes(step: str, repo: tuple[Path, str]) -> None:
    path, base = repo
    result = _run(SCRIPTS[step], path, base)
    assert result.returncode == 0, result.stderr
