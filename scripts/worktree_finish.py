#!/usr/bin/env python3

from __future__ import annotations

import argparse
import dataclasses
import datetime
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from _project.scripts.worktree_audit import (
    _parse_worktree_porcelain_entries,
    are_descendants_integrated,
    fetch_pr,
    fetch_prs_for_branch,
    get_primary_clone_path,
    get_ref_commit_sha,
    get_remote_repository_slug,
    is_ancestor,
    is_pr_merged,
    is_release_line,
    is_structural_base,
    resolve_github_token,
    resolve_repository_identity,
)
from scripts.branch_prune_merged import (
    PruneError,
    RepositoryIdentity as BranchPruneRepositoryIdentity,
    branch_retention_reason,
    delete_local_branch,
    get_historical_head_at_merge,
)
from scripts.worktree_lifecycle_metadata import (
    MetadataError,
    WorktreeLifecycleMetadata,
    read_metadata,
    removal_hold,
    worktree_lock,
)

HEX_40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
TOOL_TEMP_UNTRACKED_RE = re.compile(r"^\.tmp/duckdb_temp_(?:storage|attach)[^/]*$")

PrLookup = Callable[[str], Tuple[List[Dict[str, Any]], Optional[str]]]
TargetRefresher = Callable[[str], Optional[str]]


class FinishError(RuntimeError):
    pass


@dataclasses.dataclass(frozen=True)
class FinishPreviewResult:
    target_path: str
    branch: Optional[str]
    current_head: Optional[str]
    expected_head: str
    status: str
    hold_reason: Optional[str]
    hold_code: Optional[str]
    provenance_state: str
    owner_state: str
    controller_kind: Optional[str]
    controller_id: Optional[str]
    manual_released: bool
    clean: bool
    locked: bool
    detached: bool
    pr_number: Optional[int]
    pr_base: Optional[str]
    merged_head: Optional[str]
    pr_merged: bool
    merge_commit_reachable: bool
    proposed_actions: List[Dict[str, str]]
    timestamp: str
    open_pr_numbers: Tuple[int, ...] = ()
    unpublished: bool = False
    remote_refs: Tuple[str, ...] = ()
    tool_temp_files: Tuple[str, ...] = ()
    keep_branch: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)


def apply_finish_actions(
    res: FinishPreviewResult,
    repo_root: Path,
) -> Tuple[bool, Optional[str], List[Dict[str, str]]]:
    if res.status != "actionable" or not (res.branch or res.detached):
        return False, None, []
    try:
        with worktree_lock(Path(res.target_path)):
            return _finish_locked(res, repo_root)
    except MetadataError as exc:
        return False, None, [{"action": "ownership_lock", "command": res.target_path, "outcome": str(exc)}]


def _finish_locked(res: FinishPreviewResult, repo_root: Path) -> Tuple[bool, Optional[str], List[Dict[str, str]]]:
    executed: List[Dict[str, str]] = []
    code, common_dir, stderr = _run_git(["rev-parse", "--git-common-dir"], repo_root)
    if code != 0:
        executed.append(
            {
                "action": "resolve_common_dir",
                "command": "git rev-parse --git-common-dir",
                "outcome": f"failed: {stderr} - no mutation performed",
            }
        )
        return False, None, executed
    git_cwd = Path(common_dir) if Path(common_dir).is_absolute() else repo_root / common_dir
    if res.detached:
        code, current_tip, _ = _run_git(["rev-parse", "HEAD"], Path(res.target_path))
        command = f"git -C {res.target_path} rev-parse HEAD"
    else:
        code, current_tip, _ = _run_git(["rev-parse", "--verify", f"refs/heads/{res.branch}"], git_cwd)
        command = f"git rev-parse --verify refs/heads/{res.branch}"
    if code != 0 or current_tip.lower() != res.expected_head.lower():
        executed.append(
            {
                "action": "branch_drift_check",
                "command": command,
                "outcome": f"branch moved (expected {res.expected_head}, found {current_tip or 'missing'}) - no mutation performed",
            }
        )
        return False, None, executed
    tool_files: Optional[List[str]] = [] if res.unpublished or res.tool_temp_files else None
    entry, _, hold = _check_worktree_structure(
        Path(res.target_path), res.expected_head, repo_root, res.timestamp, tool_files, lambda _base: None
    )
    if not hold and res.branch:
        hold = _check_provenance_state(
            Path(res.target_path),
            res.expected_head,
            current_tip,
            res.branch,
            read_metadata(Path(res.target_path)),
            res.timestamp,
        )
    if hold or not entry or entry.get("branch") != res.branch or tuple(sorted(tool_files or [])) != res.tool_temp_files:
        executed.append(
            {
                "action": "detached_recheck" if res.detached else "worktree_recheck",
                "command": f"recheck {res.target_path}",
                "outcome": hold.hold_reason
                if hold and hold.hold_reason
                else "worktree branch or temporary files changed",
            }
        )
        return False, None, executed
    if not res.detached and not res.keep_branch and not res.branch:
        return False, None, executed
    if not _remove_tool_files(res, executed):
        return False, None, executed
    return _remove_and_update_ref(res, git_cwd, executed)


def _remove_tool_files(res: FinishPreviewResult, executed: List[Dict[str, str]]) -> bool:
    for rel_path in res.tool_temp_files:
        temp_file = Path(res.target_path) / rel_path
        try:
            temp_file.unlink()
            outcome = "removed"
        except FileNotFoundError:
            outcome = "already absent"
        except OSError as err:
            executed.append(
                {
                    "action": "tool_temp_cleanup",
                    "command": f"unlink {temp_file}",
                    "outcome": f"failed: {err} - no further mutation performed",
                }
            )
            return False
        executed.append({"action": "tool_temp_cleanup", "command": f"unlink {temp_file}", "outcome": outcome})
    return True


