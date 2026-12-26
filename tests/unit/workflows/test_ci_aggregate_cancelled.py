from __future__ import annotations

import re
import sys
from functools import cache
from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import ci_unit_result
import pr_stale_base

AGGREGATE_WORKFLOWS = {
    "core": "ci.yml",
    "results-data": "ci.yml",
    "tooling": "ci.yml",
    "explorer": "ci.yml",
    "docs": "ci.yml",
}
AGGREGATE_JOBS = tuple(AGGREGATE_WORKFLOWS)


@cache
def _load(workflow: str) -> dict[str, Any]:
    return yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))


def _job(name: str) -> dict[str, Any]:
    workflow = AGGREGATE_WORKFLOWS[name]
    jobs = _load(workflow)["jobs"]
    assert name in jobs, f"{workflow} has no {name!r} aggregate job"
    return jobs[name]


def _aggregate_step(job: dict[str, Any]) -> dict[str, Any]:
    matches = [step for step in job["steps"] if step.get("id") == "aggregate"]
    assert len(matches) == 1, "aggregate job must have exactly one step with id 'aggregate'"
    return matches[0]


def _cancel_step(job: dict[str, Any]) -> dict[str, Any]:
    matches = [step for step in job["steps"] if "superseded" in step.get("if", "")]
    assert len(matches) == 1, "aggregate job must have exactly one superseded-cancel step"
    return matches[0]


EXPECTED_IF = "${{ always() && !cancelled() }}"


@pytest.mark.parametrize("name", AGGREGATE_JOBS)
def test_aggregate_still_reports_on_every_outcome(name: str) -> None:
    job = _job(name)
    assert job["if"] == EXPECTED_IF
    assert "scripts/ci_unit_result.py" in _aggregate_step(job)["run"]


@pytest.mark.parametrize("name", AGGREGATE_JOBS)
def test_aggregate_skips_a_cancelled_run_without_a_runner(name: str) -> None:
    condition = "".join(str(_job(name)["if"]).split())
    assert "!cancelled()" in condition


@pytest.mark.parametrize("name", AGGREGATE_JOBS)
def test_aggregate_still_reports_a_failed_run(name: str) -> None:
    condition = "".join(str(_job(name)["if"]).split())
    assert "always()" in condition
    assert "failure()" not in condition


@pytest.mark.parametrize("name", AGGREGATE_JOBS)
def test_aggregate_never_masks_a_failure_as_success(name: str) -> None:
    job = _job(name)
    assert "continue-on-error" not in job
    assert "continue-on-error" not in _aggregate_step(job)


@pytest.mark.parametrize("name", AGGREGATE_JOBS)
def test_aggregate_maps_superseded_exit_to_output(name: str) -> None:
    run = _aggregate_step(_job(name))["run"]
    code = str(ci_unit_result.SUPERSEDED_EXIT_CODE)
    assert code in run, "aggregate step must reference the aggregator's superseded exit code"
    assert 'echo "superseded=true" >> "$GITHUB_OUTPUT"' in run
    assert 'exit "$rc"' in run


@pytest.mark.parametrize("name", AGGREGATE_JOBS)
def test_cancel_step_only_fires_on_a_superseded_run(name: str) -> None:
    condition = _cancel_step(_job(name))["if"]
    assert "always()" in condition
    assert "cancelled()" in condition
    assert "steps.aggregate.outputs.superseded == 'true'" in condition


@pytest.mark.parametrize("name", AGGREGATE_JOBS)
def test_cancel_step_cancels_its_own_run_and_waits(name: str) -> None:
    step = _cancel_step(_job(name))
    assert step["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert 'gh run cancel "${{ github.run_id }}"' in step["run"]
    assert '"${{ github.repository }}"' in step["run"]
    assert "sleep" in step["run"]


@pytest.mark.parametrize("name", AGGREGATE_JOBS)
def test_aggregate_permissions_stay_minimal(name: str) -> None:
    assert _job(name)["permissions"] == {"actions": "write", "checks": "read", "contents": "read"}


def test_every_job_running_the_aggregator_can_read_run_jobs_and_check_annotations() -> None:
    jobs = _load("ci.yml")["jobs"]
    users = {
        name: job
        for name, job in jobs.items()
        if any("scripts/ci_unit_result.py" in str(step.get("run", "")) for step in job.get("steps", []))
    }
    assert set(AGGREGATE_JOBS) <= set(users)
    for name, job in users.items():
        permissions = job.get("permissions", {})
        assert permissions.get("checks") in {"read", "write"}, f"{name} cannot read check-run annotations"
        assert permissions.get("actions") in {"read", "write"}, f"{name} cannot list the run's jobs"


@pytest.mark.parametrize("name", AGGREGATE_JOBS)
def test_every_needed_job_with_a_different_display_name_has_a_job_name_alias(name: str) -> None:
    jobs = _load("ci.yml")["jobs"]
    run = _aggregate_step(_job(name))["run"]
    aliases = dict(re.findall(r'--job-name "([\w-]+)=([^"]+)"', run))
    for need in _job(name)["needs"]:
        display = str(jobs[need].get("name", need)).split(" (")[0]
        assert aliases.get(need, need) == display, f"{name}: need {need!r} displays as {display!r}"


def test_pr_arm_tells_advisory_jobs_from_what_the_aggregates_need() -> None:
    def run(cmd: list[str]) -> tuple[int, str]:
        if cmd[0] == "git":
            return 0, (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
        return 0, "\n".join([*AGGREGATE_JOBS, "hold"])

    required, advisory = pr_stale_base._required_and_advisory_jobs(run, "o/r", "a" * 40, "develop")
    assert required == set(AGGREGATE_JOBS)
    assert "UAT slice (advisory)" in advisory
    assert not advisory & {*AGGREGATE_JOBS, "ci-paths", "lint", "short-checks", "datagen-combined-tree"}


@pytest.mark.parametrize("name", AGGREGATE_JOBS)
def test_reusable_workflow_needs_match_their_inner_job_names(name: str) -> None:
    jobs = _load("ci.yml")["jobs"]
    run = _aggregate_step(_job(name))["run"]
    aliases = dict(re.findall(r'--job-name "([\w-]+)=([^"]+)"', run))
    for need in _job(name)["needs"]:
        if "uses" not in jobs[need]:
            continue
        display = aliases.get(need, need)
        assert ci_unit_result._job_is_named(f"{display} / medium-test (shard 1)", display), need
        assert ci_unit_result._job_is_named(f"{display} / lane", display), need
