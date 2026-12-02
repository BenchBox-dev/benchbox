from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.medium]

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts/publication/validator_parity.py"


def test_validator_parity_executable_and_parses_args() -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert "--base-sha" in result.stdout
    assert "--merge-sha" in result.stdout
    assert "--head-sha" in result.stdout
    assert "--corpus-changed-paths" in result.stdout


def test_validator_parity_needs_base_and_merge_sha(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPT)],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        check=False,
    )
    assert result.returncode == 2
    assert "BASE_SHA" in result.stderr or "MERGE_SHA" in result.stderr or "HEAD_SHA" in result.stderr


def test_validator_parity_check_without_shas_is_not_ok() -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--check"],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        check=False,
        env={
            k: v
            for k, v in __import__("os").environ.items()
            if k not in {"BASE_SHA", "MERGE_SHA", "HEAD_SHA", "PR_HEAD_SHA"}
        },
    )
    assert result.returncode != 0
    assert result.returncode == 2


def test_validator_parity_corpus_missing_file_is_error(tmp_path: Path) -> None:
    repo = REPO_ROOT
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo), capture_output=True, text=True, check=False)
    if base.returncode != 0:
        pytest.skip("no HEAD")
    sha = base.stdout.strip()
    missing = tmp_path / "missing.txt"
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--base-sha",
            sha,
            "--merge-sha",
            sha,
            "--head-sha",
            sha,
            "--corpus-changed-paths",
            str(missing),
        ],
        capture_output=True,
        text=True,
        cwd=str(repo),
        check=False,
    )
    assert result.returncode == 1
    assert "CORPUS_CHANGED_PATHS_FILE missing" in result.stderr or "missing" in result.stderr.lower()
