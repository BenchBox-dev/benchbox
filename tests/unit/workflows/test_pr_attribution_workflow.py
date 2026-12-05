from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.fast]

WORKFLOW_PATH = Path(__file__).resolve().parents[3] / ".github" / "workflows" / "pr-attribution.yml"


def _load() -> dict:
    return yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))


def test_runs_trusted_base_code_on_every_text_head_and_arming_change() -> None:
    on = _load()[True]
    assert set(on) == {"pull_request_target"}
    assert set(on["pull_request_target"]["types"]) == {
        "opened",
        "synchronize",
        "reopened",
        "edited",
        "auto_merge_enabled",
    }


def test_token_can_only_read_contents_and_write_pull_requests() -> None:
    data = _load()
    assert data["permissions"] == {"contents": "read", "pull-requests": "write"}
    assert all("permissions" not in job for job in data["jobs"].values())


def test_checks_out_only_the_base_commit_without_credentials_and_runs_no_pr_code() -> None:
    steps = _load()["jobs"]["attribution"]["steps"]
    checkouts = [step for step in steps if str(step.get("uses", "")).startswith("actions/checkout")]
    assert len(checkouts) == 1
    assert checkouts[0]["with"]["ref"] == "${{ github.event.pull_request.base.sha }}"
    assert checkouts[0]["with"]["persist-credentials"] is False
    runs = [step["run"] for step in steps if "run" in step]
    assert runs == ['python3 scripts/check_pr_attribution.py --disarm "$GITHUB_EVENT_PATH"']
    assert "secrets." not in WORKFLOW_PATH.read_text(encoding="utf-8")
