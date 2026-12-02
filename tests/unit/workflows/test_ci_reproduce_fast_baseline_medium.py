from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

pytestmark = [pytest.mark.unit, pytest.mark.medium]

WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
DETECT = "fast-baseline-changes"
COLLECT = "collect-fast-tier-ids"
REPRODUCE = "reproduce-fast-baseline"
GATED_JOBS = (DETECT, COLLECT, REPRODUCE)


def jobs() -> dict[str, Any]:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]


def steps(job: str) -> list[dict[str, Any]]:
    return jobs()[job]["steps"]


def test_the_attesting_jobs_and_the_aggregate_cannot_fail_open() -> None:
    tooling = jobs()["tooling"]
    assert "continue-on-error" not in tooling
    for step in tooling["steps"]:
        assert "continue-on-error" not in step, step.get("name")
    for name in GATED_JOBS:
        assert "continue-on-error" not in jobs()[name], name
        for step in steps(name):
            assert "continue-on-error" not in step, step.get("name")
            assert "|| true" not in step.get("run", ""), step.get("name")
