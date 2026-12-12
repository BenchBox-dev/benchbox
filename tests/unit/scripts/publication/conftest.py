from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[4]
_SEED_PATH = _REPO_ROOT / "publication" / "ledger-seed.json"
_IDENTITY = {
    "GIT_AUTHOR_NAME": "moved-ref",
    "GIT_AUTHOR_EMAIL": "moved-ref@example.invalid",
    "GIT_COMMITTER_NAME": "moved-ref",
    "GIT_COMMITTER_EMAIL": "moved-ref@example.invalid",
}


@pytest.fixture(scope="session")
def moved_ref() -> str:
    source = str(json.loads(_SEED_PATH.read_text(encoding="utf-8"))["source"])
    present = subprocess.run(
        ["git", "cat-file", "-e", f"{source}^{{commit}}"], cwd=_REPO_ROOT, capture_output=True, check=False
    )
    if present.returncode != 0:
        pytest.skip("recorded ledger source snapshot not reachable")
    return subprocess.run(
        ["git", "commit-tree", f"{source}^{{tree}}", "-p", source, "-m", "moved"],
        cwd=_REPO_ROOT,
        env={**os.environ, **_IDENTITY},
        capture_output=True,
        encoding="utf-8",
        check=True,
    ).stdout.strip()
