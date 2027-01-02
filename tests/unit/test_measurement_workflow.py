from __future__ import annotations

import re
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
    assert compose["services"]["starrocks"]["image"] == f"${{STARROCKS_IMAGE:-{workflow['env']['STARROCKS_IMAGE']}}}"


def test_q5_version_comparison_is_pinned_and_takes_no_free_input() -> None:
    from scripts.tuning_evidence.verdict import Q5_PINS

    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    triggers = workflow.get("on", workflow.get(True))
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert "clickhouse-q5-versions" in inputs["cell"]["options"]
    assert set(inputs) == {"cell", "seed", "rounds", "ref"}

    pins = dict(pin.split("=", 1) for pin in workflow["env"]["CLICKHOUSE_Q5_PINS"].split())
    assert list(pins) == ["25.8.33.6", "26.8.46.6", "26.10.30.10"]
    assert pins == Q5_PINS
    assert pins["26.8.46.6"] == workflow["env"]["CLICKHOUSE_IMAGE"].replace(":26.8@", "@")

    steps = {step["name"]: step for step in workflow["jobs"]["measure"]["steps"]}
    run = steps["Run the matched Q5 comparison on the pinned ClickHouse versions"]["run"]
    assert "--queries 5" in run and "--timeout 300" in run and "max_threads" in run
    assert "--expect max_memory_usage=8589934592" in run
    assert "12g" in workflow["env"]["CLICKHOUSE_CONTAINER_MEMORY"]


def test_cells_are_judged_by_record_verdicts_that_always_run() -> None:
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    steps = {step["name"]: step for step in workflow["jobs"]["measure"]["steps"]}
    judged = {
        "Judge the ClickHouse vendor-defaults records": "clickhouse-defaults",
        "Judge the TPC-Havoc 5_v8 chDB records": "clickhouse-chdb-defaults",
        "Judge the ClickHouse UAT cell records": "clickhouse-uat-cells",
    }
    for name, cell in judged.items():
        assert steps[name]["if"] == f"${{{{ !cancelled() && inputs.cell == '{cell}' }}}}"
        assert "scripts.tuning_evidence.verdict" in steps[name]["run"] or "$verdict" in steps[name]["run"]
    cell_list = re.compile(r"for cell in ([^;]+); do")
    ran = cell_list.search(steps["Run the ClickHouse UAT cells at the gate limits"]["run"])
    judged_cells = cell_list.search(steps["Judge the ClickHouse UAT cell records"]["run"])
    assert ran and judged_cells and len(ran.group(1).split()) == 5
    assert ran.group(1) == judged_cells.group(1)