def _remove_and_update_ref(
    res: FinishPreviewResult, git_cwd: Path, executed: List[Dict[str, str]]
) -> Tuple[bool, Optional[str], List[Dict[str, str]]]:
    code, _, stderr = _run_git(["worktree", "remove", res.target_path], git_cwd)
    executed.append(
        {
            "action": "worktree_removal",
            "command": f"git worktree remove {res.target_path}",
            "outcome": "removed" if code == 0 else _removal_failure(res, git_cwd, stderr),
        }
    )
    if code != 0:
        return False, None, executed
    if res.detached:
        return True, None, executed
    if res.keep_branch:
        executed.append(
            {
                "action": "branch_kept",
                "command": f"keep refs/heads/{res.branch} at {res.expected_head}",
                "outcome": "kept",
            }
        )
        return True, res.branch, executed
    assert res.branch is not None
    try:
        delete_local_branch(git_cwd, res.branch, res.expected_head)
    except PruneError as err:
        code, stderr = 1, str(err)
    executed.append(
        {
            "action": "branch_deletion",
            "command": f"git update-ref --no-deref --stdin (delete refs/heads/{res.branch} {res.expected_head})",
            "outcome": "deleted" if code == 0 else f"failed: {stderr}",
        }
    )
    if code != 0:
        return True, None, executed
    return True, res.branch, executed


def _removal_failure(res: FinishPreviewResult, git_cwd: Path, stderr: str) -> str:
    code, listing, _ = _run_git(["worktree", "list", "--porcelain"], git_cwd)
    registered = "unknown"
    if not code:
        entries = _parse_worktree_porcelain_entries(listing)
        registered = "yes" if any(e["worktree"] == res.target_path for e in entries) else "no"
    directory = "present" if Path(res.target_path).exists() else "absent"
    ref = "detached"
    if res.branch:
        code, tip, _ = _run_git(["rev-parse", "--verify", f"refs/heads/{res.branch}"], git_cwd)
        ref = tip if code == 0 else "missing or unreadable"
    return f"removal failed: {stderr}; registered={registered}, directory={directory}, ref={ref}"


def format_apply_report(executed: List[Dict[str, str]]) -> str:
    lines = ["Apply actions executed:"]
    for idx, act in enumerate(executed, 1):
        lines.append(f"  {idx}. [{act.get('action')}] {act.get('command')}")
        lines.append(f"     Outcome: {act.get('outcome')}")
    return "\n".join(lines)


def _run_git(args: List[str], cwd: Path) -> Tuple[int, str, str]:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def validate_inputs(worktree_path_str: str, expected_oid_str: str) -> Tuple[Path, str]:
    clean_path = worktree_path_str.strip()
    if not clean_path:
        raise FinishError("Worktree path cannot be empty")

    if any(char in clean_path for char in ("*", "?", "[", "]", ",")):
        raise FinishError(
            f"Worktree path '{clean_path}' contains list or wildcard characters; only single exact targets allowed"
        )

    target_path = Path(clean_path).resolve()

    clean_oid = expected_oid_str.strip().lower()
    if not clean_oid:
        raise FinishError("Expected HEAD OID cannot be empty")
    if not HEX_40_RE.match(clean_oid):
        raise FinishError(f"Expected HEAD OID '{expected_oid_str}' is invalid; must be a 40-character hex commit OID")

    return target_path, clean_oid


def load_canned_evidence(evidence_file: Path) -> List[Dict[str, Any]]:
    if not evidence_file.is_file():
        raise FinishError(f"Evidence file not found: {evidence_file}")
    data = json.loads(evidence_file.read_text(encoding="utf-8"))
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and "prs" in data:
        return list(data["prs"])
    if isinstance(data, dict):
        return [data]
    return []


def _branch_ref_argument(branch: str) -> str:
    return shlex.quote(f"refs/heads/{branch}")


def refresh_target_ref(base_ref: str, repo_root: Path) -> Optional[str]:
    code, _, stderr = _run_git(
        ["fetch", "--quiet", "origin", f"{base_ref}:refs/remotes/origin/{base_ref}"],
        repo_root,
    )
    if code != 0:
        return stderr or f"git fetch failed for origin/{base_ref}"
    return None


def _historical_head_at_merge(
    pr: Dict[str, Any],
    repo_slug: str,
    repo_root: Path,
) -> Optional[str]:
    canned_head = pr.get("_historical_head_sha")
    if isinstance(canned_head, str) and HEX_40_RE.match(canned_head):
        return canned_head.lower()

    number = pr.get("number")
    merge_commit = pr.get("merge_commit_sha")
    if not isinstance(number, int) or not isinstance(merge_commit, str) or not merge_commit:
        return None
    identity = BranchPruneRepositoryIdentity(name_with_owner=repo_slug, node_id="")
    historical_head = get_historical_head_at_merge(identity, number, merge_commit, repo_root)
    return historical_head.lower() if isinstance(historical_head, str) else None


def _make_hold_result(
    target_path: Path,
    expected_head_oid: str,
    reason: str,
    timestamp: str,
    *,
    hold_code: str,
    branch: Optional[str] = None,
    current_head: Optional[str] = None,
    provenance_state: str = "unknown",
    owner_state: str = "unknown",
    controller_kind: Optional[str] = None,
    controller_id: Optional[str] = None,
    manual_released: bool = False,
    clean: bool = False,
    locked: bool = False,
    detached: bool = False,
    pr_number: Optional[int] = None,
    pr_base: Optional[str] = None,
    pr_merged: bool = False,
    merge_commit_reachable: bool = False,
) -> FinishPreviewResult:
    return FinishPreviewResult(
        target_path=str(target_path),
        branch=branch,
        current_head=current_head,
        expected_head=expected_head_oid,
        status="hold",
        hold_reason=reason,
        hold_code=hold_code,
        provenance_state=provenance_state,
        owner_state=owner_state,
        controller_kind=controller_kind,
        controller_id=controller_id,
        manual_released=manual_released,
        clean=clean,
        locked=locked,
        detached=detached,
        pr_number=pr_number,
        pr_base=pr_base,
        merged_head=None,
        pr_merged=pr_merged,
        merge_commit_reachable=merge_commit_reachable,
        proposed_actions=[],
        timestamp=timestamp,
    )


