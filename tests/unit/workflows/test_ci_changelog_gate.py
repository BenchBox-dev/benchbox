from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
STEP_NAME = "Check changelog fragments"


def _steps() -> list[dict[str, Any]]:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return workflow["jobs"]["ci-paths"]["steps"]


def _step() -> dict[str, Any]:
    matches = [step for step in _steps() if step.get("name") == STEP_NAME]
    assert len(matches) == 1
    return matches[0]


def test_changelog_step_runs_after_classification_and_before_flag_step() -> None:
    names = [step.get("name") for step in _steps()]
    assert names.index("Classify changed paths") < names.index(STEP_NAME)


def test_changelog_step_validates_fragments_and_guards_unreleased() -> None:
    run = _step()["run"]
    assert "--require-empty-unreleased" in run
    assert "--title" not in run


def test_changelog_gate_runs_the_base_commit_copy_of_its_own_code() -> None:
    run = _step()["run"]
    assert 'git show "$EVENT_BASE_SHA:scripts/changelog_fragments.py"' in run
    assert '"$trusted/scripts/changelog_fragments.py"' in run
    assert "python scripts/changelog_fragments.py" not in run
    assert "cp scripts/changelog_fragments.py" not in run


def test_changelog_step_is_not_conditional() -> None:
    assert "if" not in _step()


def test_entry_rule_lists_changed_paths_against_the_merge_base_without_rename_detection() -> None:
    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "pr-hold.yml").read_text(encoding="utf-8"))
    run = workflow["jobs"]["hold"]["steps"][-1]["run"]
    assert '--name-only --no-renames --diff-filter=ACDMRT "$EVENT_BASE_SHA...HEAD"' in run
    assert '--name-only --diff-filter=A "$EVENT_BASE_SHA...HEAD"' in run
