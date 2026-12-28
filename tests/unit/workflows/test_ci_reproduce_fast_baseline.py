from __future__ import annotations

import os
import re
import shutil
import subprocess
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


def test_the_collection_job_has_a_job_level_condition_on_the_ci_paths_baseline_output() -> None:
    job = jobs()[COLLECT]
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
    checkout, resolver = ordered[position - 2 : position]
    assert checkout["uses"].startswith("actions/checkout")
    assert resolver["uses"] == "./.github/actions/tested-base"
    assert not any(
        REPOSITORY_CODE.search(step.get("run", "")) or step.get("uses", "").startswith("./")
        for step in [*ordered[: position - 1], ordered[position]]
    )
    assert any(REPOSITORY_CODE.search(step.get("run", "")) for step in ordered[position + 1 :])
    run = ordered[position]["run"]
    assert "git diff --name-only -z" in run
    assert "tests/fixtures/fast_tier_baseline/" in run
    assert "quality/fast-duration-ceiling" not in run
    assert run.count("fast-baseline-changed=") == 2


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, encoding="utf-8", check=True).stdout.strip()


@pytest.mark.skipif(sys.platform == "win32", reason="the path names are not valid on Windows")
@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        ("tests/fixtures/fast_tier_baseline/tests-01.json", "true"),
        ('tests/fixtures/fast_tier_baseline/tests-\u00e4\u00f6 "quoted".json', "true"),
        ("tests/fixtures/other/tests-\u00e4\u00f6.json", "false"),
    ],
)
def test_the_detection_step_flags_baseline_paths_git_would_quote(tmp_path: Path, changed: str, expected: str) -> None:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is not available")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "test")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    target = repo / changed
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("{}\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "head")
    script = "\n".join(
        line
        for line in next(step for step in steps("ci-paths") if step.get("id") == PATH_STEP)["run"].splitlines()
        if "git fetch" not in line
    )
    output = tmp_path / "output"
    subprocess.run(
        [bash, "-c", script],
        cwd=repo,
        env={**os.environ, "EVENT_BASE_SHA": base, "GITHUB_OUTPUT": str(output), "RUNNER_TEMP": str(tmp_path)},
        check=True,
    )
    assert output.read_text(encoding="utf-8").strip() == f"fast-baseline-changed={expected}"


def test_tooling_requires_the_reproduction_always_and_the_collection_only_when_the_baseline_changed() -> None:
    tooling = jobs()["tooling"]
    aggregate = next(step for step in tooling["steps"] if step.get("id") == "aggregate")
    assert COLLECT in tooling["needs"] and REPRODUCE in tooling["needs"]
    assert f"--always {REPRODUCE}" in aggregate["run"]
    assert f"--expect {REPRODUCE}" not in aggregate["run"]
    assert f"--always {COLLECT}" not in aggregate["run"]
    assert f"--expect {COLLECT}=${{{{ needs.ci-paths.outputs.fast-baseline-changed == 'true' }}}}" in aggregate["run"]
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
        for results, ok in (
            ({COLLECT: "success", REPRODUCE: "success"}, True),
            ({COLLECT: "skipped", REPRODUCE: "success"}, not changed),
            ({COLLECT: "success", REPRODUCE: "failure"}, False),
            ({COLLECT: "success", REPRODUCE: "skipped"}, False),
            ({COLLECT: "skipped", REPRODUCE: "skipped"}, False),
            ({COLLECT: "failure", REPRODUCE: "failure"}, False),
        ):
            needs = {name: {"result": result} for name, result in results.items()}
            problems, _cancelled = evaluate(needs, {COLLECT: changed}, [REPRODUCE])
            assert (problems == []) is ok, (changed, results)


def test_the_reproduce_job_always_runs_and_does_nothing_unless_the_baseline_changed() -> None:
    job = jobs()[REPRODUCE]
    assert job["needs"] == ["ci-paths", COLLECT]
    assert job["if"] == "${{ !cancelled() }}"
    guard, *rest = job["steps"]
    assert guard["name"] == "Require the upstream jobs"
    assert "needs.ci-paths.result != 'success'" in guard["if"]
    assert (
        "needs.ci-paths.outputs.fast-baseline-changed == 'true' && needs.collect-fast-tier-ids.result != 'success'"
        in (guard["if"])
    )
    assert "exit 1" in guard["run"]
    for step in rest:
        assert step["if"] == "needs.ci-paths.outputs.fast-baseline-changed == 'true'", step["name"]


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
    assert head["with"]["sparse-checkout"].strip() == "tests/fixtures/fast_tier_baseline/"
    base = step_named(REPRODUCE, "Checkout the base commit")
    assert base["with"]["ref"] == "${{ github.event.pull_request.base.sha }}"
    assert "scripts/build_fast_duration_baseline.py" in base["with"]["sparse-checkout"]
    assert "quality/fast-duration-ceiling.json" in base["with"]["sparse-checkout"].split()
    assert "quality/fast-duration-ceiling.json" not in head["with"]["sparse-checkout"]


def test_reproduce_reads_the_ceiling_from_the_base_checkout() -> None:
    reproduce = step_named(REPRODUCE, "Reproduce the baseline from its source runs")
    assert reproduce["working-directory"] == "base"
    ceiling_line = next(line for line in reproduce["run"].splitlines() if "--ceiling" in line)
    assert "--ceiling quality/fast-duration-ceiling.json" in ceiling_line
    assert "../head" not in ceiling_line


def test_the_reproduction_runs_the_base_script_and_downloads_artifacts_itself() -> None:
    reproduce = step_named(REPRODUCE, "Reproduce the baseline from its source runs")
    assert reproduce["working-directory"] == "base"
    run = reproduce["run"]
    assert "scripts.build_fast_duration_baseline reproduce" in run
    assert '--baseline "../head/$BASELINE_DIR"' in run
    assert '--previous "$BASELINE_DIR"' in run
    assert '--workdir "$RUNNER_TEMP/reproduce"' in run
    assert "--collected-ids" in run
    assert "--ceiling quality/fast-duration-ceiling.json" in run
    assert reproduce["env"] == {
        "GH_TOKEN": "${{ github.token }}",
        "GITHUB_REPOSITORY": "${{ github.repository }}",
        "EVENT_UPDATED_AT": "${{ github.event.pull_request.updated_at }}",
    }
    assert "CEILING_PATH" not in jobs()[REPRODUCE]["env"]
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
