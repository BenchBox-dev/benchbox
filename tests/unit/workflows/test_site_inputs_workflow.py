from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.fast]

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW_PATH = ROOT / ".github" / "workflows" / "site-inputs.yml"


def _text() -> str:
    return WORKFLOW_PATH.read_text(encoding="utf-8")


def test_parent_resolution_invokes_tested_script() -> None:
    jobs = yaml.safe_load(_text())["jobs"]
    (step,) = [step for job in jobs.values() for step in job["steps"] if step.get("id") == "shas"]
    commands = [line.strip() for line in step["run"].splitlines() if not line.strip().startswith("#")]
    assert any("python scripts/site_inputs_parent.py" in command for command in commands)


def test_certification_has_no_inline_trunk_run_list() -> None:
    assert "gh run list --workflow trunk.yml" not in _text()
    assert "certified_by=${RUN_ID" not in _text()
    assert "--run-id" in _text()


def test_workflow_keeps_dispatch_parent_input_and_bundle_outputs() -> None:
    workflow = yaml.safe_load(_text())
    triggers = workflow.get("on") or workflow.get(True)
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert "parent_core_sha" in inputs
    resolve = None
    for step in workflow["jobs"]["build"]["steps"]:
        if step.get("id") == "shas":
            resolve = step
            break
    assert resolve is not None
    assert resolve["env"]["DISPATCH_PARENT"] == "${{ inputs.parent_core_sha }}"
    assert "scripts/site_inputs_parent.py" in str(resolve.get("run", ""))


REPORTER_TITLE = "Site-inputs bundle build failed"


def _jobs() -> dict:
    return yaml.safe_load(_text())["jobs"]


def test_build_publishes_core_sha_and_failure_class_outputs() -> None:
    outputs = _jobs()["build"]["outputs"]
    assert outputs["core_sha"] == "${{ steps.shas.outputs.core_sha }}"
    assert outputs["failure_class"] == "${{ steps.shas.outputs.failure_class }}"


def test_reporter_honors_the_expected_rejection_input() -> None:
    workflow = yaml.safe_load(_text())
    triggers = workflow.get("on") or workflow.get(True)
    assert "expected_rejection" in triggers["workflow_dispatch"]["inputs"]
    report = _jobs()["report-failure"]["steps"][0]
    assert report["env"]["EXPECTED_REJECTION"] == "${{ inputs.expected_rejection }}"
    assert report["env"]["FAILURE_CLASS"] == "${{ needs.build.outputs.failure_class }}"


def test_reporter_suppresses_repeat_comments_with_a_hidden_marker() -> None:
    script = _jobs()["report-failure"]["steps"][0]["run"]
    assert "site-bundle-reporter class=" in script
    assert 'gh issue view "$NUMBER"' in script


def test_close_job_closes_only_the_core_label_on_build_success() -> None:
    close = _jobs()["close-failure"]
    assert close["needs"] == "build"
    assert close["if"] == "success() && inputs.core_sha == ''"
    assert close["permissions"] == {"issues": "write"}
    step = close["steps"][0]
    assert step["env"]["EXPECTED_REJECTION"] == "${{ inputs.expected_rejection }}"
    assert (
        step["env"]["CORE_SHA"]
        == "${{ needs.build.outputs.core_sha || github.event.workflow_run.head_sha || github.sha }}"
    )
    script = step["run"]
    assert 'gh issue list --repo "$REPO" --label site-bundle-failed --state open' in script
    assert 'gh issue view "$NUMBER"' in script
    assert f'if [ "$TITLE" != "{REPORTER_TITLE}" ]' in script
    assert 'gh issue comment "$NUMBER"' in script
    assert 'gh issue close "$NUMBER"' in script


def test_core_reporter_never_uses_the_relay_label() -> None:
    assert "site-bundle-undeployed" not in _text()


def test_reporter_jobs_add_no_permission_or_secret() -> None:
    workflow = yaml.safe_load(_text())
    assert workflow.get("permissions") == {"contents": "read", "actions": "read"}
    assert "permissions" not in _jobs()["build"]
    for name in ("report-failure", "close-failure"):
        job = _jobs()[name]
        assert job["permissions"] == {"issues": "write"}
        assert "secrets." not in str(job)


def test_workflow_never_selects_a_candidate_profile() -> None:
    text = _text()
    assert "--profile" not in text
    assert "candidate" not in text
    assert "site-inputs-candidate" not in text


def test_publication_build_takes_its_profile_from_the_default() -> None:
    text = _text()
    assert "SITE_INPUTS_PROFILE" not in text
    assert 'make -C "$BUILD_DIR" site-inputs SITE_INPUTS_OUT="$GITHUB_WORKSPACE/site-inputs-bundle"' in text
    assert 'SITE_INPUTS_CERTIFIED_BY="$CERTIFIED_BY"' in text


def test_targeted_rebuild_never_notifies_the_site_or_the_incident() -> None:
    jobs = _jobs()
    assert jobs["report-failure"]["if"] == "failure() && inputs.core_sha == ''"
    for step in jobs["build"]["steps"]:
        if step.get("name") in ("Dispatch to site repo", "Send core-bundle dispatch", "Bridge disabled notice"):
            assert "inputs.core_sha == ''" in step["if"]


def test_build_waits_for_the_supersede_gate_and_runs_only_when_it_does_not_skip() -> None:
    jobs = _jobs()
    assert jobs["build"]["needs"] == "gate"
    condition = " ".join(jobs["build"]["if"].split())
    assert "!cancelled()" in condition
    assert "needs.gate.outputs.skip != 'true'" in condition
    assert jobs["gate"]["outputs"]["skip"] == "${{ steps.supersede.outputs.skip }}"


def test_supersede_gate_fails_open_and_adds_no_secret_or_permission() -> None:
    gate = _jobs()["gate"]
    assert "permissions" not in gate
    assert "secrets." not in str(gate)
    step = next(step for step in gate["steps"] if step.get("id") == "supersede")
    assert step["continue-on-error"] is True
    assert "scripts/site_inputs_supersede.py" in step["run"]
    assert step["env"]["CORE_SHA"] == "${{ github.event.workflow_run.head_sha }}"


def test_skipped_build_leaves_the_incident_reporters_idle() -> None:
    jobs = _jobs()
    assert jobs["close-failure"]["if"] == "success() && inputs.core_sha == ''"
    assert jobs["close-failure"]["needs"] == "build"


def test_supersede_gate_reads_its_script_from_develop_not_the_run_commit() -> None:
    checkout = _jobs()["gate"]["steps"][0]
    assert checkout["with"] == {"ref": "develop"}
