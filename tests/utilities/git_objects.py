from __future__ import annotations

import subprocess
from pathlib import Path


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=repo_root, capture_output=True, encoding="utf-8", errors="replace", check=False
    )


def has_commit(repo_root: Path, sha: str) -> bool:
    return _git(repo_root, "cat-file", "-e", f"{sha}^{{commit}}").returncode == 0


def ensure_commit(repo_root: Path, sha: str) -> bool:
    if has_commit(repo_root, sha):
        return True
    shallow = _git(repo_root, "rev-parse", "--is-shallow-repository").stdout.strip() == "true"
    depth = ["--depth=1"] if shallow else []
    _git(repo_root, "fetch", "--no-tags", *depth, "origin", sha)
    return has_commit(repo_root, sha)
