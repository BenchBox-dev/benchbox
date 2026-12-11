from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).resolve().parents[3]
COMMUNITY_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "validate-submission.yml"


def _submission_validation_run() -> str:
    workflow = yaml.safe_load(COMMUNITY_WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["validate"]["steps"]
    return next(step["run"] for step in steps if step.get("name") == "Validate bundles")


def test_community_validate_submission_is_always_strict() -> None:
    run = _submission_validation_run()

    assert "validate_submission.py --require-manifest --pr-comment" in run
    assert "validator_parity.py" in run and run.rstrip().endswith("--require-manifest")
    assert "--allow-partial-validation" not in run


def test_community_message_string_still_requires_passed() -> None:
    bundle = (REPO_ROOT / "benchbox" / "validation" / "bundle.py").read_text(encoding="utf-8")
    assert "must be 'passed' for public submissions" in bundle
