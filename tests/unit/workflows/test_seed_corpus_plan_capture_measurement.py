from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.fast]

WORKFLOW_PATH = Path(__file__).resolve().parents[3] / ".github" / "workflows" / "seed-corpus.yml"
MEASURE_EXPR = "github.event.inputs.plan_capture_measurement"


def _workflow() -> dict[str, Any]:
    return yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))


def _triggers(workflow: dict[str, Any]) -> dict[str, Any]:
    return workflow.get("on") or workflow[True]


def _step_text(step: dict[str, Any]) -> str:
    return " ".join(str(value) for value in step.values())


def test_dispatch_inputs_keep_benchmark_and_add_boolean_measurement() -> None:
    triggers = _triggers(_workflow())
    assert triggers["schedule"] == [{"cron": "0 7 1 * *"}]
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert inputs["benchmark"]["default"] == ""
    assert inputs["plan_capture_measurement"]["type"] == "boolean"
    assert inputs["plan_capture_measurement"]["default"] is False


def test_seed_publication_is_skipped_in_measurement_mode() -> None:
    jobs = _workflow()["jobs"]
    assert jobs["generate-seed-corpus"]["if"] == (
        f"{MEASURE_EXPR} != 'true' && github.event.inputs.recut_from_run == ''"
    )
    assert jobs["create-pr"]["if"] == f"always() && {MEASURE_EXPR} != 'true'"


def test_scheduled_matrix_and_selection_are_unchanged() -> None:
    job = _workflow()["jobs"]["generate-seed-corpus"]
    assert "github.event_name == 'schedule'" in job["env"]["SELECTED"]
    assert "github.event.inputs.benchmark == matrix.benchmark" in job["env"]["SELECTED"]
    official = {
        (cell["benchmark"], cell["platform"], cell["scale_factor"])
        for cell in job["strategy"]["matrix"]["include"]
        if cell["official"]
    }
    assert ("tpch", "duckdb", "1.0") in official
    assert ("tpcds", "duckdb", "1") in official
    upload = next(s for s in job["steps"] if s.get("name") == "Upload bundle artifact")
    assert upload["with"]["name"].startswith("seed-bundle--")


def test_measurement_job_runs_only_in_measurement_mode_and_never_publishes() -> None:
    jobs = _workflow()["jobs"]
    job = jobs["measure-plan-capture"]
    assert job["if"] == (
        f"github.event_name == 'workflow_dispatch' && {MEASURE_EXPR} == 'true' && github.event.inputs.recut_from_run == ''"
    )
    assert "needs" not in job
    assert job["permissions"] == {"contents": "read"}
    cells = {(c["benchmark"], c["platform"], c["scale_factor"]) for c in job["strategy"]["matrix"]["include"]}
    assert cells == {("tpch", "duckdb", "1.0"), ("tpcds", "duckdb", "1")}
    text = " ".join(_step_text(step) for step in job["steps"])
    for forbidden in ("gh pr", "git push", "stage_seed_corpus_bundle", "CROSS_SURFACE_BASELINE_PR_TOKEN"):
        assert forbidden not in text
    for step in job["steps"]:
        name = str(step.get("with", {}).get("name", ""))
        assert not name.startswith("seed-bundle--")
        assert not name.startswith("seed-status--")
    uploads = [s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/upload-artifact")]
    assert [u["with"]["name"].split("--")[0] for u in uploads] == ["plan-capture-measurement"]


def test_measurement_job_uses_seed_phases_streams_and_estimated_capture() -> None:
    job = _workflow()["jobs"]["measure-plan-capture"]
    for cell in job["strategy"]["matrix"]["include"]:
        scheduled = next(
            c
            for c in _workflow()["jobs"]["generate-seed-corpus"]["strategy"]["matrix"]["include"]
            if (c["benchmark"], c["platform"], c["scale_factor"])
            == (cell["benchmark"], cell["platform"], cell["scale_factor"])
        )
        assert cell["phases"] == scheduled["phases"]
        assert cell["streams"] == scheduled["streams"]
    run = next(s for s in job["steps"] if str(s.get("name", "")).startswith("Run three paired samples"))["run"]
    assert "--capture-plans --no-analyze-plans --plan-config scope:power" in run
    assert "--official" in run
    assert "strict:true" not in run
    assert "for sample in 1 2 3" in run
    assert run.index("run_cell on") < run.index("run_cell off")


def test_measurement_job_reports_all_samples_and_checks_every_capture_on_companion() -> None:
    job = _workflow()["jobs"]["measure-plan-capture"]
    step = next(s for s in job["steps"] if s.get("name") == "Measure capture overhead and companion size")
    measure = step["run"]
    assert "--wall-seconds-off" in measure and "--wall-seconds-on" in measure
    assert "wall-off-$sample.txt" in measure and "wall-on-$sample.txt" in measure
    assert all(f'"$MEASURE_DIR/on-{sample}/results"' in measure for sample in (1, 2, 3))
    assert "secrets." not in str(step.get("env", {}))
    upload = next(s for s in job["steps"] if s.get("name") == "Upload measurement report")
    assert "${{ env.MEASURE_DIR }}/on-*/staged/*.json" in upload["with"]["path"]


def test_scheduled_seed_captures_power_plans_only_on_the_measured_sf1_duckdb_cells() -> None:
    job = _workflow()["jobs"]["generate-seed-corpus"]
    captured = {
        (c["benchmark"], c["platform"], c["scale_factor"])
        for c in job["strategy"]["matrix"]["include"]
        if c.get("plan_capture") == "power"
    }
    assert captured == {("tpch", "duckdb", "1.0"), ("tpcds", "duckdb", "1")}
    assert all(c["official"] for c in job["strategy"]["matrix"]["include"] if c.get("plan_capture"))
    run = next(s for s in job["steps"] if s.get("name") == "Run benchmark")["run"]
    assert '[ "${{ matrix.plan_capture }}" = "power" ]' in run
    assert "--capture-plans --no-analyze-plans --plan-config scope:power" in run
    official_branch = run.index("--official")
    assert official_branch < run.index("--plan-config scope:power") < run.index("else")
