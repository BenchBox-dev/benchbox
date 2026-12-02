from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
from ci_unit_result import evaluate

pytestmark = [pytest.mark.unit, pytest.mark.fast]

WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
COLLECT = "collect-fast-tier-ids"
REPRODUCE = "reproduce-fast-baseline"
REPRODUCE_NAME = "Reproduce the fast-tier duration baseline"
GATED_JOBS = (COLLECT, REPRODUCE)
PATH_STEP = "fast-baseline-paths"
REPOSITORY_CODE = re.compile(r"(^|[\s;&|(])(sh|bash|python3?|uv|make|node|\./)\s|scripts/|_project/")


def jobs() -> dict[str, Any]:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]


def steps(job: str) -> list[dict[str, Any]]:
    return jobs()[job]["steps"]


def step_named(job: str, fragment: str) -> dict[str, Any]:
    return next(step for step in steps(job) if fragment in step["name"])


def test_the_reproduce_job_has_the_exact_attested_name() -> None:
    assert jobs()[REPRODUCE]["name"] == REPRODUCE_NAME


@pytest.mark.parametrize("name", GATED_JOBS)
def test_each_job_has_a_job_level_condition_on_the_ci_paths_baseline_output(name: str) -> None:
    job = jobs()[name]
    assert "ci-paths" in job["needs"]
    assert "!cancelled()" in job["if"]
    assert "needs.ci-paths.outputs.fast-baseline-changed == 'true'" in job["if"]
    for step in job["steps"]:
        assert "if" not in step, step["name"]


def test_the_detection_job_is_gone() -> None:
    assert "fast-baseline-changes" not in jobs()


def test_the_ci_paths_output_comes_from_a_step_that_precedes_every_step_running_repository_code() -> None:
    job = jobs()["ci-paths"]
    assert job["outputs"]["fast-baseline-changed"] == f"${{{{ steps.{PATH_STEP}.outputs.fast-baseline-changed }}}}"
    ordered = job["steps"]
    position = next(index for index, step in enumerate(ordered) if step.get("id") == PATH_STEP)
    assert ordered[position - 1]["uses"].startswith("actions/checkout")
    assert not any(
        REPOSITORY_CODE.search(step.get("run", "")) or step.get("uses", "").startswith("./")
        for step in ordered[: position + 1]
    )
    assert any(REPOSITORY_CODE.search(step.get("run", "")) for step in ordered[position + 1 :])
    run = ordered[position]["run"]
    assert 'git diff --name-only --no-renames --diff-filter=ACDMRT "$EVENT_BASE_SHA...HEAD"' in run
    assert "tests/fixtures/fast_tier_baseline/" in run
    assert "quality/fast-duration-ceiling" not in run
    assert run.count("fast-baseline-changed=") == 2


def test_tooling_needs_both_jobs_and_expects_them_only_when_the_baseline_changed() -> None:
    tooling = jobs()["tooling"]
    aggregate = next(step for step in tooling["steps"] if step.get("id") == "aggregate")
    for name in GATED_JOBS:
        assert name in tooling["needs"]
        assert f"--always {name}" not in aggregate["run"]
        assert f"--expect {name}=${{{{ needs.ci-paths.outputs.fast-baseline-changed == 'true' }}}}" in aggregate["run"]
    assert "fast-baseline-changes" not in tooling["needs"]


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


def test_tooling_fails_when_a_changed_baseline_was_not_reproduced_and_passes_when_nothing_changed() -> None:
    for changed in (True, False):
        expectations = {COLLECT: changed, REPRODUCE: changed}
        for results, ok in (
            ({COLLECT: "success", REPRODUCE: "success"}, True),
            ({COLLECT: "success", REPRODUCE: "failure"}, False),
            ({COLLECT: "success", REPRODUCE: "skipped"}, not changed),
            ({COLLECT: "skipped", REPRODUCE: "skipped"}, not changed),
            ({COLLECT: "failure", REPRODUCE: "skipped"}, False),
        ):
            needs = {name: {"result": result} for name, result in results.items()}
            problems, _cancelled = evaluate(needs, expectations, [])
            assert (problems == []) is ok, (changed, results)


def test_the_reproduce_job_runs_only_after_a_successful_collection_of_a_changed_baseline() -> None:
    job = jobs()[REPRODUCE]
    assert job["needs"] == ["ci-paths", COLLECT]
    assert "needs.collect-fast-tier-ids.result == 'success'" in job["if"]
    assert not any(step["name"] == "Require the upstream jobs" for step in job["steps"])


def test_the_collection_job_runs_pull_request_code_without_any_token() -> None:
    job = jobs()[COLLECT]
    assert job["permissions"] == {"contents": "read"}
    assert "env" not in job
    for step in job["steps"]:
        assert "GH_TOKEN" not in step.get("env", {}) and "GITHUB_TOKEN" not in step.get("env", {})
        assert "secrets" not in str(step)
        if step.get("uses", "").startswith("actions/checkout"):
            assert step["with"]["ref"] == "${{ github.event.pull_request.head.sha }}"
            assert step["with"]["persist-credentials"] is False
    collect = step_named(COLLECT, "Collect the current fast tier")
    assert '-m "fast and not (slow or stress or resource_heavy or live_integration)" tests/' in collect["run"]
    upload = step_named(COLLECT, "Upload the collected ids")
    assert upload["with"]["name"] == "fast-baseline-collected-ids"


