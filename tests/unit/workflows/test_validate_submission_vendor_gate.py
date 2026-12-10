from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "validate-submission.yml"

_STEP_NAME = "Reject non-maintainer vendor/ additions"


def _vendor_gate_step() -> dict:
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    for step in workflow["jobs"]["validate"]["steps"]:
        if step.get("name") == _STEP_NAME:
            return step
    raise AssertionError(f"could not find the {_STEP_NAME!r} step in validate-submission.yml")


def test_workflow_targets_develop_submission_prs() -> None:
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    trigger = workflow[True].get("pull_request_target") or workflow[True].get("pull_request")
    assert trigger is not None
    assert trigger["branches"] == ["develop"]
    assert any("results-data/bundles/" in p for p in trigger["paths"])


def test_vendor_gate_step_exists_and_guards_vendor_subtree() -> None:
    step = _vendor_gate_step()
    script = step["run"]
    assert "results-data/bundles/vendor/" in script


def test_vendor_gate_uses_author_association_not_pr_content() -> None:
    step = _vendor_gate_step()
    assert step["env"]["AUTHOR_ASSOCIATION"] == "${{ github.event.pull_request.author_association }}"
    script = step["run"]
    for role in ("OWNER", "MEMBER", "COLLABORATOR"):
        assert role in script


def test_vendor_gate_fails_the_pr() -> None:
    script = _vendor_gate_step()["run"]
    assert "exit 1" in script
    assert "::error::" in script


def test_vendor_gate_has_no_bot_bypass() -> None:
    step = _vendor_gate_step()
    assert set(step["env"]) == {"BASE_SHA", "MERGE_SHA", "AUTHOR_ASSOCIATION"}
    assert "TRUSTED" not in step["run"]
