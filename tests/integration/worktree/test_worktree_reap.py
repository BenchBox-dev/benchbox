from __future__ import annotations

import base64
import hashlib
import os
import subprocess
import sys
import threading
import zipfile
from pathlib import Path
from typing import Any

import pytest

import scripts.worktree_finish as finish
import scripts.worktree_lifecycle_metadata as lifecycle
import scripts.worktree_reap as reap
from scripts.worktree_lifecycle_metadata import init_metadata
from scripts.worktree_reap import (
    ABANDONED,
    AMBIGUOUS,
    KEEP,
    REMOVE,
    ReapError,
    ReapVerdict,
    build_batch_pr_lookup,
    classify_worktrees,
    format_summary,
    list_worktree_entries,
    remove_worktree,
    remove_worktrees,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.medium,
    pytest.mark.skipif(sys.platform == "win32", reason="worktree tooling is POSIX-only"),
]

SLUG = "owner/repo"


def _git(args: list[str], cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, text=True, capture_output=True).stdout.strip()


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(["init", "-q"], path)
    _git(["config", "user.email", "test@example.com"], path)
    _git(["config", "user.name", "BenchBox Test"], path)
    (path / "README.md").write_text("test repo\n", encoding="utf-8")
    _git(["add", "README.md"], path)
    _git(["commit", "-q", "-m", "initial commit"], path)
    _git(["branch", "-M", "develop"], path)
    origin = path.parent / f"{path.name}-origin.git"
    _git(["clone", "--bare", "-q", str(path), str(origin)], path.parent)
    _git(["remote", "add", "origin", str(origin)], path)
    _git(["fetch", "-q", "origin"], path)
    return path


def _feature_worktree(repo: Path, name: str, *, managed: bool = True) -> tuple[Path, str]:
    wt = repo.parent / f"wt-{name}"
    branch = f"feat/{name}"
    base_oid = _git(["rev-parse", "develop"], repo)
    _git(["worktree", "add", "-q", "-b", branch, str(wt), "develop"], repo)
    _git(["config", "user.email", "test@example.com"], wt)
    _git(["config", "user.name", "BenchBox Test"], wt)
    (wt / f"{name}.txt").write_text(f"{name}\n", encoding="utf-8")
    _git(["add", f"{name}.txt"], wt)
    _git(["commit", "-q", "-m", f"add {name}"], wt)
    if managed:
        init_metadata(wt, branch=branch, base_ref="origin/develop", base_oid=base_oid)
    return wt, branch


def _merge(repo: Path, branch: str, number: int) -> dict[str, Any]:
    tip = _git(["rev-parse", f"refs/heads/{branch}"], repo)
    _git(["merge", "-q", "--no-ff", "-m", f"Merge PR #{number}", branch], repo)
    merge_oid = _git(["rev-parse", "HEAD"], repo)
    _git(["push", "-q", "origin", "develop"], repo)
    return {
        "number": number,
        "state": "closed",
        "merged_at": "2026-10-01T00:00:00Z",
        "base": {"ref": "develop"},
        "head": {"sha": tip},
        "merge_commit_sha": merge_oid,
        "_historical_head_sha": tip,
    }


def _lookup(prs: dict[str, list[dict[str, Any]]]):
    return lambda branch: (prs.get(branch, []), None)


def _verdicts(repo: Path, lookup, current: Path | None = None) -> dict[Path, ReapVerdict]:
    entries = list_worktree_entries(repo)
    return {Path(v.path): v for v in classify_worktrees(entries, repo, current, SLUG, lookup)}


def _state(repo: Path) -> tuple[str, str, list[str]]:
    worktrees = _git(["worktree", "list", "--porcelain"], repo)
    paths = [line.split(" ", 1)[1] for line in worktrees.splitlines() if line.startswith("worktree ")]
    statuses = [_git(["status", "--porcelain", "--untracked-files=all"], Path(p)) for p in paths]
    return worktrees, _git(["for-each-ref", "refs/heads"], repo), statuses


def _branch_exists(repo: Path, branch: str) -> bool:
    proc = subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=repo)
    return proc.returncode == 0


