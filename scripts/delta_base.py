from __future__ import annotations

import os
import subprocess
from pathlib import Path

GIT_TIMEOUT_SECONDS = 120


class DeltaBaseError(RuntimeError):
    pass


class NoMergeBaseError(DeltaBaseError):
    def __init__(self, message: str, base_sha: str) -> None:
        super().__init__(message)
        self.base_sha = base_sha


def pull_request_event() -> bool:
    return os.environ.get("GITHUB_EVENT_NAME") == "pull_request"


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=GIT_TIMEOUT_SECONDS,
    )


def merge_ref_parent(root: Path, base_sha: str) -> str | None:
    parents = _git(root, "rev-list", "--parents", "-n", "1", "HEAD").stdout.split()
    if len(parents) != 3:
        return None
    onto = parents[1]
    if _git(root, "merge-base", "--is-ancestor", base_sha, onto).returncode != 0:
        return None
    return onto


def resolve_delta_base(root: Path, ref: str, *, pr_merge_ref: bool | None = None) -> tuple[str, str]:
    if not ref.strip():
        raise DeltaBaseError("base ref is empty; pass a base ref or set BASE_REF")
    resolved = _git(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    if resolved.returncode != 0:
        raise DeltaBaseError(f"base ref {ref!r} is not resolvable in this checkout; fetch it or set BASE_REF")
    base_sha = resolved.stdout.strip()
    if pull_request_event() if pr_merge_ref is None else pr_merge_ref:
        onto = merge_ref_parent(root, base_sha)
        if onto is not None:
            return base_sha, onto
    merged = _git(root, "merge-base", "HEAD", base_sha)
    if merged.returncode != 0 or not merged.stdout.strip():
        raise NoMergeBaseError(f"no merge-base between HEAD and {ref!r}; fetch more history (shallow clone?)", base_sha)
    return base_sha, merged.stdout.strip()
