from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.skipif(os.name == "nt", reason="the make recipes run through a POSIX shell"),
]

ROOT = Path(__file__).resolve().parents[3]


def _make(*args: str, path: str | None = None) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith(("GH_WAIT_", "MAKE"))}
    if path is not None:
        env["PATH"] = path + os.pathsep + env["PATH"]
    return subprocess.run(["make", "-s", *args], cwd=ROOT, capture_output=True, text=True, check=False, env=env)


def test_pr_status_with_for_runs_the_wait_with_the_pr_and_wait_variables() -> None:
    result = _make("pr-status", "PR=7", "FOR=completed", "WAIT=5")

    assert result.returncode == 2
    assert result.stdout.strip().splitlines()[-1].startswith("gh-wait: state=error target=none ")
    assert "FOR=merged or FOR=closed" in result.stderr


def test_trunk_status_with_for_runs_the_wait_with_the_sha_variable() -> None:
    result = _make("trunk-status", "SHA=abc", "FOR=completed")

    assert result.returncode == 2
    assert result.stdout.strip().splitlines()[-1].startswith("gh-wait: state=error target=none ")
    assert "40-hex commit SHA" in result.stderr


@pytest.mark.parametrize("args", [("pr-status", "PR=7"), ("trunk-status", "SHA=abc")])
def test_without_for_the_targets_never_start_the_wait(args: tuple[str, ...], tmp_path: Path) -> None:
    fake = tmp_path / "gh"
    fake.write_text("#!/bin/sh\nexit 1\n")
    fake.chmod(0o755)

    result = _make(*args, path=str(tmp_path))

    assert "gh-wait:" not in result.stdout + result.stderr


@pytest.mark.parametrize(
    ("target", "name", "received_as", "others"),
    [
        ("pr-rerun", "PR", "PR_RERUN_PR", ()),
        ("pr-rerun", "REPO", "PR_RERUN_REPO", ()),
        ("pr-status", "PR", "CI_FAILURES_PR", ()),
        ("pr-status", "RUN", "CI_FAILURES_RUN", ()),
        ("pr-status", "REPO", "CI_FAILURES_REPO", ("PR=7",)),
        ("pr-status", "LINES", "CI_FAILURES_LINES", ("PR=7",)),
        ("pr-status", "FOR", "GH_WAIT_FOR", ("PR=7",)),
        ("pr-status", "WAIT", "GH_WAIT_WAIT", ("PR=7", "FOR=merged")),
        ("trunk-status", "SHA", "GH_WAIT_TRUNK_SHA", ("FOR=completed",)),
        ("trunk-status", "REPO", "GH_WAIT_REPO", ("FOR=completed",)),
        ("trunk-status", "FOR", "GH_WAIT_FOR", ()),
        ("trunk-status", "WAIT", "GH_WAIT_WAIT", ("FOR=completed",)),
    ],
)
def test_make_syntax_in_a_value_never_runs_and_reaches_the_script_unchanged(
    target: str, name: str, received_as: str, others: tuple[str, ...], tmp_path: Path
) -> None:
    ran, received = tmp_path / "ran", tmp_path / "received"
    fake = tmp_path / "uv"
    fake.write_text(f'#!/bin/sh\nprintf "%s" "${received_as}" > "{received}"\n')
    fake.chmod(0o755)
    value = f"7 $(shell touch {ran}) $$HOME"

    result = _make(target, f"{name}={value}", *others, path=str(tmp_path))

    assert result.returncode == 0, result.stderr
    assert received.read_text(encoding="utf-8") == value
    assert not ran.exists()