def _dirty_reason(target_path: Path, tool_temp_files: Optional[List[str]]) -> Optional[str]:
    if tool_temp_files is None:
        status_code, status_out, _ = _run_git(["status", "--porcelain"], target_path)
        if status_code != 0 or status_out:
            return "Worktree has uncommitted modifications, staged changes, or untracked files"
        return None
    proc = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        cwd=target_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        return "Worktree status could not be read"
    tracked_changes: List[str] = []
    foreign_untracked: List[str] = []
    for line in proc.stdout.splitlines():
        rel_path = line[3:]
        if not line.startswith("?? "):
            tracked_changes.append(rel_path)
        elif TOOL_TEMP_UNTRACKED_RE.match(rel_path):
            tool_temp_files.append(rel_path)
        else:
            foreign_untracked.append(rel_path)
    details = []
    if tracked_changes:
        details.append(f"tracked files modified or staged: {', '.join(tracked_changes)}")
    if foreign_untracked:
        details.append(f"untracked files outside known tool temp paths: {', '.join(foreign_untracked)}")
    if not details:
        return None
    return "Worktree is not removable as unpublished: " + "; ".join(details)


def _integration_refs(repo_root: Path, refresh_target: Optional[TargetRefresher]) -> Optional[List[str]]:
    code, stdout, _ = _run_git(["for-each-ref", "--format=%(refname:short)", "refs/remotes/origin/release"], repo_root)
    if code != 0:
        return None
    bases = ["develop"] + sorted(
        base for base in (line.removeprefix("origin/") for line in stdout.splitlines()) if is_release_line(base)
    )
    refresh = refresh_target or (lambda base: refresh_target_ref(base, repo_root))
    for base in bases:
        if refresh(base):
            return None
    return [f"origin/{base}" for base in bases]


def _detached_is_integrated(
    entry: Dict[str, Any],
    target_path: Path,
    repo_root: Path,
    tool_temp_files: Optional[List[str]],
    refresh_target: Optional[TargetRefresher],
) -> bool:
    head = str(entry.get("HEAD") or "").lower()
    if not HEX_40_RE.match(head) or entry.get("locked"):
        return False
    return _detached_removal_safe(target_path, head, repo_root, tool_temp_files, refresh_target)


def _detached_removal_safe(
    target_path: Path,
    head: str,
    repo_root: Path,
    tool_temp_files: Optional[List[str]],
    refresh_target: Optional[TargetRefresher],
) -> bool:
    if _dirty_reason(target_path, tool_temp_files) or removal_hold(target_path, detached=True):
        return False
    meta = read_metadata(target_path)
    if meta.provenance_state != "managed" or meta.controller_kind not in (None, "", "none", "manual"):
        return False
    refs = _integration_refs(repo_root, refresh_target)
    if not refs:
        return False
    code, stdout, _ = _run_git(["rev-list", "-g", "HEAD"], target_path)
    if code != 0:
        return False
    commits = {head, *(line.strip().lower() for line in stdout.splitlines() if line.strip())}
    return all(any(is_ancestor(commit, ref, repo_root) for ref in refs) for commit in commits)


def _check_head_and_owner(
    target_path: Path, expected_head_oid: str, actual_head: str, branch: Optional[str], timestamp: str
) -> Optional[FinishPreviewResult]:
    if actual_head != expected_head_oid:
        return _make_hold_result(
            target_path,
            expected_head_oid,
            f"Worktree HEAD ({actual_head}) does not match expected HEAD OID ({expected_head_oid})",
            timestamp,
            hold_code="head_mismatch",
            branch=branch,
            current_head=actual_head,
            provenance_state="oid_mismatch",
            clean=True,
        )
    problem = removal_hold(target_path) if branch else None
    if problem is None:
        return None
    return _make_hold_result(
        target_path,
        expected_head_oid,
        problem[1],
        timestamp,
        hold_code=problem[0],
        branch=branch,
        current_head=actual_head,
        clean=True,
    )


