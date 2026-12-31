from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "validate-submission-comment.yml"
PRODUCER_PATH = REPO_ROOT / ".github" / "workflows" / "validate-submission.yml"


def _comment_step_script() -> str:
    workflow_yaml = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    steps = workflow_yaml["jobs"]["comment"]["steps"]
    for step in steps:
        if step.get("name") == "Post or update the comment":
            return step["with"]["script"]
    raise AssertionError("could not find the 'Post or update the comment' step")


def test_comment_target_pr_is_not_read_from_the_untrusted_artifact() -> None:
    script = _comment_step_script()
    assert "readFileSync('artifact/pr_number.txt'" not in script, (
        "the comment-target PR number must not be read from the artifact -- "
        "it is attacker-influenced (produced by a PR-supplied-code run)"
    )


def _run_comment_script(tmp_path: Path, associated: list[int]) -> dict:
    node = shutil.which("node")
    if node is None:
        if os.environ.get("CI"):
            pytest.fail("node is not installed")
        pytest.skip("node is not installed")
    (tmp_path / "artifact").mkdir()
    (tmp_path / "artifact" / "pr_comment.md").write_text("## Submission Validation\n", encoding="utf-8")
    (tmp_path / "artifact" / "pr_number.txt").write_text("999\n", encoding="utf-8")
    pulls = json.dumps([{"number": number} for number in associated])
    harness = f"""
const outcome = {{ calls: [], failures: [] }};
const context = {{ payload: {{ workflow_run: {{ head_sha: 'trusted-sha' }} }}, repo: {{ owner: 'o', repo: 'r' }} }};
const core = {{ info() {{}}, setFailed(message) {{ outcome.failures.push(message); }} }};
const github = {{ rest: {{
  repos: {{ async listPullRequestsAssociatedWithCommit(args) {{
    outcome.calls.push(['lookup', args.commit_sha]);
    return {{ data: {pulls} }};
  }} }},
  issues: {{
    async listComments() {{ return {{ data: [] }}; }},
    async createComment(args) {{ outcome.calls.push(['create', args.issue_number]); }},
    async updateComment(args) {{ outcome.calls.push(['update', args.comment_id]); }},
  }},
}} }};
(async () => {{
{_comment_step_script()}
}})().then(() => console.log(JSON.stringify(outcome)));
"""
    result = subprocess.run([node, "-"], input=harness, cwd=tmp_path, check=True, capture_output=True, encoding="utf-8")
    return json.loads(result.stdout)


@pytest.mark.parametrize("associated", [[42], [], [42, 43]])
def test_comment_target_pr_is_derived_from_trusted_head_sha(tmp_path: Path, associated: list[int]) -> None:
    outcome = _run_comment_script(tmp_path, associated)

    if len(associated) == 1:
        assert outcome == {"calls": [["lookup", "trusted-sha"], ["create", 42]], "failures": []}
    else:
        assert outcome["calls"] == [["lookup", "trusted-sha"]]
        assert len(outcome["failures"]) == 1


def test_producer_no_longer_stages_a_pr_number_in_the_artifact() -> None:
    text = PRODUCER_PATH.read_text(encoding="utf-8")
    assert "pr_number.txt" not in text


def test_comment_job_runs_for_pull_request_target_runs() -> None:
    workflow_yaml = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    cond = workflow_yaml["jobs"]["comment"].get("if", "")
    assert "pull_request_target" in cond
