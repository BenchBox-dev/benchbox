from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.fast]

WORKFLOW = Path(__file__).resolve().parents[3] / ".github" / "workflows" / "corpus-extraction-trigger.yml"


def _load() -> dict[str, Any]:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def test_runs_monthly_and_on_demand_only() -> None:
    workflow = _load()
    triggers = workflow.get("on", workflow.get(True))
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    assert len(triggers["schedule"]) == 1
    assert triggers["schedule"][0]["cron"].split()[2:] == ["2", "*", "*"]


def test_reads_develop_and_writes_only_issues() -> None:
    workflow = _load()
    assert workflow["permissions"] == {
        "contents": "read",
        "issues": "write",
        "pull-requests": "read",
        "actions": "read",
        "checks": "read",
    }
    steps = workflow["jobs"]["signals"]["steps"]
    checkout = next(step for step in steps if step.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["ref"] == "develop"
    assert checkout["with"]["persist-credentials"] is False


def test_issue_step_edits_or_creates_one_issue_and_only_when_a_signal_holds() -> None:
    steps = _load()["jobs"]["signals"]["steps"]
    issue = next(step for step in steps if step.get("name") == "Open or update the single trigger issue")
    assert "any_held" in issue["run"]
    assert "gh issue edit" in issue["run"]
    assert "gh issue create" in issue["run"]
    assert "gh issue comment" not in issue["run"]