def _check_worktree_structure(
    target_path: Path,
    expected_head_oid: str,
    repo_root: Path,
    timestamp: str,
    tool_temp_files: Optional[List[str]] = None,
    refresh_target: Optional[TargetRefresher] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[str], Optional[FinishPreviewResult]]:
    primary_clone = get_primary_clone_path(repo_root)
    if primary_clone and target_path == primary_clone:
        raise FinishError(f"Refusing primary clone: '{target_path}' is the repository root, not a linked worktree")

    if not (target_path.exists() and target_path.is_dir()):
        return (
            None,
            None,
            _make_hold_result(
                target_path,
                expected_head_oid,
                f"Worktree path does not exist on disk or is not a directory: '{target_path}'",
                timestamp,
                hold_code="missing_path",
                provenance_state="missing",
            ),
        )

    code, stdout, _ = _run_git(["worktree", "list", "--porcelain"], repo_root)
    if code != 0:
        raise FinishError(f"Failed to query git worktree list: {stdout}")

    entries = _parse_worktree_porcelain_entries(stdout)
    matching: Optional[Dict[str, Any]] = None
    for entry in entries:
        try:
            if Path(entry["worktree"]).resolve() == target_path:
                matching = entry
                break
        except Exception:
            continue

    if not matching:
        return (
            None,
            None,
            _make_hold_result(
                target_path,
                expected_head_oid,
                f"Worktree path '{target_path}' is not registered in Git worktrees",
                timestamp,
                hold_code="unregistered",
                provenance_state="unregistered",
            ),
        )

    is_detached = matching.get("detached", False) or "branch" not in matching
    branch = matching.get("branch") if not is_detached else None
    if is_detached or not branch:
        if not _detached_is_integrated(matching, target_path, repo_root, tool_temp_files, refresh_target):
            return (
                None,
                None,
                _make_hold_result(
                    target_path,
                    expected_head_oid,
                    "Worktree is in detached HEAD state (no symbolic branch ref)",
                    timestamp,
                    hold_code="detached",
                    current_head=matching.get("HEAD"),
                    provenance_state="detached",
                    detached=True,
                ),
            )
        branch = None

    if matching.get("locked"):
        lock_reason = matching.get("lock_reason")
        msg = f"Worktree is locked ({lock_reason})" if lock_reason else "Worktree is locked"
        return (
            None,
            None,
            _make_hold_result(
                target_path,
                expected_head_oid,
                msg,
                timestamp,
                hold_code="locked",
                branch=branch,
                current_head=matching.get("HEAD"),
                provenance_state="locked",
                locked=True,
            ),
        )

    dirty_reason = _dirty_reason(target_path, tool_temp_files) if branch else None
    if dirty_reason:
        return (
            None,
            None,
            _make_hold_result(
                target_path,
                expected_head_oid,
                dirty_reason,
                timestamp,
                hold_code="dirty",
                branch=branch,
                current_head=matching.get("HEAD"),
                provenance_state="dirty",
            ),
        )

    head_code, actual_head, _ = _run_git(["rev-parse", "HEAD"], target_path)
    actual_head = actual_head.lower() if head_code == 0 else ""
    hold = _check_head_and_owner(target_path, expected_head_oid, actual_head, branch, timestamp)
    if hold:
        return None, None, hold
    return matching, actual_head, None


def _check_provenance_state(
    target_path: Path,
    expected_head_oid: str,
    actual_head: str,
    branch: str,
    meta: WorktreeLifecycleMetadata,
    timestamp: str,
) -> Optional[FinishPreviewResult]:
    if meta.provenance_state in {"legacy", "foreign", "malformed", "unknown"}:
        return _make_hold_result(
            target_path,
            expected_head_oid,
            f"Worktree lifecycle provenance is '{meta.provenance_state}'; only managed worktrees can be finished",
            timestamp,
            hold_code="unmanaged_provenance",
            branch=branch,
            current_head=actual_head,
            provenance_state=meta.provenance_state,
            owner_state=meta.owner_state,
            controller_kind=meta.controller_kind,
            controller_id=meta.controller_id,
            manual_released=bool(meta.manual_released_at),
            clean=True,
        )

    if meta.controller_kind and meta.controller_kind not in {"none", "manual"}:
        return _make_hold_result(
            target_path,
            expected_head_oid,
            (
                f"Worktree is bound to external controller '{meta.controller_kind}' "
                f"({meta.controller_id or 'no id'}); controller evidence remains an opaque hold"
            ),
            timestamp,
            hold_code="controller_bound",
            branch=branch,
            current_head=actual_head,
            provenance_state=meta.provenance_state,
            owner_state="controller",
            controller_kind=meta.controller_kind,
            controller_id=meta.controller_id,
            manual_released=False,
            clean=True,
        )

    return None


