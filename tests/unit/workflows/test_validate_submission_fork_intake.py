from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from tests.utilities.posix_shell import run_posix_shell, skip_without_posix_shell

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "validate-submission.yml"
FORK_ONLY = "github.event.pull_request.head.repo.fork == true"


def _steps() -> list[dict]:
    return yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))["jobs"]["validate"]["steps"]


def _index(name: str) -> int:
    return next(i for i, step in enumerate(_steps()) if step.get("name") == name)


def test_job_and_required_check_name_are_kept() -> None:
    job = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))["jobs"]["validate"]
    assert job["name"] == "Validate result bundles"


def test_fork_guard_is_fork_only_and_precedes_any_payload_access() -> None:
    steps = _steps()
    guard = _index("Refuse fork changes outside the bundle tree")
    assert steps[guard]["if"] == FORK_ONLY
    assert "fork-guard" in steps[guard]["run"]
    for later in (
        "Check candidate file modes and extract candidate data",
        "Collect corpus changed paths",
        "Find changed bundles",
    ):
        assert guard < _index(later)
    assert "if" not in steps[_index("Check candidate file modes and extract candidate data")]


def test_candidate_root_feeds_existence_inventory_and_parity() -> None:
    steps = {step.get("name"): step for step in _steps()}
    for name in ("Collect corpus changed paths", "Reject disallowed corpus paths", "Validate bundles"):
        assert '--candidate-root "$CANDIDATE_ROOT"' in steps[name]["run"], name
    assert steps["Validate bundles"]["run"].count('--candidate-root "$CANDIDATE_ROOT"') == 2
    assert '--check --root "$CANDIDATE_ROOT"' in steps["Check corpus inventory"]["run"]
    assert "/tmp/payload" not in WORKFLOW_PATH.read_text(encoding="utf-8")


def test_only_trusted_base_code_is_checked_out_and_no_secret_is_used() -> None:
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    for step in _steps():
        if str(step.get("uses", "")).startswith("actions/checkout"):
            assert step["with"]["ref"] == "${{ github.event.pull_request.base.sha }}"
    assert set(re.findall(r"secrets\.([A-Za-z_]+)", text)) <= {"GITHUB_TOKEN"}
    assert "github.event.pull_request.head.ref" not in text.replace("github.head_ref", "")


def test_fork_submissions_are_labelled_before_anything_else_runs() -> None:
    steps = _steps()
    first = steps[0]
    assert first["if"] == FORK_ONLY
    assert "no-auto-merge" in first["run"]
    assert "uses" not in first
    assert first["env"]["GH_TOKEN"] == "${{ github.token }}"


def test_label_step_posts_the_hold_label_to_the_pull_request(tmp_path: Path) -> None:
    skip_without_posix_shell()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "gh.log"
    gh = bin_dir / "gh"
    gh.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{log.as_posix()}"\n', encoding="utf-8")
    gh.chmod(0o755)

    run = run_posix_shell(
        _steps()[0]["run"],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={
            "PATH": f"{bin_dir.as_posix()}:/usr/bin:/bin",
            "REPO": "owner/repo",
            "PR_NUMBER": "42",
        },
    )

    assert run.returncode == 0, run.stderr
    assert log.read_text(encoding="utf-8").strip() == (
        "api --method POST repos/owner/repo/issues/42/labels -f labels[]=no-auto-merge"
    )


def test_label_step_fails_closed_when_labelling_fails(tmp_path: Path) -> None:
    skip_without_posix_shell()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    gh.chmod(0o755)

    run = run_posix_shell(
        _steps()[0]["run"],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={"PATH": f"{bin_dir.as_posix()}:/usr/bin:/bin", "REPO": "o/r", "PR_NUMBER": "1"},
    )

    assert run.returncode != 0
