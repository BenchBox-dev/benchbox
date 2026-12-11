from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from tests.utilities.posix_shell import run_posix_shell, skip_without_posix_shell

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "validate-submission.yml"

_STEP_NAME = "Reject validator or workflow changes in a submission PR"


def _guard_step() -> dict:
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    for step in workflow["jobs"]["validate"]["steps"]:
        if step.get("name") == _STEP_NAME:
            return step
    raise AssertionError(f"could not find the {_STEP_NAME!r} step in validate-submission.yml")


def test_guard_step_has_no_trust_bypass_inputs() -> None:
    step = _guard_step()
    assert not (step.get("env") or {}).keys() - {"BASE_SHA", "MERGE_SHA"}
    assert "TRUSTED" not in step["run"]


def test_guard_step_still_covers_all_six_files() -> None:
    script = _guard_step()["run"]
    for f in [
        "scripts/validate_submission.py",
        "benchbox/validation/bundle.py",
        "benchbox/core/results/query_status.py",
        "benchbox/core/results/schema_policy.py",
        "scripts/generate_corpus_inventory.py",
        ".github/workflows/validate-submission.yml",
    ]:
        assert f in script


def _run_guard_body(*, changed_guard: str):
    script = _guard_step()["run"]
    body = script[script.index('if [ -n "$CHANGED_GUARD" ]; then') :]
    skip_without_posix_shell()
    return run_posix_shell(body, capture_output=True, text=True, env={"CHANGED_GUARD": changed_guard})


@pytest.mark.parametrize(
    "changed_guard",
    [
        "scripts/validate_submission.py",
        ".github/workflows/validate-submission.yml",
        "scripts/a.py\nbenchbox/validation/bundle.py",
    ],
)
def test_submission_touching_guarded_files_is_rejected(changed_guard: str) -> None:
    result = _run_guard_body(changed_guard=changed_guard)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "::error::" in result.stdout
    assert "not allowed" in result.stdout


def test_submission_without_guarded_changes_passes() -> None:
    result = _run_guard_body(changed_guard="")
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("guarded", ["benchbox/core/results/query_status.py", "benchbox/core/results/schema_policy.py"])
def test_guard_covers_shared_validation_policy(guarded: str) -> None:
    assert guarded in _guard_step()["run"]


def test_ci_pull_request_trigger_has_no_branch_or_path_filter() -> None:
    workflow = yaml.safe_load((WORKFLOW_PATH.parent / "ci.yml").read_text(encoding="utf-8"))
    pull_request = workflow.get("on", workflow.get(True))["pull_request"] or {}
    assert "branches" not in pull_request
    assert "paths" not in pull_request
