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
        swallowed = [line for line in step["run"].splitlines() if "| tee" in line and line.rstrip().endswith("|| true")]
        assert swallowed == [], step["name"]


def test_measurement_workflow_exposes_all_clickhouse_sf1_cells() -> None:
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    triggers = workflow.get("on", workflow.get(True))
    inputs = triggers["workflow_dispatch"]["inputs"]
    options = set(inputs["cell"]["options"])
    assert {"clickhouse-tpch-sf1", "clickhouse-ssb-sf1", "clickhouse-tpcds-sf1", "clickhouse-tpch-q21"} <= options
    assert inputs["seed"]["default"] == "42"
    assert inputs["rounds"]["default"] == "9"

    sf1_step = next(
        step
        for step in workflow["jobs"]["measure"]["steps"]
        if step.get("name") == "Run the ClickHouse SF1 tuned-versus-notuning cell"
    )
    assert sf1_step["if"] == "${{ startsWith(inputs.cell, 'clickhouse-') && endsWith(inputs.cell, '-sf1') }}"
    assert '--benchmark "$benchmark"' in sf1_step["run"]
    assert '--rounds "$ROUNDS" --seed "$SEED"' in sf1_step["run"]


def test_starrocks_measurement_cells_match_compose_pin() -> None:
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    triggers = workflow.get("on", workflow.get(True))
    options = set(triggers["workflow_dispatch"]["inputs"]["cell"]["options"])
    assert {"starrocks-tpch-sf1", "starrocks-ssb-sf1"} <= options

    compose_path = WORKFLOW_PATH.parents[2] / "docker" / "starrocks" / "docker-compose.yml"
    compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    assert workflow["env"]["STARROCKS_IMAGE"] == compose["services"]["starrocks"]["image"]
