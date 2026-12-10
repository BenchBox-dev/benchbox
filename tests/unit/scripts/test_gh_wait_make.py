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


def _make(*args: str) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith(("GH_WAIT_", "MAKE"))}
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


@pytest.mark.parametrize(("target", "script"), [("pr-status", "ci_failures.py"), ("trunk-status", "trunk_revert.py")])
def test_without_for_the_targets_keep_their_own_command(target: str, script: str) -> None:
    result = _make("-n", target, "PR=7")

    assert script in result.stdout
    assert result.returncode == 0
