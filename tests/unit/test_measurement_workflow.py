from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.fast]

WORKFLOW_PATH = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "measurement.yml"


def test_piped_measurement_steps_fail_when_the_harness_fails() -> None:
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    default_shell = workflow.get("defaults", {}).get("run", {}).get("shell")
    piped = [step for job in workflow["jobs"].values() for step in job["steps"] if "| tee" in step.get("run", "")]

    assert piped
    for step in piped:
        assert step.get("shell", default_shell) == "bash", step["name"]


def test_starrocks_measurement_cells_match_compose_pin_and_check_alive_backends() -> None:
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    triggers = workflow.get("on", workflow.get(True))
    options = set(triggers["workflow_dispatch"]["inputs"]["cell"]["options"])
    assert {"starrocks-tpch-sf1", "starrocks-ssb-sf1"} <= options

    compose_path = WORKFLOW_PATH.parents[2] / "docker" / "starrocks" / "docker-compose.yml"
    compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    assert workflow["env"]["STARROCKS_IMAGE"] == compose["services"]["starrocks"]["image"]

    start_step = next(
        step
        for step in workflow["jobs"]["measure"]["steps"]
        if step.get("name") == "Start StarRocks under the compose memory limit"
    )
    assert "grep -q 'Alive: true'" in start_step["run"]
