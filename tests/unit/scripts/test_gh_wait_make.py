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