def _fetch_prs_for_evaluation(
    repo_root: Path,
    repo_slug: str,
    branch: str,
    evidence_file: Optional[Path],
    pr_lookup: Optional[PrLookup],
    pr_number: Optional[int] = None,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    if evidence_file:
        prs = load_canned_evidence(evidence_file)
        for pr in prs:
            if "_historical_head_sha" not in pr:
                head = pr.get("head")
                if isinstance(head, dict) and isinstance(head.get("sha"), str):
                    pr["_historical_head_sha"] = head["sha"]
        if pr_number is not None:
            prs = [pr for pr in prs if pr.get("number") == pr_number]
            return prs, None if prs else f"PR #{pr_number} was not found"
        return prs, None
    if pr_lookup is not None:
        return pr_lookup(branch)

    remote_slug = get_remote_repository_slug(repo_root)
    if "/" not in repo_slug:
        raise FinishError(f"Invalid repository slug: '{repo_slug}'")
    owner, repo_name = repo_slug.split("/", 1)
    token = resolve_github_token()
    repo_id, _, id_err = resolve_repository_identity(owner, repo_name, token, remote_slug=remote_slug)
    if id_err:
        return [], f"Failed to resolve repository identity for PR verification: {id_err}"

    if pr_number is not None:
        pr, pr_err = fetch_pr(owner, repo_name, pr_number, repo_id, token)
        return ([pr], None) if pr else ([], f"GitHub API query failed for PR #{pr_number}: {pr_err}")

    fetched_prs, pr_err = fetch_prs_for_branch(owner, repo_name, branch, repo_id, token)
    if pr_err:
        return [], f"GitHub API query failed for branch '{branch}': {pr_err}"
    return fetched_prs, None


def _evaluate_pr_integration(
    prs: List[Dict[str, Any]],
    target_path: Path,
    expected_head_oid: str,
    actual_head: str,
    branch: str,
    repo_slug: str,
    meta: WorktreeLifecycleMetadata,
    repo_root: Path,
    timestamp: str,
    refresh_target: TargetRefresher,
) -> Tuple[Optional[Tuple[Dict[str, Any], str]], Optional[FinishPreviewResult]]:
    merged_prs = [p for p in prs if is_pr_merged(p)]
    if not merged_prs:
        reason = (
            f"No merged PR found for branch '{branch}' (found {len(prs)} unmerged PRs)"
            if prs
            else f"No PRs found on GitHub for branch '{branch}'"
        )
        if not prs:
            no_merge_code = "no_pr"
        elif any(p.get("state") == "open" for p in prs):
            no_merge_code = "open_pr"
        else:
            no_merge_code = "closed_unmerged_pr"
        return None, _make_hold_result(
            target_path,
            expected_head_oid,
            reason,
            timestamp,
            hold_code=no_merge_code,
            branch=branch,
            current_head=actual_head,
            provenance_state=meta.provenance_state,
            owner_state=meta.owner_state,
            controller_kind=meta.controller_kind,
            controller_id=meta.controller_id,
            manual_released=bool(meta.manual_released_at),
            clean=True,
            pr_number=prs[0].get("number") if prs else None,
            pr_base=prs[0].get("base", {}).get("ref") if prs else None,
        )

    latest = merged_prs[0]
    pr_num = latest.get("number", 0)
    pr_base = latest.get("base", {}).get("ref", "")
    merge_commit_sha = latest.get("merge_commit_sha")

    if not is_structural_base(pr_base):
        return None, _make_hold_result(
            target_path,
            expected_head_oid,
            f"PR #{pr_num} targets base '{pr_base}', which is not a structural integration branch",
            timestamp,
            hold_code="non_structural_base",
            branch=branch,
            current_head=actual_head,
            provenance_state=meta.provenance_state,
            owner_state=meta.owner_state,
            controller_kind=meta.controller_kind,
            controller_id=meta.controller_id,
            manual_released=bool(meta.manual_released_at),
            clean=True,
            pr_number=pr_num,
            pr_base=pr_base,
            pr_merged=True,
        )

    historical_head = _historical_head_at_merge(latest, repo_slug, repo_root)
    if not historical_head:
        return None, _make_hold_result(
            target_path,
            expected_head_oid,
            f"Merged PR #{pr_num} merge-time head could not be proven from PR history",
            timestamp,
            hold_code="merge_head_unproven",
            branch=branch,
            current_head=actual_head,
            provenance_state=meta.provenance_state,
            owner_state=meta.owner_state,
            controller_kind=meta.controller_kind,
            controller_id=meta.controller_id,
            manual_released=bool(meta.manual_released_at),
            clean=True,
            pr_number=pr_num,
            pr_base=pr_base,
            pr_merged=True,
        )
    if historical_head != actual_head and not is_ancestor(historical_head, actual_head, repo_root):
        return None, _make_hold_result(
            target_path,
            expected_head_oid,
            f"Merged PR #{pr_num} head {historical_head[:12]} does not match current or historical branch commits",
            timestamp,
            hold_code="head_diverged",
            branch=branch,
            current_head=actual_head,
            provenance_state=meta.provenance_state,
            owner_state=meta.owner_state,
            controller_kind=meta.controller_kind,
            controller_id=meta.controller_id,
            manual_released=bool(meta.manual_released_at),
            clean=True,
            pr_number=pr_num,
            pr_base=pr_base,
            pr_merged=True,
        )

    refresh_error = refresh_target(pr_base)
    if refresh_error:
        return None, _make_hold_result(
            target_path,
            expected_head_oid,
            f"Target structural branch '{pr_base}' could not be refreshed: {refresh_error}",
            timestamp,
            hold_code="target_refresh_failed",
            branch=branch,
            current_head=actual_head,
            provenance_state=meta.provenance_state,
            owner_state=meta.owner_state,
            controller_kind=meta.controller_kind,
            controller_id=meta.controller_id,
            manual_released=bool(meta.manual_released_at),
            clean=True,
            pr_number=pr_num,
            pr_base=pr_base,
            pr_merged=True,
        )

    target_tip = get_ref_commit_sha(f"origin/{pr_base}", repo_root) or get_ref_commit_sha(pr_base, repo_root)
    if not target_tip:
        return None, _make_hold_result(
            target_path,
            expected_head_oid,
            f"Target structural branch '{pr_base}' tip could not be resolved locally",
            timestamp,
            hold_code="target_unresolved",
            branch=branch,
            current_head=actual_head,
            provenance_state=meta.provenance_state,
            owner_state=meta.owner_state,
            controller_kind=meta.controller_kind,
            controller_id=meta.controller_id,
            manual_released=bool(meta.manual_released_at),
            clean=True,
            pr_number=pr_num,
            pr_base=pr_base,
            pr_merged=True,
        )

    if not are_descendants_integrated(historical_head, actual_head, target_tip, repo_root):
        return None, _make_hold_result(
            target_path,
            expected_head_oid,
            f"Worktree contains unintegrated post-merge commits on branch '{branch}' beyond PR #{pr_num} head",
            timestamp,
            hold_code="unintegrated_commits",
            branch=branch,
            current_head=actual_head,
            provenance_state=meta.provenance_state,
            owner_state=meta.owner_state,
            controller_kind=meta.controller_kind,
            controller_id=meta.controller_id,
            manual_released=bool(meta.manual_released_at),
            clean=True,
            pr_number=pr_num,
            pr_base=pr_base,
            pr_merged=True,
        )

    if not merge_commit_sha or not is_ancestor(merge_commit_sha, target_tip, repo_root):
        return None, _make_hold_result(
            target_path,
            expected_head_oid,
            f"Merge commit '{merge_commit_sha}' for PR #{pr_num} is not reachable from '{pr_base}' tip",
            timestamp,
            hold_code="merge_unreachable",
            branch=branch,
            current_head=actual_head,
            provenance_state=meta.provenance_state,
            owner_state=meta.owner_state,
            controller_kind=meta.controller_kind,
            controller_id=meta.controller_id,
            manual_released=bool(meta.manual_released_at),
            clean=True,
            pr_number=pr_num,
            pr_base=pr_base,
            pr_merged=True,
        )

    return (latest, historical_head), None


def _inexact_head_hold(
    pr: Dict[str, Any],
    merged_head: str,
    target_path: Path,
    actual_head: str,
    branch: str,
    meta: WorktreeLifecycleMetadata,
    timestamp: str,
) -> Optional[FinishPreviewResult]:
    if merged_head == actual_head:
        return None
    return _make_hold_result(
        target_path,
        actual_head,
        f"Merged PR #{pr.get('number')} head {merged_head[:12]} is not the worktree HEAD {actual_head[:12]}",
        timestamp,
        hold_code="head_diverged",
        branch=branch,
        current_head=actual_head,
        provenance_state=meta.provenance_state,
        owner_state=meta.owner_state,
        controller_kind=meta.controller_kind,
        controller_id=meta.controller_id,
        manual_released=bool(meta.manual_released_at),
        clean=True,
        pr_number=pr.get("number"),
        pr_base=pr.get("base", {}).get("ref"),
        pr_merged=True,
    )


def _actionable_result(
    target_path: Path,
    expected_head_oid: str,
    actual_head: str,
    branch: Optional[str],
    meta: WorktreeLifecycleMetadata,
    timestamp: str,
    *,
    latest_pr: Optional[Dict[str, Any]] = None,
    merged_head: Optional[str] = None,
    open_pr_numbers: Tuple[int, ...] = (),
    unpublished: bool = False,
    remote_refs: Tuple[str, ...] = (),
    tool_temp_files: Tuple[str, ...] = (),
    keep_branch: bool = False,
) -> FinishPreviewResult:
    action_remove = " ".join(["git", "worktree", "remove"])
    action_delete_ref = "git update-ref --no-deref --stdin: protect local history and delete"
    if branch and not keep_branch:
        try:
            reason = branch_retention_reason(target_path, branch, expected_head_oid)
        except PruneError as err:
            reason = str(err)
        if reason:
            return _make_hold_result(
                target_path, expected_head_oid, reason, timestamp, hold_code="protected_branch", branch=branch
            )

    proposed = [
        {
            "action": "tool_temp_cleanup",
            "description": f"Delete untracked tool temp file {rel_path} inside the worktree",
            "command": f"unlink {shlex.quote(str(target_path / rel_path))}",
        }
        for rel_path in tool_temp_files
    ]
    proposed.append(
        {
            "action": "worktree_removal",
            "description": f"Remove linked worktree directory and Git registration at {target_path}",
            "command": f"{action_remove} {shlex.quote(str(target_path))}",
        }
    )
    if branch is not None and not keep_branch:
        proposed.append(
            {
                "action": "branch_deletion",
                "description": f"Protect unique reflog commits and delete refs/heads/{branch} at {expected_head_oid}",
                "command": f"{action_delete_ref} {_branch_ref_argument(branch)} {expected_head_oid}",
            }
        )

    return FinishPreviewResult(
        target_path=str(target_path),
        branch=branch,
        current_head=actual_head,
        expected_head=expected_head_oid,
        status="actionable",
        hold_reason=None,
        hold_code=None,
        provenance_state=meta.provenance_state,
        owner_state=meta.owner_state,
        controller_kind=meta.controller_kind,
        controller_id=meta.controller_id,
        manual_released=bool(meta.manual_released_at),
        clean=True,
        locked=False,
        detached=branch is None,
        pr_number=latest_pr.get("number") if latest_pr else None,
        pr_base=latest_pr.get("base", {}).get("ref") if latest_pr else None,
        merged_head=merged_head,
        pr_merged=latest_pr is not None,
        merge_commit_reachable=latest_pr is not None,
        proposed_actions=proposed,
        timestamp=timestamp,
        open_pr_numbers=open_pr_numbers,
        unpublished=unpublished,
        remote_refs=remote_refs,
        tool_temp_files=tool_temp_files,
        keep_branch=keep_branch,
    )


def _evaluate_keep_branch(
    target_path: Path,
    expected_head_oid: str,
    actual_head: str,
    branch: str,
    meta: WorktreeLifecycleMetadata,
    repo_root: Path,
    timestamp: str,
) -> Optional[FinishPreviewResult]:
    common = {
        "branch": branch,
        "current_head": actual_head,
        "provenance_state": meta.provenance_state,
        "owner_state": meta.owner_state,
        "controller_kind": meta.controller_kind,
        "controller_id": meta.controller_id,
        "manual_released": bool(meta.manual_released_at),
        "clean": True,
    }
    code, _, stderr = _run_git(["fetch", "--quiet", "--prune", "origin"], repo_root)
    if code != 0:
        return _make_hold_result(
            target_path,
            expected_head_oid,
            f"Remote refs could not be refreshed to prove every commit is on origin: {stderr or 'git fetch --prune origin failed'}",
            timestamp,
            hold_code="remote_refresh_failed",
            **common,
        )
    code, stdout, stderr = _run_git(["rev-list", actual_head, "--not", "--remotes=origin"], target_path)
    if code != 0:
        return _make_hold_result(
            target_path,
            expected_head_oid,
            f"Commits not on origin could not be listed: {stderr or 'git rev-list failed'}",
            timestamp,
            hold_code="remote_refresh_failed",
            **common,
        )
    if stdout:
        count = len(stdout.splitlines())
        return _make_hold_result(
            target_path,
            expected_head_oid,
            f"Branch '{branch}' has {count} commit(s) not on origin; keep-branch removal would orphan unpublished work",
            timestamp,
            hold_code="unpushed_commits",
            **common,
        )
    return None


def _remote_refs_containing(commit: str, repo_root: Path) -> Tuple[Tuple[str, ...], Optional[str]]:
    code, _, stderr = _run_git(["fetch", "--quiet", "--prune", "origin"], repo_root)
    if code != 0:
        return (), stderr or "git fetch --prune origin failed"
    code, stdout, stderr = _run_git(
        ["for-each-ref", "--contains", commit, "--format=%(refname)", "refs/remotes/origin"], repo_root
    )
    if code != 0:
        return (), stderr or "git for-each-ref failed"
    refs = tuple(ref for ref in stdout.splitlines() if ref and ref != "refs/remotes/origin/HEAD")
    return refs, None


def _evaluate_unpublished(
    prs: List[Dict[str, Any]],
    target_path: Path,
    expected_head_oid: str,
    actual_head: str,
    branch: str,
    meta: WorktreeLifecycleMetadata,
    repo_root: Path,
    timestamp: str,
) -> Tuple[Tuple[str, ...], Optional[FinishPreviewResult]]:
    common = {
        "branch": branch,
        "current_head": actual_head,
        "provenance_state": meta.provenance_state,
        "owner_state": meta.owner_state,
        "controller_kind": meta.controller_kind,
        "controller_id": meta.controller_id,
        "manual_released": bool(meta.manual_released_at),
        "clean": True,
    }
    if prs:
        numbers = ", ".join(f"#{p.get('number')}" for p in prs)
        return (), _make_hold_result(
            target_path,
            expected_head_oid,
            f"Branch '{branch}' has upstream PR(s) {numbers}; unpublished removal applies only to branches with no PR",
            timestamp,
            hold_code="published_branch",
            pr_number=prs[0].get("number"),
            pr_base=prs[0].get("base", {}).get("ref"),
            **common,
        )
    refs, err = _remote_refs_containing(actual_head, repo_root)
    if err:
        return (), _make_hold_result(
            target_path,
            expected_head_oid,
            f"Remote refs could not be refreshed to prove the tip is preserved: {err}",
            timestamp,
            hold_code="remote_refresh_failed",
            **common,
        )
    if not refs:
        return (), _make_hold_result(
            target_path,
            expected_head_oid,
            f"Branch tip {actual_head[:12]} is not reachable from any ref on origin; removing it would lose commits",
            timestamp,
            hold_code="unpushed_commits",
            **common,
        )
    return refs, None


def evaluate_finish_preview(
    target_path: Path,
    expected_head_oid: str,
    repo_root: Path,
    repo_slug: str = "BenchBox-dev/benchbox",
    evidence_file: Optional[Path] = None,
    pr_lookup: Optional[PrLookup] = None,
    refresh_target: Optional[TargetRefresher] = None,
    unpublished: bool = False,
    keep_branch: bool = False,
    pr_number: Optional[int] = None,
) -> FinishPreviewResult:
    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    tool_temp_files: Optional[List[str]] = [] if unpublished else None
    entry, actual_head, hold_res = _check_worktree_structure(
        target_path, expected_head_oid, repo_root, now_utc, tool_temp_files, refresh_target
    )
    if hold_res or not entry or not actual_head:
        return hold_res or _make_hold_result(
            target_path, expected_head_oid, "Unknown structural failure", now_utc, hold_code="unknown"
        )

    meta = read_metadata(target_path)
    if entry.get("detached", False) or "branch" not in entry:
        return _actionable_result(
            target_path,
            expected_head_oid,
            actual_head,
            None,
            meta,
            now_utc,
            tool_temp_files=tuple(sorted(tool_temp_files or [])),
        )

    branch = entry["branch"]
    provenance_hold = _check_provenance_state(target_path, expected_head_oid, actual_head, branch, meta, now_utc)
    if provenance_hold:
        return provenance_hold

    if keep_branch:
        keep_hold = _evaluate_keep_branch(target_path, expected_head_oid, actual_head, branch, meta, repo_root, now_utc)
        if keep_hold:
            return keep_hold
        return _actionable_result(target_path, expected_head_oid, actual_head, branch, meta, now_utc, keep_branch=True)

    prs, fetch_err = _fetch_prs_for_evaluation(repo_root, repo_slug, branch, evidence_file, pr_lookup, pr_number)
    if fetch_err:
        return _make_hold_result(
            target_path,
            expected_head_oid,
            fetch_err,
            now_utc,
            hold_code="pr_lookup_failed",
            branch=branch,
            current_head=actual_head,
            provenance_state=meta.provenance_state,
            owner_state=meta.owner_state,
            controller_kind=meta.controller_kind,
            controller_id=meta.controller_id,
            manual_released=bool(meta.manual_released_at),
            clean=True,
        )

    if unpublished:
        remote_refs, unpublished_hold = _evaluate_unpublished(
            prs, target_path, expected_head_oid, actual_head, branch, meta, repo_root, now_utc
        )
        if unpublished_hold:
            return unpublished_hold
        return _actionable_result(
            target_path,
            expected_head_oid,
            actual_head,
            branch,
            meta,
            now_utc,
            unpublished=True,
            remote_refs=remote_refs,
            tool_temp_files=tuple(sorted(tool_temp_files or [])),
        )

    merged, pr_hold = _evaluate_pr_integration(
        prs,
        target_path,
        expected_head_oid,
        actual_head,
        branch,
        repo_slug,
        meta,
        repo_root,
        now_utc,
        refresh_target or (lambda base: refresh_target_ref(base, repo_root)),
    )
    if pr_hold or not merged:
        return pr_hold or _make_hold_result(
            target_path, expected_head_oid, "PR integration hold", now_utc, hold_code="unknown"
        )
    inexact = _inexact_head_hold(*merged, target_path, actual_head, branch, meta, now_utc)
    if inexact and pr_number is not None:
        return inexact
    return _actionable_result(
        target_path,
        expected_head_oid,
        actual_head,
        branch,
        meta,
        now_utc,
        latest_pr=merged[0],
        merged_head=merged[1],
        open_pr_numbers=tuple(p.get("number") for p in prs if p.get("state") == "open"),
    )


def format_human_report(res: FinishPreviewResult) -> str:
    lines = [
        "=" * 72,
        "WORKTREE FINISH PREVIEW (READ-ONLY — ZERO MUTATION)",
        "=" * 72,
        f"Target worktree:   {res.target_path}",
        f"Branch:            {res.branch or '(none)'}",
        f"Current HEAD OID:  {res.current_head or '(none)'}",
        f"Expected HEAD OID: {res.expected_head}",
        f"Provenance:        {res.provenance_state}",
        f"Owner state:       {res.owner_state} (manual_released={res.manual_released})",
        f"Cleanliness:       clean={res.clean}, locked={res.locked}, detached={res.detached}",
    ]
    if res.keep_branch:
        lines.append(f"Keep branch:       every commit is on origin; refs/heads/{res.branch} is left in place")
    elif res.unpublished:
        shown = ", ".join(res.remote_refs[:3])
        extra = len(res.remote_refs) - 3
        lines.append(f"Unpublished:       no PR; tip preserved on {shown}" + (f" (+{extra} more)" if extra > 0 else ""))
        if res.tool_temp_files:
            lines.append(f"Tool temp files:   {len(res.tool_temp_files)} untracked, deleted on apply")
    elif res.pr_number:
        lines.append(
            f"PR Integration:    PR #{res.pr_number} (base={res.pr_base}, merged={res.pr_merged}, merge_reachable={res.merge_commit_reachable})"
        )
    else:
        lines.append("PR Integration:    (none)")
    lines.append("-" * 72)
    lines.append(f"STATUS:            {res.status.upper()}")
    if res.hold_reason:
        lines.append(f"Hold Reason:       {res.hold_reason}")
    lines.append("-" * 72)
    if res.proposed_actions:
        lines.append("Proposed Actions (PREVIEW ONLY — NOT EXECUTED):")
        for idx, act in enumerate(res.proposed_actions, 1):
            lines.append(f"  {idx}. [{act.get('action')}] {act.get('command')}")
            lines.append(f"     Description: {act.get('description')}")
    else:
        lines.append("Proposed Actions:  None (target is held)")
    lines.append("=" * 72)
    return "\n".join(lines)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Single-target worktree finish preview with optional separately-gated apply."
    )
    parser.add_argument(
        "--worktree-path",
        required=True,
        help="Canonical absolute path of the worktree to preview.",
    )
    parser.add_argument(
        "--expected-head-oid",
        required=True,
        help="Expected 40-character full commit OID of the worktree branch tip.",
    )
    parser.add_argument(
        "--format",
        choices=["human", "json"],
        default="human",
        help="Output format (default: human).",
    )
    parser.add_argument(
        "--repo",
        default="BenchBox-dev/benchbox",
        help="GitHub repository slug (default: BenchBox-dev/benchbox).",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Execute the proposed removal and ref deletion after fresh revalidation. Preview stays the default.",
    )
    parser.add_argument(
        "--unpublished",
        action="store_true",
        help=(
            "Remove a never-published worktree: no PR for the branch, tip reachable from a ref on origin, "
            "no tracked changes, untracked files limited to known tool temp paths."
        ),
    )
    parser.add_argument(
        "--keep-branch",
        action="store_true",
        help=(
            "Remove only the worktree and leave refs/heads/<branch> at the expected head. Needs no merged PR but "
            "requires a clean tree, every commit on origin, and an unlocked worktree."
        ),
    )
    parser.add_argument(
        "--pr",
        type=int,
        default=None,
        help=(
            "Prove the merge with this pull request instead of looking one up by branch name, for a pull request "
            "from a contributor fork. Its merged head must equal the worktree HEAD."
        ),
    )
    parser.add_argument(
        "--evidence-file",
        type=Path,
        default=None,
        help="Path to canned PR evidence JSON file for offline testing.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=REPO_ROOT,
        help="Repository root directory (default: parent repository root).",
    )

    parser.add_argument("--delete-branch", action="store_true", help="Authorize local branch deletion during apply.")
    args = parser.parse_args()
    if args.delete_branch and (not args.apply or args.keep_branch):
        parser.error("--delete-branch requires --apply and conflicts with --keep-branch")
    if args.keep_branch and args.unpublished:
        parser.error("--keep-branch and --unpublished are mutually exclusive")
    if args.pr is not None and (args.keep_branch or args.unpublished):
        parser.error("--pr cannot be combined with --keep-branch or --unpublished")
    return args