def test_dry_run_reports_every_worktree_with_a_verdict_and_changes_nothing(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    prs: dict[str, list[dict[str, Any]]] = {}

    merged, merged_branch = _feature_worktree(repo, "merged")
    prs[merged_branch] = [_merge(repo, merged_branch, 1)]

    untracked, untracked_branch = _feature_worktree(repo, "untracked")
    prs[untracked_branch] = [_merge(repo, untracked_branch, 2)]
    (untracked / "scratch.txt").write_text("scratch\n", encoding="utf-8")

    modified, modified_branch = _feature_worktree(repo, "modified")
    prs[modified_branch] = [_merge(repo, modified_branch, 3)]
    (modified / "modified.txt").write_text("edited\n", encoding="utf-8")

    unpushed, unpushed_branch = _feature_worktree(repo, "unpushed")
    prs[unpushed_branch] = [_merge(repo, unpushed_branch, 4)]
    (unpushed / "later.txt").write_text("later\n", encoding="utf-8")
    _git(["add", "later.txt"], unpushed)
    _git(["commit", "-q", "-m", "post-merge work"], unpushed)

    locked, locked_branch = _feature_worktree(repo, "locked")
    prs[locked_branch] = [_merge(repo, locked_branch, 5)]
    _git(["worktree", "lock", "--reason", "mount guard active", str(locked)], repo)

    current, current_branch = _feature_worktree(repo, "current")
    prs[current_branch] = [_merge(repo, current_branch, 6)]

    active, _ = _feature_worktree(repo, "active")

    open_pr, open_branch = _feature_worktree(repo, "open")
    prs[open_branch] = [{"number": 7, "state": "open", "merged_at": None, "base": {"ref": "develop"}}]

    abandoned, abandoned_branch = _feature_worktree(repo, "abandoned")
    prs[abandoned_branch] = [{"number": 8, "state": "closed", "merged_at": None, "base": {"ref": "develop"}}]

    legacy, legacy_branch = _feature_worktree(repo, "legacy", managed=False)
    prs[legacy_branch] = [_merge(repo, legacy_branch, 9)]

    detached = tmp_path / "wt-detached"
    _git(["worktree", "add", "-q", "--detach", str(detached), "develop"], repo)

    before = _state(repo)
    verdicts = _verdicts(repo, _lookup(prs), current=current.resolve())
    assert _state(repo) == before

    expected = {
        repo: (KEEP, "primary clone"),
        merged: (REMOVE, "merged via PR #1"),
        untracked: (KEEP, "untracked"),
        modified: (KEEP, "uncommitted"),
        unpushed: (KEEP, "unintegrated post-merge commits"),
        locked: (KEEP, "locked"),
        current: (KEEP, "current worktree"),
        active: (KEEP, "No PRs found"),
        open_pr: (KEEP, "No merged PR"),
        abandoned: (ABANDONED, "closed unmerged"),
        legacy: (AMBIGUOUS, "legacy"),
        detached: (AMBIGUOUS, "detached"),
    }
    assert set(verdicts) == {path.resolve() for path in expected}
    for path, (kind, reason) in expected.items():
        verdict = verdicts[path.resolve()]
        assert verdict.verdict == kind, (path, verdict.reason)
        assert reason in verdict.reason, (path, verdict.reason)
    assert verdicts[merged.resolve()].branch == merged_branch
    assert format_summary(list(verdicts.values())) == "Summary: 12 worktrees: remove=1 keep=8 abandoned=1 ambiguous=2"


def test_renamed_branch_worktree_keeps_its_managed_verdict(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt, branch = _feature_worktree(repo, "before-rename")
    prs = {"feat/after-rename": []}
    prs["feat/after-rename"] = [_merge(repo, branch, 21)]
    _git(["branch", "-m", branch, "feat/after-rename"], wt)

    verdict = _verdicts(repo, _lookup(prs))[wt.resolve()]

    assert verdict.verdict == REMOVE, verdict.reason
    assert verdict.branch == "feat/after-rename"


def test_switching_to_another_branch_is_not_treated_as_a_rename(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt, branch = _feature_worktree(repo, "switched")
    prs = {branch: [_merge(repo, branch, 22)], "feat/other": [_merge(repo, branch, 23)]}
    _git(["switch", "-q", "-c", "feat/other"], wt)

    verdict = _verdicts(repo, _lookup(prs))[wt.resolve()]

    assert verdict.verdict == AMBIGUOUS
    assert "malformed" in verdict.reason


def test_closed_unmerged_worktree_is_never_removed_by_apply(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt, branch = _feature_worktree(repo, "abandoned-only")
    prs = {branch: [{"number": 30, "state": "closed", "merged_at": None, "base": {"ref": "develop"}}]}

    verdict = _verdicts(repo, _lookup(prs))[wt.resolve()]
    assert verdict.verdict == ABANDONED
    assert not list(remove_worktrees([verdict], repo, SLUG, _lookup(prs)))
    assert wt.exists() and _branch_exists(repo, branch)


def test_undecidable_pr_evidence_is_ambiguous(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    failing, failing_branch = _feature_worktree(repo, "lookup-fails")
    raising, raising_branch = _feature_worktree(repo, "lookup-raises")
    for branch, number in ((failing_branch, 1), (raising_branch, 2)):
        _merge(repo, branch, number)

    def lookup(branch: str):
        if branch == raising_branch:
            raise RuntimeError("gh exploded")
        return [], "GitHub PR listing failed: HTTP Error 502"

    verdicts = _verdicts(repo, lookup)

    assert verdicts[failing.resolve()].verdict == AMBIGUOUS
    assert "HTTP Error 502" in verdicts[failing.resolve()].reason
    assert verdicts[raising.resolve()].verdict == AMBIGUOUS
    assert "gh exploded" in verdicts[raising.resolve()].reason


def test_apply_removes_only_remove_verdicts(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    prs: dict[str, list[dict[str, Any]]] = {}
    first, first_branch = _feature_worktree(repo, "first")
    prs[first_branch] = [_merge(repo, first_branch, 1)]
    second, second_branch = _feature_worktree(repo, "second")
    prs[second_branch] = [_merge(repo, second_branch, 2)]
    dirty, dirty_branch = _feature_worktree(repo, "dirty")
    prs[dirty_branch] = [_merge(repo, dirty_branch, 3)]
    (dirty / "scratch.txt").write_text("scratch\n", encoding="utf-8")
    legacy, legacy_branch = _feature_worktree(repo, "legacy", managed=False)
    prs[legacy_branch] = [_merge(repo, legacy_branch, 4)]
    lookup = _lookup(prs)

    verdicts = list(_verdicts(repo, lookup).values())
    outcomes = list(remove_worktrees(verdicts, repo, SLUG, lookup))

    assert sorted((Path(o.path), o.status) for o in outcomes) == sorted(
        [(first.resolve(), "removed"), (second.resolve(), "removed")]
    )
    assert not first.exists() and not _branch_exists(repo, first_branch)
    assert not second.exists() and not _branch_exists(repo, second_branch)
    assert (dirty / "scratch.txt").exists() and _branch_exists(repo, dirty_branch)
    assert legacy.exists() and _branch_exists(repo, legacy_branch)
    assert repo.exists()


def test_remove_refuses_a_verdict_other_than_remove(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt, branch = _feature_worktree(repo, "kept")
    prs = {branch: [_merge(repo, branch, 1)]}
    head = _git(["rev-parse", "HEAD"], wt)
    kept = ReapVerdict(verdict=KEEP, path=str(wt.resolve()), branch=branch, head=head, reason="owner kept it")

    outcome = remove_worktree(kept, repo, SLUG, _lookup(prs))

    assert outcome.status == "failed"
    assert wt.exists() and _branch_exists(repo, branch)


def test_apply_reevaluates_and_continues_past_a_candidate_that_changed(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    prs: dict[str, list[dict[str, Any]]] = {}
    dirtied, dirtied_branch = _feature_worktree(repo, "dirtied")
    prs[dirtied_branch] = [_merge(repo, dirtied_branch, 1)]
    moved, moved_branch = _feature_worktree(repo, "moved")
    prs[moved_branch] = [_merge(repo, moved_branch, 2)]
    clean, clean_branch = _feature_worktree(repo, "clean")
    prs[clean_branch] = [_merge(repo, clean_branch, 3)]
    lookup = _lookup(prs)

    verdicts = _verdicts(repo, lookup)
    assert {verdicts[p.resolve()].verdict for p in (dirtied, moved, clean)} == {REMOVE}

    (dirtied / "new-work.txt").write_text("unsaved\n", encoding="utf-8")
    (moved / "more.txt").write_text("more\n", encoding="utf-8")
    _git(["add", "more.txt"], moved)
    _git(["commit", "-q", "-m", "keep working"], moved)

    outcomes = {Path(o.path): o for o in remove_worktrees(verdicts.values(), repo, SLUG, lookup)}

    assert outcomes[dirtied.resolve()].status == "failed"
    assert "re-evaluation held" in outcomes[dirtied.resolve()].detail
    assert (dirtied / "new-work.txt").exists() and _branch_exists(repo, dirtied_branch)
    assert outcomes[moved.resolve()].status == "failed"
    assert (moved / "more.txt").exists() and _branch_exists(repo, moved_branch)
    assert outcomes[clean.resolve()].status == "removed"
    assert not clean.exists() and not _branch_exists(repo, clean_branch)


def test_reused_branch_name_at_develop_tip_is_not_removed(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    old, branch = _feature_worktree(repo, "reused")
    old_pr = _merge(repo, branch, 1)
    _git(["worktree", "remove", str(old)], repo)
    _git(["branch", "-D", branch], repo)

    fresh = tmp_path / "wt-reused-again"
    _git(["worktree", "add", "-q", "-b", branch, str(fresh), "develop"], repo)
    init_metadata(fresh, branch=branch, base_ref="origin/develop", base_oid=_git(["rev-parse", "develop"], repo))
    lookup = _lookup({branch: [old_pr]})

    verdict = _verdicts(repo, lookup)[fresh.resolve()]
    assert verdict.verdict == KEEP
    assert "possible reuse of branch name" in verdict.reason

    forced = ReapVerdict(verdict=REMOVE, path=verdict.path, branch=branch, head=verdict.head, reason="forced")
    outcome = remove_worktree(forced, repo, SLUG, lookup)
    assert outcome.status == "failed"
    assert "possible reuse of branch name" in outcome.detail
    assert fresh.exists() and _branch_exists(repo, branch)


def test_merged_branch_with_another_open_pr_is_kept(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt, branch = _feature_worktree(repo, "reopened")
    open_pr = {"number": 9, "state": "open", "merged_at": None, "base": {"ref": "develop"}}
    lookup = _lookup({branch: [_merge(repo, branch, 1), open_pr]})

    verdict = _verdicts(repo, lookup)[wt.resolve()]
    assert verdict.verdict == KEEP
    assert "open PR #9" in verdict.reason

    forced = ReapVerdict(verdict=REMOVE, path=verdict.path, branch=branch, head=verdict.head, reason="forced")
    outcome = remove_worktree(forced, repo, SLUG, lookup)
    assert outcome.status == "failed"
    assert "open PR #9" in outcome.detail
    assert wt.exists() and _branch_exists(repo, branch)


def test_each_target_branch_is_refreshed_once_per_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path / "repo")
    prs: dict[str, list[dict[str, Any]]] = {}
    for number, name in enumerate(("one", "two", "three"), start=1):
        _, branch = _feature_worktree(repo, name)
        prs[branch] = [_merge(repo, branch, number)]
    refreshed: list[str] = []
    real_refresh = reap.refresh_target_ref

    def counting_refresh(base: str, root: Path) -> str | None:
        refreshed.append(base)
        return real_refresh(base, root)

    monkeypatch.setattr(reap, "refresh_target_ref", counting_refresh)
    verdicts = _verdicts(repo, _lookup(prs))

    assert [v.verdict for v in verdicts.values()].count(REMOVE) == 3
    assert refreshed == ["develop"]


def _cli_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, live_prs: bool) -> tuple[Path, Path, str, dict]:
    repo = _init_repo(tmp_path / "repo")
    wt, branch = _feature_worktree(repo, "cli")
    prs = {branch: [_merge(repo, branch, 1)]}
    monkeypatch.chdir(repo)
    monkeypatch.setattr(reap, "build_batch_pr_lookup", lambda root, slug, branches: _lookup(prs))
    monkeypatch.setattr(finish, "resolve_github_token", lambda: None)
    monkeypatch.setattr(finish, "get_remote_repository_slug", lambda root: None)
    monkeypatch.setattr(finish, "resolve_repository_identity", lambda *a, **k: (1, SLUG, None))
    live = prs if live_prs else {}
    monkeypatch.setattr(finish, "fetch_prs_for_branch", lambda owner, name, b, rid, tok: (live.get(b, []), None))
    return repo, wt, branch, prs


def test_cli_dry_run_leaves_the_candidate_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, wt, branch, _ = _cli_repo(tmp_path, monkeypatch, live_prs=True)

    assert reap.main(["--repo", SLUG]) == 0

    out = capsys.readouterr().out
    assert f"remove    {wt.resolve()}  {branch}  merged via PR #1" in out
    assert "Summary: 2 worktrees: remove=1 keep=1 abandoned=0 ambiguous=0" in out
    assert wt.exists() and _branch_exists(repo, branch)


def test_cli_apply_removes_the_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, wt, branch, _ = _cli_repo(tmp_path, monkeypatch, live_prs=True)

    assert reap.main(["--apply", "--repo", SLUG]) == 0

    out = capsys.readouterr().out
    assert f"removed   {wt.resolve()}  {branch}" in out
    assert "Applied: removed=1 not_removed=0" in out
    assert not wt.exists() and not _branch_exists(repo, branch)


def test_cli_apply_returns_nonzero_when_reevaluation_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, wt, branch, _ = _cli_repo(tmp_path, monkeypatch, live_prs=False)

    assert reap.main(["--apply", "--repo", SLUG]) == 1

    out = capsys.readouterr().out
    assert f"failed    {wt.resolve()}  {branch}  re-evaluation held: No PRs found" in out
    assert wt.exists() and _branch_exists(repo, branch)


def test_cli_lookup_error_is_ambiguous_and_never_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, wt, branch, _ = _cli_repo(tmp_path, monkeypatch, live_prs=True)
    monkeypatch.setattr(
        reap, "build_batch_pr_lookup", lambda root, slug, branches: lambda b: ([], "GitHub PR listing failed: 502")
    )

    assert reap.main(["--apply", "--repo", SLUG]) == 0

    out = capsys.readouterr().out
    assert f"ambiguous {wt.resolve()}  {branch}  GitHub PR listing failed: 502" in out
    assert "Applied: removed=0 not_removed=0" in out
    assert wt.exists() and _branch_exists(repo, branch)


def test_batch_lookup_reports_identity_and_listing_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path / "repo")
    monkeypatch.setattr(reap, "resolve_github_token", lambda: None)
    monkeypatch.setattr(reap, "resolve_repository_identity", lambda *a, **k: (None, None, "HTTP 404 Not Found"))
    lookup = build_batch_pr_lookup(repo, SLUG, {"feat/a"})
    assert lookup("feat/a") == ([], "Failed to resolve repository identity for PR verification: HTTP 404 Not Found")

    monkeypatch.setattr(reap, "resolve_repository_identity", lambda *a, **k: (1, SLUG, None))
    monkeypatch.setattr(reap, "fetch_prs_for_branches", lambda *a: ({}, "PR listing pagination truncated"))
    lookup = build_batch_pr_lookup(repo, SLUG, {"feat/a"})
    assert lookup("feat/a") == ([], "GitHub PR listing failed: PR listing pagination truncated")

    listed = {"feat/a": [{"number": 7}], "feat/b": []}
    monkeypatch.setattr(reap, "fetch_prs_for_branches", lambda *a: (listed, None))
    lookup = build_batch_pr_lookup(repo, SLUG, {"feat/a", "feat/b"})
    assert lookup("feat/a") == ([{"number": 7}], None)
    assert lookup("feat/b") == ([], None)

    with pytest.raises(ReapError, match="Invalid repository slug"):
        build_batch_pr_lookup(repo, "no-slash", {"feat/a"})


def _release_line(repo: Path, line: str = "release/0.5.x") -> None:
    _git(["branch", line, "develop"], repo)
    _git(["push", "-q", "origin", line], repo)


def _merge_into(repo: Path, line: str, branch: str, number: int) -> dict[str, Any]:
    tip = _git(["rev-parse", f"refs/heads/{branch}"], repo)
    _git(["checkout", "-q", line], repo)
    _git(["merge", "-q", "--no-ff", "-m", f"Merge PR #{number}", branch], repo)
    merge_oid = _git(["rev-parse", "HEAD"], repo)
    _git(["push", "-q", "origin", line], repo)
    _git(["checkout", "-q", "develop"], repo)
    return {
        "number": number,
        "state": "closed",
        "merged_at": "2026-11-17T00:00:00Z",
        "base": {"ref": line},
        "head": {"sha": tip},
        "merge_commit_sha": merge_oid,
        "_historical_head_sha": tip,
    }


def test_release_line_base_is_accepted(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _release_line(repo)
    wt, branch = _feature_worktree(repo, "line")
    prs = {branch: [_merge_into(repo, "release/0.5.x", branch, 4249)]}

    verdict = _verdicts(repo, _lookup(prs))[wt.resolve()]

    assert verdict.verdict == REMOVE, verdict.reason
    assert "into 'release/0.5.x'" in verdict.reason


def test_release_line_merge_commit_must_be_reachable_from_the_line(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _release_line(repo)
    wt, branch = _feature_worktree(repo, "line-unreachable")
    pr = _merge_into(repo, "release/0.5.x", branch, 4250)
    (repo / "develop-only.txt").write_text("develop\n", encoding="utf-8")
    _git(["add", "develop-only.txt"], repo)
    _git(["commit", "-q", "-m", "develop only"], repo)
    _git(["push", "-q", "origin", "develop"], repo)
    pr["merge_commit_sha"] = _git(["rev-parse", "develop"], repo)

    verdict = _verdicts(repo, _lookup({branch: [pr]}))[wt.resolve()]

    assert verdict.verdict == AMBIGUOUS
    assert "not reachable from 'release/0.5.x'" in verdict.reason


@pytest.mark.parametrize("base", ["release/foo", "feat/other-base"])
def test_non_release_line_base_is_still_held(tmp_path: Path, base: str) -> None:
    repo = _init_repo(tmp_path / "repo")
    _release_line(repo, base)
    wt, branch = _feature_worktree(repo, "odd-base")
    prs = {branch: [_merge_into(repo, base, branch, 4251)]}

    verdict = _verdicts(repo, _lookup(prs))[wt.resolve()]

    assert verdict.verdict == AMBIGUOUS
    assert "not a structural integration branch" in verdict.reason


def _detached_worktree(repo: Path, name: str, rev: str, *, managed: bool = True) -> Path:
    wt = repo.parent / f"wt-{name}"
    _git(["worktree", "add", "-q", "--detach", str(wt), rev], repo)
    _git(["config", "user.email", "test@example.com"], wt)
    _git(["config", "user.name", "BenchBox Test"], wt)
    if managed:
        init_metadata(
            wt, branch=f"feat/{name}", base_ref="origin/develop", base_oid=_git(["rev-parse", "develop"], repo)
        )
    return wt


def test_detached_head_integrated_into_develop_is_removed(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt = _detached_worktree(repo, "det-ok", "develop")

    verdict = _verdicts(repo, _lookup({}))[wt.resolve()]

    assert verdict.verdict == REMOVE, verdict.reason
    assert verdict.branch is None

    refs_before = _git(["for-each-ref"], repo)
    outcomes = list(remove_worktrees([verdict], repo, SLUG, _lookup({})))
    assert [o.status for o in outcomes] == ["removed"]
    assert not wt.exists()
    assert _git(["for-each-ref"], repo) == refs_before


def test_detached_head_integrated_into_release_line_is_removed(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _release_line(repo)
    _git(["checkout", "-q", "release/0.5.x"], repo)
    (repo / "line.txt").write_text("line\n", encoding="utf-8")
    _git(["add", "line.txt"], repo)
    _git(["commit", "-q", "-m", "line only"], repo)
    _git(["push", "-q", "origin", "release/0.5.x"], repo)
    _git(["checkout", "-q", "develop"], repo)
    wt = _detached_worktree(repo, "det-line", "release/0.5.x")

    verdict = _verdicts(repo, _lookup({}))[wt.resolve()]

    assert verdict.verdict == REMOVE, verdict.reason


def test_detached_head_with_unintegrated_commit_is_never_removed(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt = _detached_worktree(repo, "det-work", "develop")
    (wt / "work.txt").write_text("work\n", encoding="utf-8")
    _git(["add", "work.txt"], wt)
    _git(["commit", "-q", "-m", "detached work"], wt)

    verdict = _verdicts(repo, _lookup({}))[wt.resolve()]

    assert verdict.verdict == AMBIGUOUS
    assert "detached HEAD" in verdict.reason


def test_detached_head_with_pushed_non_integration_ref_is_never_removed(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt = _detached_worktree(repo, "det-pushed", "develop")
    (wt / "work.txt").write_text("work\n", encoding="utf-8")
    _git(["add", "work.txt"], wt)
    _git(["commit", "-q", "-m", "detached work"], wt)
    _git(["push", "-q", "origin", "HEAD:refs/heads/feat/elsewhere"], wt)

    assert _verdicts(repo, _lookup({}))[wt.resolve()].verdict == AMBIGUOUS


@pytest.mark.parametrize("condition", ["dirty", "untracked", "locked", "unmanaged", "live_session", "controller"])
def test_detached_integrated_head_is_ambiguous_unless_every_condition_holds(tmp_path: Path, condition: str) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt = _detached_worktree(repo, "det-cond", "develop", managed=condition != "unmanaged")
    if condition == "dirty":
        (wt / "README.md").write_text("edited\n", encoding="utf-8")
    elif condition == "untracked":
        (wt / "scratch.txt").write_text("scratch\n", encoding="utf-8")
    elif condition == "locked":
        _git(["worktree", "lock", str(wt)], repo)
    elif condition == "live_session":
        lifecycle._write_owner(
            wt, {"session": "other-session", "pid": os.getpid(), "start": lifecycle.process_start(os.getpid()) or ""}
        )
    elif condition == "controller":
        _git(["config", "--worktree", "benchbox.worktree.controller-kind", "bossmode"], wt)

    verdict = _verdicts(repo, _lookup({}))[wt.resolve()]

    assert verdict.verdict == AMBIGUOUS, verdict.reason
    assert "detached HEAD" in verdict.reason
    outcome = remove_worktree(verdict, repo, SLUG, _lookup({}))
    assert outcome.status == "failed"
    assert wt.exists()


def test_detached_head_with_dead_owner_is_removed(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt = _detached_worktree(repo, "det-dead", "develop")
    lifecycle._write_owner(wt, {"session": "gone", "pid": 2**22 + 12345, "start": "never"})

    assert _verdicts(repo, _lookup({}))[wt.resolve()].verdict == REMOVE


def _origin(repo: Path) -> Path:
    return repo.parent / f"{repo.name}-origin.git"


def _commit_on_develop(repo: Path, name: str) -> str:
    (repo / f"{name}.txt").write_text(f"{name}\n", encoding="utf-8")
    _git(["add", f"{name}.txt"], repo)
    _git(["commit", "-q", "-m", name], repo)
    _git(["push", "-q", "origin", "develop"], repo)
    return _git(["rev-parse", "HEAD"], repo)


def _assert_held(repo: Path, wt: Path) -> None:
    verdict = _verdicts(repo, _lookup({}))[wt.resolve()]
    assert verdict.verdict == AMBIGUOUS, verdict.reason
    assert "detached HEAD" in verdict.reason
    assert remove_worktree(verdict, repo, SLUG, _lookup({})).status == "failed"
    assert wt.exists()


def _rewrite_on_origin(repo: Path, line: str, parent: str) -> str:
    _git(["checkout", "-q", "--detach", parent], repo)
    (repo / "rewritten.txt").write_text("rewritten\n", encoding="utf-8")
    _git(["add", "rewritten.txt"], repo)
    _git(["commit", "-q", "-m", "rewritten"], repo)
    rewritten = _git(["rev-parse", "HEAD"], repo)
    _git(["--git-dir", str(_origin(repo)), "fetch", "-q", str(repo), "HEAD"], repo)
    _git(["--git-dir", str(_origin(repo)), "update-ref", f"refs/heads/{line}", rewritten], repo)
    _git(["checkout", "-q", "develop"], repo)
    return rewritten


def _remote_refs(repo: Path) -> dict[str, str]:
    lines = _git(["for-each-ref", "--format=%(refname) %(objectname)"], repo).splitlines()
    return dict(line.split(" ", 1) for line in lines)


def test_rewritten_release_line_releases_only_heads_in_its_new_tip(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    line, tracking = "release/0.5.x", "refs/remotes/origin/release/0.5.x"
    _release_line(repo, line)
    _release_line(repo, "release/0.4.x")
    base = _git(["rev-parse", line], repo)
    _git(["checkout", "-q", line], repo)
    old_tip = _commit_on_develop_like(repo, "line-only", line)
    _git(["checkout", "-q", "develop"], repo)
    new_tip = _rewrite_on_origin(repo, line, base)
    in_new = _detached_worktree(repo, "det-new-tip", new_tip)
    in_old = _detached_worktree(repo, "det-old-tip", old_tip)
    before = _remote_refs(repo)
    assert before[tracking] == old_tip

    verdicts = _verdicts(repo, _lookup({}))

    assert verdicts[in_new.resolve()].verdict == REMOVE, verdicts[in_new.resolve()].reason
    assert _remote_refs(repo) == {**before, tracking: new_tip}
    _assert_held(repo, in_old)
    assert remove_worktree(verdicts[in_new.resolve()], repo, SLUG, _lookup({})).status == "removed"
    assert not in_new.exists()


def test_rewritten_develop_is_never_forced_over_its_tracking_ref(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    base = _git(["rev-parse", "develop"], repo)
    _commit_on_develop(repo, "develop-only")
    old_tip = _git(["rev-parse", "develop"], repo)
    wt = _detached_worktree(repo, "det-develop", _rewrite_on_origin(repo, "develop", base))
    before = _remote_refs(repo)
    assert before["refs/remotes/origin/develop"] == old_tip

    _assert_held(repo, wt)
    assert _remote_refs(repo) == before


def test_detached_head_is_held_when_its_commit_left_the_release_line_after_force_push(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _release_line(repo)
    base = _git(["rev-parse", "release/0.5.x"], repo)
    _git(["checkout", "-q", "release/0.5.x"], repo)
    line_commit = _commit_on_develop_like(repo, "line-only", "release/0.5.x")
    _git(["checkout", "-q", "develop"], repo)
    wt = _detached_worktree(repo, "det-force", line_commit)
    assert _verdicts(repo, _lookup({}))[wt.resolve()].verdict == REMOVE
    _git(["--git-dir", str(_origin(repo)), "update-ref", "refs/heads/release/0.5.x", base], repo)

    _assert_held(repo, wt)


def _commit_on_develop_like(repo: Path, name: str, branch: str) -> str:
    (repo / f"{name}.txt").write_text(f"{name}\n", encoding="utf-8")
    _git(["add", f"{name}.txt"], repo)
    _git(["commit", "-q", "-m", name], repo)
    _git(["push", "-q", "origin", branch], repo)
    return _git(["rev-parse", "HEAD"], repo)


def test_detached_head_is_held_when_the_release_branch_was_deleted_on_origin(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _release_line(repo)
    _git(["checkout", "-q", "release/0.5.x"], repo)
    line_commit = _commit_on_develop_like(repo, "line-only", "release/0.5.x")
    _git(["checkout", "-q", "develop"], repo)
    wt = _detached_worktree(repo, "det-deleted", line_commit)
    _git(["--git-dir", str(_origin(repo)), "branch", "-D", "release/0.5.x"], repo)

    _assert_held(repo, wt)


def test_detached_head_is_held_when_the_reflog_holds_an_unintegrated_commit(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt = _detached_worktree(repo, "det-reflog", "develop")
    develop_oid = _git(["rev-parse", "develop"], repo)
    (wt / "w.txt").write_text("w\n", encoding="utf-8")
    _git(["add", "w.txt"], wt)
    _git(["commit", "-q", "-m", "W"], wt)
    _git(["checkout", "-q", "--detach", develop_oid], wt)

    _assert_held(repo, wt)


def test_detached_head_is_held_during_a_paused_bisect(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt = _detached_worktree(repo, "det-bisect", "develop")
    _git(["bisect", "start"], wt)

    _assert_held(repo, wt)


def test_detached_head_is_held_during_a_paused_interactive_rebase(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _commit_on_develop(repo, "second")
    _commit_on_develop(repo, "third")
    wt = _detached_worktree(repo, "det-rebase", "develop")
    env = {**os.environ, "GIT_SEQUENCE_EDITOR": "sed -i.bak s/^pick/edit/"}
    subprocess.run(["git", "rebase", "-q", "-i", "HEAD~1"], cwd=wt, check=True, env=env, capture_output=True)

    _assert_held(repo, wt)


@pytest.mark.parametrize(
    "name",
    [
        "data/precious",
        "__pycache__/notes",
        "data/quoted\nname",
        "benchbox.egg-info/key",
        ".venv/notes",
        ".import_linter_cache/local.json",
        "quality/sqlglot-typing/benchbox/local.py",
    ],
)
def test_merged_worktree_checks_individual_ignored_files_at_preview_and_apply(tmp_path: Path, name: str) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt, branch = _feature_worktree(repo, "ignored")
    lookup = _lookup({branch: [_merge(repo, branch, 85)]})
    (repo / ".git/info/exclude").write_text(
        "data/\n__pycache__/\nbenchbox.egg-info/\n.venv/\n.import_linter_cache/\nquality/sqlglot-typing/\n",
        encoding="utf-8",
    )
    for generated in ("__pycache__/x.pyc", "benchbox.egg-info/PKG-INFO"):
        path = wt / generated
        path.parent.mkdir()
        path.write_text("generated", encoding="utf-8")
    candidate = _verdicts(repo, lookup)[wt.resolve()]
    assert candidate.verdict == REMOVE
    precious = wt / name
    precious.parent.mkdir(parents=True, exist_ok=True)
    precious.write_text("unique", encoding="utf-8")
    assert _verdicts(repo, lookup)[wt.resolve()].verdict != REMOVE
    assert remove_worktree(candidate, repo, SLUG, lookup).status == "failed"
    assert precious.read_text(encoding="utf-8") == "unique"


def test_detached_head_is_held_with_an_ignored_data_file(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    (repo / ".gitignore").write_text("data/\n__pycache__/\n", encoding="utf-8")
    _git(["add", ".gitignore"], repo)
    _git(["commit", "-q", "-m", "ignore"], repo)
    _git(["push", "-q", "origin", "develop"], repo)
    wt = _detached_worktree(repo, "det-ignored", "develop")
    (wt / "__pycache__").mkdir()
    (wt / "__pycache__" / "x.pyc").write_text("c", encoding="utf-8")
    assert _verdicts(repo, _lookup({}))[wt.resolve()].verdict == REMOVE
    (wt / "data").mkdir()
    (wt / "data" / "x").write_text("precious\n", encoding="utf-8")

    _assert_held(repo, wt)


def test_detached_head_with_a_malformed_owner_record_is_held(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt = _detached_worktree(repo, "det-badowner", "develop")
    _git(["config", "--worktree", "benchbox.worktree.owner", "{not json"], wt)

    _assert_held(repo, wt)


def test_detached_apply_rechecks_after_the_preview(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt = _detached_worktree(repo, "det-toctou", "develop")
    head = _git(["rev-parse", "HEAD"], wt)
    res = finish.evaluate_finish_preview(wt.resolve(), head, repo, SLUG, pr_lookup=_lookup({}))
    assert res.status == "actionable"
    (wt / "late.txt").write_text("late\n", encoding="utf-8")

    removed, _, executed = finish.apply_finish_actions(res, repo)

    assert removed is False
    assert wt.exists()
    assert executed[-1]["action"] == "detached_recheck"
    assert "locked" not in _git(["worktree", "list", "--porcelain"], repo)


def test_detached_apply_cli_reports_a_removed_worktree_as_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt = _detached_worktree(repo, "det-cli", "develop")
    head = _git(["rev-parse", "HEAD"], wt)
    res = finish.evaluate_finish_preview(wt.resolve(), head, repo, SLUG, pr_lookup=_lookup({}))
    monkeypatch.setattr(finish, "evaluate_finish_preview", lambda **_: res)
    argv = ["worktree_finish.py", "--worktree-path", str(wt), "--expected-head-oid", head, "--repo-root", str(repo)]
    monkeypatch.setattr(sys, "argv", [*argv, "--apply"])

    assert finish.main() == 0
    assert not wt.exists()
    assert "Partial success" not in capsys.readouterr().err


def test_detached_apply_keeps_a_worktree_locked_after_the_preview(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt = _detached_worktree(repo, "det-lock", "develop")
    head = _git(["rev-parse", "HEAD"], wt)
    res = finish.evaluate_finish_preview(wt.resolve(), head, repo, SLUG, pr_lookup=_lookup({}))
    assert res.status == "actionable"
    _git(["worktree", "lock", "--reason", "owner keep", str(wt)], repo)

    removed, _, executed = finish.apply_finish_actions(res, repo)

    assert removed is False
    assert wt.exists()
    assert executed[-1]["action"] == "detached_recheck"
    assert "locked owner keep" in _git(["worktree", "list", "--porcelain"], repo)


def test_detached_worktree_without_a_head_reflog_is_held(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt = _detached_worktree(repo, "det-noreflog", "develop")
    head = _git(["rev-parse", "HEAD"], wt)
    (Path(_git(["rev-parse", "--absolute-git-dir"], wt)) / "logs" / "HEAD").unlink()

    res = finish.evaluate_finish_preview(wt.resolve(), head, repo, SLUG, pr_lookup=_lookup({}))

    assert res.status != "actionable"
    assert wt.exists()


DEAD_OWNER = {"session": "gone", "pid": 2**22 + 12345, "start": "never"}


def _idle_worktree(repo: Path, name: str) -> tuple[Path, str]:
    wt, branch = _feature_worktree(repo, name)
    lifecycle._write_owner(wt, DEAD_OWNER)
    return wt, branch


def _run_idle(repo: Path, monkeypatch: pytest.MonkeyPatch, *flags: str) -> int:
    monkeypatch.chdir(repo)
    monkeypatch.setattr(reap, "build_batch_pr_lookup", lambda *_: pytest.fail("idle mode must not query GitHub"))
    return reap.main(["--idle", *flags])


def test_idle_apply_removes_the_folder_and_keeps_unpublished_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt, branch = _idle_worktree(repo, "unpublished")
    tip = _git(["rev-parse", "HEAD"], wt)

    assert _run_idle(repo, monkeypatch) == 0
    assert wt.is_dir()
    assert _run_idle(repo, monkeypatch, "--apply") == 0

    assert not wt.exists()
    assert _git(["rev-parse", f"refs/heads/{branch}"], repo) == tip
    assert _git(["show", f"{branch}:unpublished.txt"], repo) == "unpublished"


def _record_hash(line: str) -> str:
    digest = hashlib.sha256(f"{line}\n".encode()).digest()
    return "sha256=" + base64.urlsafe_b64encode(digest).decode().rstrip("=")


def _with_generated_files(repo: Path, name: str) -> Path:
    archive = repo / "benchbox" / "_vendor" / "benchbox_sqlglot-1-py3-none-any.whl.zip"
    archive.parent.mkdir(parents=True)
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("benchbox/_vendor/sqlglot/time.py", "source\n")
    _git(["add", "benchbox"], repo)
    _git(["commit", "-q", "-m", "archive"], repo)
    wt, _ = _idle_worktree(repo, name)
    (repo / ".git" / "info" / "exclude").write_text(".venv/\n/quality/\n.import_linter_cache/\n", encoding="utf-8")
    packages = ".venv/lib/python3.12/site-packages"
    for path, text in {
        f"{packages}/tool/core.py": "code\n",
        f"{packages}/tool-1.dist-info/RECORD": (
            f"tool/core.py,{_record_hash('code')},5\n../../../bin/tool,{_record_hash('script')},7\ntool-1.dist-info/RECORD,,\n"
        ),
        ".venv/bin/tool": "script\n",
        ".venv/pyvenv.cfg": "home = x\n",
        ".import_linter_cache/benchbox.meta.json": "{}",
        "quality/sqlglot-typing/benchbox/_vendor/sqlglot/time.py": "source\n",
    }.items():
        (wt / path).parent.mkdir(parents=True, exist_ok=True)
        (wt / path).write_text(text, encoding="utf-8")
    return wt


def test_idle_mode_removes_a_worktree_holding_only_reproducible_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt = _with_generated_files(repo, "generated")

    assert _run_idle(repo, monkeypatch, "--apply") == 0
    assert not wt.exists()


@pytest.mark.parametrize(
    "stray",
    [
        ".venv/notes.md",
        ".venv/lib/python3.12/site-packages/tool/patch.py",
        ".venv/lib/python3.12/site-packages/tool/core.py",
        ".import_linter_cache/results.db",
        "quality/sqlglot-typing/notes.md",
        "quality/sqlglot-typing/benchbox/_vendor/sqlglot/time.py",
    ],
)
def test_idle_mode_holds_a_file_added_or_edited_inside_a_generated_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stray: str
) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt = _with_generated_files(repo, "stray")
    (wt / stray).write_text("mine\n", encoding="utf-8")

    assert _run_idle(repo, monkeypatch, "--apply") == 0
    assert (wt / stray).read_text(encoding="utf-8") == "mine\n"


@pytest.mark.parametrize("edited", [None, "_vendor/sqlglot/time.py", "__init__.py"])
def test_idle_mode_accepts_an_outdated_typing_copy_only_when_unedited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edited: str | None
) -> None:
    repo = _init_repo(tmp_path / "repo")
    vendor = repo / "benchbox" / "_vendor"
    vendor.mkdir(parents=True)
    for version in ("1", "2"):
        for outdated in vendor.glob("*.zip"):
            outdated.unlink()
        with zipfile.ZipFile(vendor / f"benchbox_sqlglot-{version}-py3-none-any.whl.zip", "w") as bundle:
            bundle.writestr("benchbox/_vendor/sqlglot/_version.py", f"__version__ = '{version}'\n")
            bundle.writestr("benchbox/_vendor/sqlglot/time.py", f"source {version}\n")
        (repo / "benchbox" / "__init__.py").write_text(f"release {version}\n", encoding="utf-8")
        _git(["add", "--all", "benchbox"], repo)
        _git(["commit", "-q", "-m", f"wheel {version}"], repo)
    wt, _ = _idle_worktree(repo, "outdated")
    (repo / ".git" / "info" / "exclude").write_text("/quality/\n", encoding="utf-8")
    copy = wt / "quality" / "sqlglot-typing" / "benchbox"
    (copy / "_vendor" / "sqlglot").mkdir(parents=True)
    (copy / "_vendor" / "sqlglot" / "_version.py").write_text("__version__ = '1'\n", encoding="utf-8")
    (copy / "_vendor" / "sqlglot" / "time.py").write_text("source 1\n", encoding="utf-8")
    (copy / "__init__.py").write_text("release 1\n", encoding="utf-8")
    if edited:
        (copy / edited).write_text("mine\n", encoding="utf-8")

    assert _run_idle(repo, monkeypatch, "--apply") == 0
    assert wt.exists() is bool(edited)


def test_idle_mode_accepts_a_typing_copy_of_a_file_that_a_merge_combined(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    package = repo / "benchbox" / "__init__.py"
    package.parent.mkdir()
    lines = [f"line {number}\n" for number in range(20)]

    def commit(first: str, last: str) -> None:
        package.write_text("".join([first, *lines, last]), encoding="utf-8")
        _git(["add", "benchbox"], repo)
        _git(["commit", "-q", "-m", "package"], repo)

    commit("a\n", "a\n")
    trunk = _git(["symbolic-ref", "--short", "HEAD"], repo)
    _git(["checkout", "-q", "-b", "side"], repo)
    commit("b\n", "a\n")
    _git(["checkout", "-q", trunk], repo)
    commit("a\n", "b\n")
    _git(["merge", "-q", "--no-edit", "side"], repo)
    wt, _ = _idle_worktree(repo, "merged-package")
    (repo / ".git" / "info" / "exclude").write_text("/quality/\n", encoding="utf-8")
    copy = wt / "quality" / "sqlglot-typing" / "benchbox" / "__init__.py"
    copy.parent.mkdir(parents=True)
    copy.write_bytes(package.read_bytes())

    assert package.read_text(encoding="utf-8") == "".join(["b\n", *lines, "b\n"])
    assert _run_idle(repo, monkeypatch, "--apply") == 0
    assert not wt.exists()


def test_idle_mode_holds_an_installed_file_replaced_by_a_link(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt = _with_generated_files(repo, "linked")
    installed = wt / ".venv/lib/python3.12/site-packages/tool/core.py"
    installed.unlink()
    (tmp_path / "elsewhere.py").write_text("code\n", encoding="utf-8")
    installed.symlink_to(tmp_path / "elsewhere.py")

    assert _run_idle(repo, monkeypatch, "--apply") == 0
    assert installed.is_symlink()


@pytest.mark.parametrize(
    "condition",
    [
        "untracked",
        "modified",
        "ignored",
        "ignored-sibling",
        "locked",
        "detached",
        "live",
        "unowned",
        "malformed",
        "merging",
        "picking",
        "batch",
        "hidden",
        "controller",
    ],
)
def test_idle_mode_holds_anything_that_could_lose_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, condition: str
) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt, _ = _idle_worktree(repo, "held")
    git_dir = Path(_git(["rev-parse", "--absolute-git-dir"], wt))
    if condition == "untracked":
        (wt / "notes.md").write_text("notes\n", encoding="utf-8")
    elif condition == "modified":
        (wt / "held.txt").write_text("edited\n", encoding="utf-8")
    elif condition.startswith("ignored"):
        name = "data.db" if condition == "ignored" else "quality/sqlglot-typing/notes.db"
        (repo / ".git" / "info" / "exclude").write_text("*.db\n", encoding="utf-8")
        (wt / name).parent.mkdir(parents=True, exist_ok=True)
        (wt / name).write_text("precious\n", encoding="utf-8")
    elif condition == "locked":
        _git(["worktree", "lock", str(wt)], repo)
    elif condition == "detached":
        _git(["checkout", "-q", "--detach"], wt)
    elif condition == "live":
        start = lifecycle.process_start(os.getpid())
        lifecycle._write_owner(wt, {"session": "running", "pid": os.getpid(), "start": start})
    elif condition == "unowned":
        _git(["config", "--worktree", "--unset-all", "benchbox.worktree.owner"], wt)
    elif condition == "malformed":
        _git(["config", "--worktree", "benchbox.worktree.owner", "{not json"], wt)
    elif condition == "batch":
        _git(["config", "--worktree", "benchbox.batch.role", "member"], wt)
    elif condition == "hidden":
        _git(["update-index", "--assume-unchanged", "held.txt"], wt)
        (wt / "held.txt").write_text("edited\n", encoding="utf-8")
    elif condition == "controller":
        _git(["config", "--worktree", "benchbox.worktree.controller-id", "run-1"], wt)
    elif condition == "picking":
        (git_dir / "sequencer").mkdir()
    else:
        (git_dir / "MERGE_HEAD").write_text(_git(["rev-parse", "HEAD"], wt) + "\n", encoding="utf-8")

    assert _run_idle(repo, monkeypatch, "--apply") == 0
    assert wt.is_dir()


def _batch_worktree(repo: Path, role: str) -> tuple[Path, str]:
    wt, branch = _idle_worktree(repo, f"batch-{role}")
    _git(["config", "--worktree", "benchbox.batch.id", "stopped-batch"], wt)
    _git(["config", "--worktree", "benchbox.batch.role", role], wt)
    return wt, branch


@pytest.mark.parametrize("role", ["integration", "member"])
def test_idle_apply_retires_an_aborted_batch_worktree_and_keeps_its_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt, branch = _batch_worktree(repo, role)
    tip = _git(["rev-parse", branch], repo)
    monkeypatch.setattr(
        reap, "read_batch_lifecycle", lambda batch_id: "aborted" if batch_id == "stopped-batch" else "active"
    )

    assert _run_idle(repo, monkeypatch) == 0
    assert wt.is_dir()
    assert _run_idle(repo, monkeypatch, "--apply") == 0
    assert not wt.exists()
    assert _git(["rev-parse", branch], repo) == tip


@pytest.mark.parametrize("state", ["active", "completed", None, "unreadable"])
def test_idle_mode_leaves_other_batch_worktrees_to_the_leader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str | None
) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt, _ = _batch_worktree(repo, "member")

    def read(_batch_id: str) -> str | None:
        if state == "unreadable":
            raise reap.LandingError("tracker is offline")
        return state

    monkeypatch.setattr(reap, "read_batch_lifecycle", read)

    assert _run_idle(repo, monkeypatch, "--apply") == 0
    assert wt.is_dir()


@pytest.mark.parametrize("loss", ["dirty", "locked", "detached", "live", "ignored"])
def test_an_aborted_batch_does_not_bypass_the_other_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, loss: str
) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt, _ = _batch_worktree(repo, "member")
    monkeypatch.setattr(reap, "read_batch_lifecycle", lambda _: "aborted")
    if loss == "dirty":
        (wt / "notes.txt").write_text("unsaved\n", encoding="utf-8")
    elif loss == "locked":
        _git(["worktree", "lock", str(wt)], repo)
    elif loss == "detached":
        _git(["checkout", "-q", "--detach"], wt)
    elif loss == "live":
        start = lifecycle.process_start(os.getpid())
        lifecycle._write_owner(wt, {"session": "working", "pid": os.getpid(), "start": start})
    else:
        (repo / ".git" / "info" / "exclude").write_text("*.db\n", encoding="utf-8")
        (wt / "batch.db").write_text("precious\n", encoding="utf-8")

    _run_idle(repo, monkeypatch, "--apply")
    assert wt.is_dir()


def test_idle_removal_rereads_the_batch_state_after_the_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt, _ = _batch_worktree(repo, "member")
    entry = next(e for e in list_worktree_entries(repo) if Path(e["worktree"]).resolve() == wt.resolve())
    monkeypatch.setattr(reap, "read_batch_lifecycle", lambda _: "aborted")
    preview = reap.classify_idle_worktree(entry, repo.resolve(), None)
    assert preview.verdict == REMOVE
    monkeypatch.setattr(reap, "read_batch_lifecycle", lambda _: "active")

    assert reap.remove_idle_worktree(preview, repo, None).status == "failed"
    assert wt.is_dir()


@pytest.mark.parametrize("change", ["ignored", "commit"])
def test_idle_removal_rechecks_after_the_preview(tmp_path: Path, change: str) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt, _ = _idle_worktree(repo, "late")
    entry = next(e for e in list_worktree_entries(repo) if Path(e["worktree"]).resolve() == wt.resolve())
    preview = reap.classify_idle_worktree(entry, repo.resolve(), None)
    assert preview.verdict == REMOVE
    if change == "ignored":
        (repo / ".git" / "info" / "exclude").write_text("*.db\n", encoding="utf-8")
        (wt / "late.db").write_text("precious\n", encoding="utf-8")
    else:
        _git(["commit", "-q", "--allow-empty", "-m", "late"], wt)

    assert reap.remove_idle_worktree(preview, repo, None).status == "failed"
    assert wt.is_dir()


def test_idle_removal_waits_for_a_session_that_is_claiming_the_worktree(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt, _ = _idle_worktree(repo, "claimed")
    entry = next(e for e in list_worktree_entries(repo) if Path(e["worktree"]).resolve() == wt.resolve())
    preview = reap.classify_idle_worktree(entry, repo.resolve(), None)
    results: list[reap.RemovalOutcome] = []
    removal = threading.Thread(target=lambda: results.append(reap.remove_idle_worktree(preview, repo, None)))
    start = lifecycle.process_start(os.getpid())

    with lifecycle.worktree_lock(wt):
        removal.start()
        removal.join(timeout=2)
        lifecycle._write_owner(wt, {"session": "claiming", "pid": os.getpid(), "start": start})
    removal.join(timeout=30)

    assert [result.status for result in results] == ["failed"]
    assert wt.is_dir()


def test_idle_mode_holds_commits_made_off_the_branch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt, branch = _idle_worktree(repo, "wandered")
    _git(["checkout", "-q", "--detach"], wt)
    _git(["commit", "-q", "--allow-empty", "-m", "made off the branch"], wt)
    _git(["checkout", "-q", branch], wt)

    assert _run_idle(repo, monkeypatch, "--apply") == 0
    assert wt.is_dir()


def test_idle_mode_accepts_an_amended_commit_that_the_branch_history_keeps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt, branch = _idle_worktree(repo, "amended")
    before = _git(["rev-parse", "HEAD"], wt)
    _git(["commit", "-q", "--amend", "-m", "reworded"], wt)

    assert _run_idle(repo, monkeypatch, "--apply") == 0
    assert not wt.exists()
    assert before in _git(["reflog", "show", "--format=%H", branch], repo).split()


@pytest.mark.parametrize("damage", ["manifest", "archive"])
def test_idle_mode_holds_only_the_worktree_with_unreadable_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    repo = _init_repo(tmp_path / "repo")
    damaged = _with_generated_files(repo, "damaged")
    healthy, _ = _idle_worktree(repo, "healthy")
    if damage == "manifest":
        manifest = damaged / ".venv/lib/python3.12/site-packages/tool-1.dist-info/RECORD"
        manifest.write_bytes(b"\xff\xfe,,\n")
    else:
        archive = next(damaged.glob("benchbox/_vendor/*.zip"))
        archive.write_bytes(b"not an archive")
        _git(["commit", "-q", "-am", "damage"], damaged)

    assert _run_idle(repo, monkeypatch, "--apply") == 0
    assert damaged.is_dir()
    assert not healthy.exists()


def test_idle_mode_holds_a_worktree_a_process_is_working_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt, _ = _idle_worktree(repo, "occupied")
    (wt / "inside").mkdir()
    occupant = subprocess.Popen([sys.executable, "-c", "input()"], cwd=wt / "inside", stdin=subprocess.PIPE)
    try:
        assert _run_idle(repo, monkeypatch, "--apply") == 0
        assert wt.is_dir()
    finally:
        occupant.communicate(b"\n")

    (wt / "inside").rmdir()
    assert _run_idle(repo, monkeypatch, "--apply") == 0
    assert not wt.exists()


def test_idle_mode_holds_a_controller_hidden_by_a_damaged_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    wt, _ = _idle_worktree(repo, "controlled")
    _git(["config", "--worktree", "benchbox.worktree.base-oid", "damaged"], wt)

    assert _run_idle(repo, monkeypatch, "--apply") == 0
    assert wt.is_dir()


def test_process_scan_skips_hidden_processes_but_not_other_errors(tmp_path: Path) -> None:
    for name in ("self", "123", "456"):
        (tmp_path / name).mkdir()
    (tmp_path / "456" / "cwd").symlink_to(tmp_path)
    hidden = tmp_path / "123"
    hidden.chmod(0)
    try:
        assert reap._process_folders(tmp_path) == [tmp_path]
    finally:
        hidden.chmod(0o700)

    (hidden / "cwd").write_text("not a link", encoding="utf-8")
    with pytest.raises(OSError):
        reap._process_folders(tmp_path)
