from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
    pytest.mark.skipif(os.name == "nt" or shutil.which("bash") is None, reason="runs the job's bash step"),
]

WORKFLOW = Path(__file__).resolve().parents[3] / ".github" / "workflows" / "soundness-merge-digest.yml"


def digest_step():
    steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["digest"]["steps"]
    return next(step for step in steps if "soundness_merge_digest.py" in step.get("run", ""))


def run_step(tmp_path, *, limit, failing=""):
    stubs = tmp_path / "bin"
    stubs.mkdir()
    calls = tmp_path / "calls"
    calls.touch()
    scripts = {
        "git": "printf 'release/0.5.x\\nrelease/0.6.x\\n'\n",
        "python3": 'echo "$*" >> "$CALLS"\nif [ -n "$FAILING" ]; then case "$*" in *"$FAILING"*) exit 1 ;; esac; fi\n',
    }
    for name, body in scripts.items():
        path = stubs / name
        path.write_text(f"#!/bin/sh\n{body}", encoding="utf-8")
        path.chmod(0o755)
    (tmp_path / "step.sh").write_text(f"set -e\n{digest_step()['run']}", encoding="utf-8")
    bash = shutil.which("bash")
    assert bash is not None
    result = subprocess.run(
        [bash, "step.sh"],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
            "REPOSITORY": "o/r",
            "BOOTSTRAP": "",
            "LINE_START_LIMIT_SECONDS": str(limit),
            "CALLS": str(calls),
            "FAILING": failing,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    branches = [line.split("--branch ")[1].split()[0] for line in calls.read_text(encoding="utf-8").splitlines()]
    return result, branches


def test_every_branch_is_read_while_time_remains(tmp_path):
    result, branches = run_step(tmp_path, limit=digest_step()["env"]["LINE_START_LIMIT_SECONDS"])
    assert result.returncode == 0
    assert branches == ["develop", "release/0.5.x", "release/0.6.x"]


def test_a_release_line_is_postponed_and_the_run_fails_when_time_is_short(tmp_path):
    result, branches = run_step(tmp_path, limit=-1)
    assert result.returncode == 1
    assert branches == ["develop"]
    assert "release/0.5.x was not read" in result.stdout
    assert "release/0.6.x was not read" in result.stdout


def test_a_failed_branch_does_not_stop_the_others(tmp_path):
    result, branches = run_step(tmp_path, limit=600, failing="develop")
    assert result.returncode == 1
    assert branches == ["develop", "release/0.5.x", "release/0.6.x"]


def test_a_line_started_at_the_limit_can_finish_within_the_job():
    job = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["digest"]
    assert int(digest_step()["env"]["LINE_START_LIMIT_SECONDS"]) <= job["timeout-minutes"] * 60 / 2