def test_the_reproduce_job_never_runs_pull_request_code() -> None:
    job = jobs()[REPRODUCE]
    assert job["permissions"] == {"actions": "read", "contents": "read", "pull-requests": "read"}
    for step in job["steps"]:
        assert "uv " not in step.get("run", "") and "pytest" not in step.get("run", "")
        assert "setup-uv" not in step.get("uses", "")
        if step.get("uses", "").startswith("actions/checkout"):
            assert step["with"]["persist-credentials"] is False
    head = step_named(REPRODUCE, "Checkout the pull request head")
    assert head["with"]["path"] == "head"
    head_paths = head["with"]["sparse-checkout"].split()
    assert head_paths == ["tests/fixtures/fast_tier_baseline/", "quality/fast-duration-ceiling.json"]
    base = step_named(REPRODUCE, "Checkout the base commit")
    assert base["with"]["ref"] == "${{ github.event.pull_request.base.sha }}"
    assert "scripts/build_fast_duration_baseline.py" in base["with"]["sparse-checkout"]
    assert "quality/fast-duration-ceiling.json" not in base["with"]["sparse-checkout"]


def test_the_reproduction_runs_the_base_script_and_downloads_artifacts_itself() -> None:
    reproduce = step_named(REPRODUCE, "Reproduce the baseline from its source runs")
    assert reproduce["working-directory"] == "base"
    run = reproduce["run"]
    assert "scripts.build_fast_duration_baseline reproduce" in run
    assert '--baseline "../head/$BASELINE_DIR"' in run
    assert '--previous "$BASELINE_DIR"' in run
    assert '--workdir "$RUNNER_TEMP/reproduce"' in run
    assert "--collected-ids" in run
    assert '--ceiling "../head/$CEILING_PATH"' in run
    assert reproduce["env"] == {
        "GH_TOKEN": "${{ github.token }}",
        "GITHUB_REPOSITORY": "${{ github.repository }}",
        "EVENT_UPDATED_AT": "${{ github.event.pull_request.updated_at }}",
    }
    assert jobs()[REPRODUCE]["env"]["CEILING_PATH"] == "quality/fast-duration-ceiling.json"
    assert '--not-after "$EVENT_UPDATED_AT"' in run
    assert reproduce["env"]["EVENT_UPDATED_AT"] == "${{ github.event.pull_request.updated_at }}"
    text = "\n".join(step.get("run", "") for step in steps(REPRODUCE))
    assert "unzip" not in text
    assert "python3 -" not in text.replace("python3 -m", "")
    assert "actions/artifacts" not in text


def test_the_fast_junit_sources_are_kept_as_long_as_the_generated_at_window() -> None:
    uploads = [
        step
        for job in jobs().values()
        for step in job.get("steps", [])
        if str(step.get("with", {}).get("name", "")).startswith("fast-junit-")
        and "upload-artifact" in step.get("uses", "")
    ]
    assert uploads
    for step in uploads:
        assert step["with"]["retention-days"] == 30


def test_the_files_the_fast_job_writes_into_fast_junit_are_the_allowed_artifact_members() -> None:
    from scripts.build_fast_duration_baseline import ARTIFACT_MEMBERS

    producers = [
        job
        for job in jobs().values()
        if any(
            str(step.get("with", {}).get("name", "")).startswith("fast-junit-")
            and "upload-artifact" in step.get("uses", "")
            for step in job.get("steps", [])
        )
    ]
    assert len(producers) == 1
    written = {
        name
        for step in producers[0]["steps"]
        for name in re.findall(r"fast-junit/([A-Za-z0-9_.-]+)", step.get("run", ""))
    }
    assert written == set(ARTIFACT_MEMBERS)


EARLY_EXIT_CONSUMER = re.compile(r"\|\s*(grep\b[^|\n]*(\s-[a-zA-Z]*[qm]|--quiet|--max-count)|head\b|sed\s+-n\s+\S*q)")


def test_the_new_jobs_have_no_early_exit_consumer_under_pipefail() -> None:
    refresh = yaml.safe_load(
        (REPO_ROOT / ".github" / "workflows" / "fast-duration-baseline-refresh.yml").read_text(encoding="utf-8")
    )["jobs"]["refresh"]["steps"]
    scripts = [(job, step["name"], step.get("run", "")) for job in GATED_JOBS for step in steps(job)]
    scripts += [("refresh", step["name"], step.get("run", "")) for step in refresh]
    for job, name, run in scripts:
        if "pipefail" in run:
            assert not EARLY_EXIT_CONSUMER.search(run), f"{job}: {name}"
