from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from scripts import delta_base

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _git(repo: Path, *args: str) -> str:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    result = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", "-c", "commit.gpgsign=false", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        encoding="utf-8",
        env=env,
    )
    return result.stdout.strip()


def _commit(repo: Path, name: str) -> str:
    (repo / name).write_text(name, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", name)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture()
def merge_ref(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    _git(tmp_path, "init", "-q", "-b", "main")
    base = _commit(tmp_path, "base")
    _git(tmp_path, "tag", "event-base")
    _git(tmp_path, "checkout", "-q", "-b", "pr")
    pr = _commit(tmp_path, "pr")
    _git(tmp_path, "checkout", "-q", "main")
    drift = _commit(tmp_path, "drift")
    _git(tmp_path, "checkout", "-q", "--detach", "main")
    _git(tmp_path, "merge", "-q", "--no-ff", "-m", "merge ref", "pr")
    return {"root": str(tmp_path), "base": base, "pr": pr, "drift": drift}


def test_merge_ref_compares_against_the_develop_parent_so_drift_is_excluded(merge_ref: dict[str, str]) -> None:
    root = Path(merge_ref["root"])
    assert delta_base.resolve_delta_base(root, "event-base", pr_merge_ref=True) == (
        merge_ref["base"],
        merge_ref["drift"],
    )


def test_local_runs_keep_the_merge_base_with_the_ref(merge_ref: dict[str, str]) -> None:
    root = Path(merge_ref["root"])
    assert delta_base.resolve_delta_base(root, "event-base", pr_merge_ref=False) == (
        merge_ref["base"],
        merge_ref["base"],
    )
    assert delta_base.resolve_delta_base(root, "event-base") == (merge_ref["base"], merge_ref["base"])


@pytest.mark.parametrize(("event", "uses_parent"), [("pull_request", True), ("push", False), ("", False)])
def test_the_rule_follows_the_github_event_name(
    merge_ref: dict[str, str], monkeypatch: pytest.MonkeyPatch, event: str, uses_parent: bool
) -> None:
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    expected = merge_ref["drift"] if uses_parent else merge_ref["base"]
    assert delta_base.resolve_delta_base(Path(merge_ref["root"]), "event-base")[1] == expected


def test_a_base_that_is_not_an_ancestor_of_the_develop_parent_falls_back_to_the_merge_base(
    merge_ref: dict[str, str],
) -> None:
    root = Path(merge_ref["root"])
    assert delta_base.resolve_delta_base(root, "pr", pr_merge_ref=True) == (merge_ref["pr"], merge_ref["pr"])


def test_a_head_that_is_not_a_merge_commit_uses_the_merge_base(merge_ref: dict[str, str]) -> None:
    root = Path(merge_ref["root"])
    _git(root, "checkout", "-q", "--detach", "pr")
    assert delta_base.resolve_delta_base(root, "event-base", pr_merge_ref=True) == (
        merge_ref["base"],
        merge_ref["base"],
    )


def test_unusable_refs_are_refused(merge_ref: dict[str, str]) -> None:
    root = Path(merge_ref["root"])
    with pytest.raises(delta_base.DeltaBaseError, match="empty"):
        delta_base.resolve_delta_base(root, " ")
    with pytest.raises(delta_base.DeltaBaseError, match="not resolvable"):
        delta_base.resolve_delta_base(root, "no-such-ref")


def test_unrelated_histories_report_the_resolved_base(merge_ref: dict[str, str]) -> None:
    root = Path(merge_ref["root"])
    _git(root, "checkout", "-q", "--orphan", "unrelated")
    _commit(root, "unrelated")
    with pytest.raises(delta_base.NoMergeBaseError, match="no merge-base") as raised:
        delta_base.resolve_delta_base(root, "event-base")
    assert raised.value.base_sha == merge_ref["base"]
