from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.fast]

WORKFLOW = Path(__file__).resolve().parents[3] / ".github" / "workflows" / "validate-submission.yml"


def _validate_step() -> dict:
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    steps = data["jobs"]["validate"]["steps"]
    for step in steps:
        if step.get("id") == "validate":
            return step
    raise AssertionError("validate-submission.yml has no step with id: validate")


def test_every_submission_requires_a_manifest_with_no_waiver() -> None:
    run = _validate_step()["run"]

    assert "scripts/validate_submission.py --require-manifest" in run
    assert "publication/validator_parity.py" in run
    assert run.count("--require-manifest") == 2
    assert "REQUIRE_MANIFEST" not in run
    assert "--allow-partial-validation" not in run