def main() -> int:
    args = _parse_args()

    try:
        target_path, expected_oid = validate_inputs(args.worktree_path, args.expected_head_oid)
        res = evaluate_finish_preview(
            target_path=target_path,
            expected_head_oid=expected_oid,
            repo_root=args.repo_root,
            repo_slug=args.repo,
            evidence_file=args.evidence_file,
            unpublished=args.unpublished,
            keep_branch=args.keep_branch,
            pr_number=args.pr,
        )
    except FinishError as err:
        print(f"Error: {err}", file=sys.stderr)
        return 1

    if not args.apply:
        if args.format == "json":
            print(json.dumps(res.to_dict(), indent=2))
        else:
            print(format_human_report(res))
        return 0
    if res.status != "actionable":
        print(f"\nApply refused: target is held ({res.hold_reason or 'no reason recorded'}).", file=sys.stderr)
        return 1
    if not (res.detached or res.keep_branch or args.delete_branch):
        print("Refusing branch deletion without DELETE_BRANCH=1 (or --delete-branch).", file=sys.stderr)
        return 1
    worktree_removed, branch_deleted, executed = apply_finish_actions(res, args.repo_root)
    if args.format == "json":
        print(json.dumps({"preview": res.to_dict(), "apply": executed}, indent=2))
    else:
        print(format_human_report(res))
        print()
        print(format_apply_report(executed))
    if branch_deleted or (res.detached and worktree_removed):
        return 0
    if worktree_removed:
        print("\nPartial success: worktree removed but branch ref preserved.", file=sys.stderr)
        return 1
    print("\nApply did not finish. Inspect the actions and current worktree state before retrying.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
