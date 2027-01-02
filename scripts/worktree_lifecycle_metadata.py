#!/usr/bin/env python3

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import json
import os
import re
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

try:
    import fcntl
except ImportError:
    fcntl = None

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

CLI_DESCRIPTION = (
    "Minimal durable lifecycle metadata for BenchBox disposable worktrees.\n"
    "\n"
    "Extends worktree lifecycle operations so every newly created worktree carries\n"
    "immutable provenance in per-worktree Git configuration:\n"
    "- lifecycle ID (UUID4)\n"
    "- creation timestamp (ISO 8601 UTC)\n"
    "- branch name\n"
    "- base ref and base commit OID\n"
    "- initial head commit OID\n"
    "- optional controller kind and stable controller ID (e.g. Bossmode)\n"
    "\n"
    "Separation of Concerns:\n"
    "- Immutable provenance is recorded locally at creation time via `git config --worktree`.\n"
    "- Mutable lifecycle state (task status, claims, runs, leases, liveness, evaluation)\n"
    "  belongs to the controller (e.g. Bossmode) and is NEVER duplicated locally.\n"
    "- Non-controller caller-owned worktrees support a non-destructive manual owner-release\n"
    "  record (`manual_released_at`, `manual_released_by`).\n"
    "- `claim` / `session-release` record which live agent session (by harness session id and\n"
    "  pid + process start time, never wall-clock age) currently owns a worktree.\n"
    "- Legacy (uninstrumented) and foreign worktrees evaluate to unknown owner.\n"
    "- Zero Deletion Authority: No metadata field alone authorizes deletion. Worktree removal\n"
    "  remains strictly gated on explicit checks (clean, attached, unlocked).\n"
)

CONFIG_PREFIX = "benchbox.worktree"
KNOWN_CONTROLLER_KINDS = {"bossmode", "manual", "none"}

SESSION_ENV_VARS = (
    "PI_SESSION_ID",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_SESSION_ID",
    "CODEX_SESSION_ID",
    "AGENT_SESSION_ID",
)
WRAPPER_COMMANDS = {
    "sh",
    "bash",
    "zsh",
    "dash",
    "fish",
    "make",
    "gmake",
    "uv",
    "env",
    "python",
    "python3",
    "xargs",
    "git",
    "pre-commit",
    "timeout",
    "sudo",
    "nohup",
    "setsid",
    "script",
    "time",
    "nice",
    "caffeinate",
    "direnv",
    "npm",
    "npx",
}


def current_session_id() -> Optional[str]:
    for name in SESSION_ENV_VARS:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return None


def _ps_field(pid: int, field: str) -> Optional[str]:
    try:
        res = subprocess.run(
            ["ps", "-o", f"{field}=", "-p", str(pid)],
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
        )
    except OSError:
        return None
    value = " ".join(res.stdout.split())
    return value if res.returncode == 0 and value else None


def _proc_start(proc_root: Path, pid: int) -> Optional[str]:
    try:
        stat = (proc_root / str(pid) / "stat").read_text(encoding="utf-8")
        boot_id = (proc_root / "sys" / "kernel" / "random" / "boot_id").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    fields = stat.rpartition(")")[2].split()
    if len(fields) < 20 or not fields[19].isdigit():
        return None
    return f"{boot_id}:{fields[19]}"


def process_start(pid: int) -> Optional[str]:
    return _proc_start(Path("/proc"), pid) or _ps_field(pid, "lstart")


HARNESS_PID_ENV = "BENCHBOX_HARNESS_PID"


def harness_pid() -> Optional[int]:
    declared = os.environ.get(HARNESS_PID_ENV, "").strip()
    if declared:
        if declared.isdigit() and int(declared) > 1 and process_start(int(declared)) is not None:
            return int(declared)
        return None
    pid = os.getppid()
    while pid > 1:
        comm = _ps_field(pid, "comm")
        if comm is None:
            return None
        name = Path(comm).name.lower().lstrip("-")
        if name not in WRAPPER_COMMANDS and not name.startswith("python"):
            return pid if process_start(pid) is not None else None
        parent = _ps_field(pid, "ppid")
        if not parent or not parent.isdigit():
            return None
        pid = int(parent)
    return None


def _pid_may_exist(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _owner_alive(pid_text: Optional[str], start: Optional[str]) -> bool:
    if not pid_text or not pid_text.isdigit():
        return False
    pid = int(pid_text)
    if start:
        current = process_start(pid)
        if current is not None:
            return current == start
    return _pid_may_exist(pid)


def _parse_owner(raw: str) -> Optional[dict[str, Any]]:
    try:
        record = json.loads(raw)
    except ValueError:
        return None
    if (
        isinstance(record, dict)
        and isinstance(record.get("session"), str)
        and record["session"]
        and type(record.get("pid")) is int
        and 0 < record["pid"] < 2**31
        and isinstance(record.get("start"), str)
    ):
        return record
    return None


def _read_owner(worktree_path: Path) -> Optional[dict[str, Any]]:
    raw = _get_worktree_config("owner", worktree_path)
    if raw is None:
        return None
    record = _parse_owner(raw)
    if record is None:
        print(
            "warning: ignoring malformed worktree ownership record; treating the worktree as unowned.",
            file=sys.stderr,
        )
    return record


def live_session(worktree_path: Path, *, include_own: bool = False) -> Optional[str]:
    result = _run_git(["config", "--get-all", f"{CONFIG_PREFIX}.owner"], worktree_path)
    if result.returncode == 1 and not result.stderr:
        return None
    record = _parse_owner(result.stdout)
    if result.returncode or record is None:
        return "unknown"
    if not _owner_alive(str(record["pid"]), record["start"]):
        return None
    if not include_own and record["session"] == current_session_id():
        return None
    return str(record["session"])


_IN_PROGRESS = (
    "rebase-merge",
    "rebase-apply",
    "BISECT_LOG",
    "MERGE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "sequencer",
)


def _batch_record_files(root: Path) -> frozenset[str]:
    batch = _run_git(["config", "--worktree", "--get", "benchbox.batch.id"], root)
    if batch.returncode:
        return frozenset()
    folder = f".todo-batch/{batch.stdout.strip()}"
    return frozenset({f"{folder}/ledger.json", f"{folder}/final-evidence.json"})


def _would_orphan_commits(worktree_path: Path) -> bool:
    branch = _run_git(["symbolic-ref", "-q", "HEAD"], worktree_path)
    visited = _run_git(["rev-list", "-g", "HEAD"], worktree_path)
    kept = _run_git(["rev-list", "-g", branch.stdout.strip()], worktree_path)
    if branch.returncode or visited.returncode or kept.returncode:
        return True
    saved = ["--not", *kept.stdout.split(), "--branches", "--remotes", "--tags"]
    orphans = _run_git(["rev-list", "--max-count=1", *visited.stdout.split(), *saved], worktree_path)
    return orphans.returncode != 0 or bool(orphans.stdout)


def _process_folders(proc: Path = Path("/proc")) -> list[Path]:
    if (proc / "self").exists():
        folders = []
        for process in proc.glob("[0-9]*"):
            try:
                folders.append(Path(os.readlink(process / "cwd")))
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
        return folders
    listing = subprocess.run(["lsof", "-w", "-d", "cwd", "-Fn"], capture_output=True, text=True, check=False)
    folders = [Path(line[1:]) for line in listing.stdout.splitlines() if line.startswith("n")]
    if listing.returncode or not folders:
        raise OSError("lsof could not verify process folders")
    return folders


def removal_hold(worktree_path: Path, *, detached: bool = False) -> Optional[tuple[str, str]]:
    from scripts.worktree_ignored_files import unrecognised_ignored_file

    session = live_session(worktree_path, include_own=detached)
    if session:
        return "live_session", f"Worktree is owned by live session {session} or its owner cannot be verified"
    result = _run_git(["rev-parse", "--absolute-git-dir"], worktree_path)
    if result.returncode or not result.stdout.strip():
        return "unsafe_removal", "Cannot verify the worktree Git directory"
    git_dir = Path(result.stdout.strip())
    if (git_dir / "locked").exists():
        return "locked", "Worktree is locked"
    if any((git_dir / marker).exists() for marker in _IN_PROGRESS):
        return "unsafe_removal", "Worktree has a Git operation in progress"
    if detached and not (git_dir / "logs" / "HEAD").is_file():
        return "unsafe_removal", "Detached worktree has no HEAD reflog"
    index = _run_git(["ls-files", "-v", "-z"], worktree_path)
    if index.returncode or any(s[:1].islower() or s.startswith("S ") for s in index.stdout.split("\0")):
        return "unsafe_removal", "Cannot verify the index or some tracked files are hidden from git status"
    try:
        if any(folder.is_relative_to(worktree_path) for folder in _process_folders()):
            return "unsafe_removal", "A running process is working in it"
    except OSError as err:
        return "unsafe_removal", f"Cannot verify that the worktree is unused: {err}"
    if not detached and _would_orphan_commits(worktree_path):
        return "unsafe_removal", "Worktree HEAD history holds commits that no branch or tag keeps"
    try:
        unrecognised = unrecognised_ignored_file(worktree_path, _batch_record_files(worktree_path))
    except Exception as exc:
        return "unsafe_removal", f"Cannot verify ignored worktree files: {exc}"
    if unrecognised:
        return "unsafe_removal", (
            f"Worktree contains ignored data that is not known to be reproducible: {ascii(unrecognised)}. "
            "Inspect with git ls-files --others --ignored --exclude-standard before retrying."
        )
    return None


def _write_owner(worktree_path: Path, record: dict[str, Any]) -> None:
    _set_worktree_config("owner", json.dumps(record, sort_keys=True), worktree_path)


def _clear_owner(worktree_path: Path) -> None:
    result = _run_git(["config", "--worktree", "--unset-all", f"{CONFIG_PREFIX}.owner"], worktree_path)
    if _get_worktree_config("owner", worktree_path) is not None:
        raise MetadataError(
            f"Could not clear the worktree ownership record: {result.stderr.strip() or 'git config failed'}"
        )


def _guard_supported() -> bool:
    if fcntl is not None and sys.platform != "win32":
        return True
    print(
        "warning: worktree session ownership is not enforced on this platform (needs POSIX ps and flock).",
        file=sys.stderr,
    )
    return False


@contextlib.contextmanager
def worktree_lock(worktree_path: Path) -> Iterator[None]:
    if fcntl is None:
        raise MetadataError("Worktree retirement requires a POSIX ownership lock")
    try:
        git_dir = _run_git(["rev-parse", "--absolute-git-dir"], worktree_path).stdout.strip()
        if not git_dir:
            raise MetadataError(f"Path is not a valid git worktree: {worktree_path}")
        lock_path = Path(git_dir) / "benchbox-owner.lock"
        lock = lock_path.open("a+b")
    except OSError as exc:
        raise MetadataError(f"Cannot open worktree ownership lock: {exc}") from exc
    with lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        if not lock_path.is_file() or not os.path.samestat(lock_path.stat(), os.fstat(lock.fileno())):
            raise MetadataError(f"Worktree disappeared or changed during ownership check: {worktree_path}")
        yield


def claim_worktree(worktree_path: Path, takeover: bool = False) -> str:
    if current_session_id() is None:
        return "no-session"
    if not _guard_supported():
        return "unsupported"
    with worktree_lock(worktree_path):
        return _claim_locked(worktree_path, takeover)


def _claim_locked(worktree_path: Path, takeover: bool) -> str:
    session = current_session_id()
    if session is None:
        return "no-session"

    ext_check = _run_git(["config", "--get", "extensions.worktreeConfig"], worktree_path)
    if ext_check.stdout.strip() != "true":
        _run_git(["config", "extensions.worktreeConfig", "true"], worktree_path)

    record = _read_owner(worktree_path)
    if record is not None:
        alive = _owner_alive(str(record["pid"]), record["start"])
        if record["session"] != session and alive and not takeover:
            raise MetadataError(
                f"Worktree {worktree_path} is owned by live session {record['session']} "
                f"(pid {record['pid']}); this session is {session}.\n"
                "Create your own worktree (make worktree-create). If the other session is gone, or is a "
                "subagent, parent or sibling subagent of this session that has stopped writing here, take it over with "
                "BENCHBOX_WORKTREE_TAKEOVER=1 make agent-write-preflight (docs/agent/handoffs.md)."
            )
        if record["session"] == session and alive:
            return "renewed"

    pid = harness_pid()
    start = process_start(pid) if pid is not None else None
    if pid is None or start is None:
        print(
            "warning: could not identify a long-lived harness process (is `ps` available?); "
            "worktree ownership was NOT recorded and is not enforced for this run.",
            file=sys.stderr,
        )
        return "unverifiable"
    _write_owner(
        worktree_path,
        {
            "session": session,
            "pid": pid,
            "start": start,
            "claimed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    )
    if record is None:
        return "claimed"
    return "renewed" if record["session"] == session else "taken-over"


def release_session_claim(worktree_path: Path, force: bool = False) -> str:
    if not _guard_supported():
        return "unsupported"
    with worktree_lock(worktree_path):
        return _release_locked(worktree_path, force)


def _release_locked(worktree_path: Path, force: bool) -> str:
    record = _read_owner(worktree_path)
    if record is None:
        return "unowned"
    session = current_session_id()
    if record["session"] != session and not force:
        raise MetadataError(
            f"Worktree {worktree_path} is owned by session {record['session']}; only the owner can release it. "
            "Pass --force (BENCHBOX_WORKTREE_TAKEOVER=1 for make) to override."
        )
    _clear_owner(worktree_path)
    return "released"


class MetadataError(RuntimeError):
    pass


@dataclasses.dataclass(frozen=True)
class WorktreeLifecycleMetadata:
    lifecycle_id: Optional[str]
    created_at: Optional[str]
    branch: Optional[str]
    base_ref: Optional[str]
    base_oid: Optional[str]
    initial_head: Optional[str]
    controller_kind: Optional[str] = None
    controller_id: Optional[str] = None
    manual_released_at: Optional[str] = None
    manual_released_by: Optional[str] = None
    provenance_state: str = "unknown"
    owner_state: str = "unknown"
    deletion_authorized: bool = False

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def _run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def _get_worktree_config(key: str, cwd: Path) -> Optional[str]:
    res = _run_git(["config", "--worktree", "--get", f"{CONFIG_PREFIX}.{key}"], cwd)
    val = res.stdout.strip()
    return val if res.returncode == 0 and val else None


def _set_worktree_config(key: str, value: str, cwd: Path) -> None:
    res = _run_git(["config", "--worktree", f"{CONFIG_PREFIX}.{key}", value], cwd)
    if res.returncode != 0:
        raise MetadataError(f"Failed to write git config {CONFIG_PREFIX}.{key}: {res.stderr.strip()}")


def init_metadata(
    worktree_path: Path,
    branch: str,
    base_ref: str = "origin/develop",
    base_oid: Optional[str] = None,
    controller_kind: Optional[str] = None,
    controller_id: Optional[str] = None,
) -> WorktreeLifecycleMetadata:
    if not worktree_path.is_dir():
        raise MetadataError(f"Worktree path does not exist or is not a directory: {worktree_path}")

    res = _run_git(["rev-parse", "--is-inside-work-tree"], worktree_path)
    if res.returncode != 0:
        raise MetadataError(f"Path is not a valid git worktree: {worktree_path}")

    ext_check = _run_git(["config", "--get", "extensions.worktreeConfig"], worktree_path)
    if ext_check.stdout.strip() != "true":
        _run_git(["config", "extensions.worktreeConfig", "true"], worktree_path)

    head_res = _run_git(["rev-parse", "HEAD"], worktree_path)
    if head_res.returncode != 0 or not head_res.stdout.strip():
        raise MetadataError(f"Could not resolve HEAD in worktree: {worktree_path}")
    initial_head = head_res.stdout.strip()

    if not base_oid:
        base_res = _run_git(["rev-parse", base_ref], worktree_path)
        if base_res.returncode != 0 or not base_res.stdout.strip():
            raise MetadataError(f"Could not resolve base ref {base_ref} in worktree: {worktree_path}")
        base_oid = base_res.stdout.strip()

    existing_id = _get_worktree_config("lifecycle-id", worktree_path)
    if existing_id:
        raise MetadataError(f"Worktree already carries immutable lifecycle ID: {existing_id}")

    lifecycle_id = uuid.uuid4().hex
    created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    _set_worktree_config("lifecycle-id", lifecycle_id, worktree_path)
    _set_worktree_config("created-at", created_at, worktree_path)
    _set_worktree_config("branch", branch, worktree_path)
    _set_worktree_config("base-ref", base_ref, worktree_path)
    _set_worktree_config("base-oid", base_oid, worktree_path)
    _set_worktree_config("initial-head", initial_head, worktree_path)

    clean_kind = controller_kind.strip().lower() if controller_kind else None
    clean_id = controller_id.strip() if controller_id else None

    if clean_kind:
        if clean_kind not in KNOWN_CONTROLLER_KINDS:
            raise MetadataError(
                f"Unknown controller kind '{clean_kind}'. Expected one of: {sorted(KNOWN_CONTROLLER_KINDS)}"
            )
        if clean_kind not in {"none", "manual"}:
            _set_worktree_config("controller-kind", clean_kind, worktree_path)
    if clean_id:
        _set_worktree_config("controller-id", clean_id, worktree_path)

    return read_metadata(worktree_path)


def read_metadata(worktree_path: Path) -> WorktreeLifecycleMetadata:
    if not worktree_path.is_dir():
        return WorktreeLifecycleMetadata(
            lifecycle_id=None,
            created_at=None,
            branch=None,
            base_ref=None,
            base_oid=None,
            initial_head=None,
            provenance_state="malformed",
            owner_state="unknown",
            deletion_authorized=False,
        )

    is_wt = _run_git(["rev-parse", "--is-inside-work-tree"], worktree_path)
    if is_wt.returncode != 0:
        return WorktreeLifecycleMetadata(
            lifecycle_id=None,
            created_at=None,
            branch=None,
            base_ref=None,
            base_oid=None,
            initial_head=None,
            provenance_state="unknown",
            owner_state="unknown",
            deletion_authorized=False,
        )

    lifecycle_id = _get_worktree_config("lifecycle-id", worktree_path)
    created_at = _get_worktree_config("created-at", worktree_path)
    branch = _get_worktree_config("branch", worktree_path)
    base_ref = _get_worktree_config("base-ref", worktree_path)
    base_oid = _get_worktree_config("base-oid", worktree_path)
    initial_head = _get_worktree_config("initial-head", worktree_path)
    controller_kind = _get_worktree_config("controller-kind", worktree_path)
    controller_id = _get_worktree_config("controller-id", worktree_path)
    manual_released_at = _get_worktree_config("manual-released-at", worktree_path)
    manual_released_by = _get_worktree_config("manual-released-by", worktree_path)

    if not lifecycle_id:
        return WorktreeLifecycleMetadata(
            lifecycle_id=None,
            created_at=None,
            branch=None,
            base_ref=None,
            base_oid=None,
            initial_head=None,
            provenance_state="legacy",
            owner_state="unknown",
            deletion_authorized=False,
        )

    missing_required = not all([created_at, branch, base_ref, base_oid, initial_head])
    valid_timestamp = False
    if created_at:
        try:
            datetime.fromisoformat(created_at.replace("Z", "+00:00"))
            valid_timestamp = True
        except ValueError:
            valid_timestamp = False

    valid_oid = bool(base_oid and re.match(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$", base_oid))
    valid_head = bool(initial_head and re.match(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$", initial_head))

    current_branch_res = _run_git(["branch", "--show-current"], worktree_path)
    current_branch = current_branch_res.stdout.strip()
    branch_matches = (not current_branch) or (current_branch == branch)

    renamed = False
    if not branch_matches and not missing_required and valid_head:
        recorded_ref = _run_git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], worktree_path)
        lineage = _run_git(["merge-base", "--is-ancestor", str(initial_head), "HEAD"], worktree_path)
        renamed = recorded_ref.returncode != 0 and lineage.returncode == 0

    if missing_required or not valid_timestamp or not valid_oid or not valid_head or not (branch_matches or renamed):
        return WorktreeLifecycleMetadata(
            lifecycle_id=lifecycle_id,
            created_at=created_at,
            branch=branch,
            base_ref=base_ref,
            base_oid=base_oid,
            initial_head=initial_head,
            controller_kind=controller_kind,
            controller_id=controller_id,
            manual_released_at=manual_released_at,
            manual_released_by=manual_released_by,
            provenance_state="malformed",
            owner_state="unknown",
            deletion_authorized=False,
        )

    if controller_kind and controller_kind not in KNOWN_CONTROLLER_KINDS:
        return WorktreeLifecycleMetadata(
            lifecycle_id=lifecycle_id,
            created_at=created_at,
            branch=branch,
            base_ref=base_ref,
            base_oid=base_oid,
            initial_head=initial_head,
            controller_kind=controller_kind,
            controller_id=controller_id,
            manual_released_at=manual_released_at,
            manual_released_by=manual_released_by,
            provenance_state="foreign",
            owner_state="unknown",
            deletion_authorized=False,
        )

    if manual_released_at:
        owner_state = "released"
    elif controller_kind and controller_kind not in {"none", "manual"}:
        owner_state = "controller"
    else:
        owner_state = "caller-owned"

    return WorktreeLifecycleMetadata(
        lifecycle_id=lifecycle_id,
        created_at=created_at,
        branch=branch,
        base_ref=base_ref,
        base_oid=base_oid,
        initial_head=initial_head,
        controller_kind=controller_kind,
        controller_id=controller_id,
        manual_released_at=manual_released_at,
        manual_released_by=manual_released_by,
        provenance_state="managed" if branch_matches else "renamed",
        owner_state=owner_state,
        deletion_authorized=False,
    )


def release_worktree(
    worktree_path: Path,
    released_by: Optional[str] = None,
) -> WorktreeLifecycleMetadata:
    meta = read_metadata(worktree_path)

    if meta.provenance_state != "managed":
        raise MetadataError(
            f"Cannot manually release worktree with provenance state '{meta.provenance_state}' (must be 'managed')"
        )

    if meta.controller_kind and meta.controller_kind not in {"none", "manual"}:
        raise MetadataError(
            f"Refusing manual release: worktree is controller-owned ({meta.controller_kind}). "
            "The controller manages release for controller-owned worktrees."
        )

    if meta.manual_released_at:
        return meta

    if not released_by:
        ident_res = _run_git(["config", "--get", "user.name"], worktree_path)
        released_by = ident_res.stdout.strip() or os.environ.get("USER", "unknown-caller")

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _set_worktree_config("manual-released-by", released_by, worktree_path)
    _set_worktree_config("manual-released-at", now, worktree_path)

    return read_metadata(worktree_path)


def remove_linked_worktree(
    primary: Path, worktree_path: Path, *, recheck: Optional[Callable[[], Optional[str]]] = None
) -> None:
    with worktree_lock(worktree_path):
        if _run_git(["symbolic-ref", "-q", "HEAD"], worktree_path).returncode:
            raise MetadataError("Refusing to remove a detached worktree")
        hold = removal_hold(worktree_path)
        problem = hold[1] if hold else recheck and recheck()
        if problem:
            raise MetadataError(f"Refusing: {problem}")
        result = _run_git(["worktree", "remove", str(worktree_path)], primary)
        if result.returncode:
            raise MetadataError(result.stderr.strip())


def main() -> int:
    parser = argparse.ArgumentParser(description=CLI_DESCRIPTION)
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_parser = subparsers.add_parser("init", help="Publish immutable metadata for a new worktree")
    init_parser.add_argument("--worktree-path", type=Path, required=True, help="Path to the created worktree")
    init_parser.add_argument("--branch", required=True, help="Created branch name")
    init_parser.add_argument("--base-ref", default="origin/develop", help="Base ref")
    init_parser.add_argument("--base-oid", help="Base commit OID (optional, autodetected)")
    init_parser.add_argument("--controller-kind", help="Controller kind (e.g. bossmode)")
    init_parser.add_argument("--controller-id", help="Controller stable ID")

    read_parser = subparsers.add_parser("read", help="Read worktree metadata")
    read_parser.add_argument("--worktree-path", type=Path, default=Path.cwd(), help="Path to worktree")
    read_parser.add_argument("--json", action="store_true", help="Output JSON")

    release_parser = subparsers.add_parser("release", help="Record manual owner-release")
    release_parser.add_argument("--worktree-path", type=Path, required=True, help="Path to worktree")
    release_parser.add_argument("--released-by", help="Operator or actor name")

    claim_parser = subparsers.add_parser("claim", help="Claim session ownership of a worktree")
    claim_parser.add_argument("--worktree-path", type=Path, default=Path.cwd(), help="Path to worktree")
    claim_parser.add_argument("--takeover", action="store_true", help="Replace a live owner")

    removal_parser = subparsers.add_parser("remove", help="Remove an eligible linked worktree without deleting its ref")
    removal_parser.add_argument("--worktree-path", type=Path, required=True)
    removal_parser.add_argument("--primary", type=Path, required=True)

    session_release_parser = subparsers.add_parser("session-release", help="Give up session ownership")
    session_release_parser.add_argument("--worktree-path", type=Path, default=Path.cwd(), help="Path to worktree")
    session_release_parser.add_argument("--force", action="store_true", help="Release another session's claim")

    args = parser.parse_args()

    try:
        if args.command == "init":
            meta = init_metadata(
                worktree_path=args.worktree_path,
                branch=args.branch,
                base_ref=args.base_ref,
                base_oid=args.base_oid,
                controller_kind=args.controller_kind,
                controller_id=args.controller_id,
            )
            print(
                f"Initialized lifecycle metadata for worktree: {args.worktree_path} (lifecycle_id: {meta.lifecycle_id})"
            )
            return 0

        elif args.command == "read":
            meta = read_metadata(args.worktree_path)
            if args.json:
                print(json.dumps(meta.to_dict(), indent=2))
            else:
                print(f"Worktree: {args.worktree_path.resolve()}")
                print(f"  Provenance State : {meta.provenance_state}")
                print(f"  Owner State      : {meta.owner_state}")
                print(f"  Lifecycle ID     : {meta.lifecycle_id or '<none>'}")
                print(f"  Created At       : {meta.created_at or '<none>'}")
                print(f"  Branch           : {meta.branch or '<none>'}")
                print(f"  Base Ref         : {meta.base_ref or '<none>'}")
                print(f"  Base OID         : {meta.base_oid or '<none>'}")
                print(f"  Initial Head     : {meta.initial_head or '<none>'}")
                if meta.controller_kind:
                    print(f"  Controller Kind  : {meta.controller_kind}")
                if meta.controller_id:
                    print(f"  Controller ID    : {meta.controller_id}")
                if meta.manual_released_at:
                    print(f"  Released At      : {meta.manual_released_at}")
                    print(f"  Released By      : {meta.manual_released_by or '<none>'}")
                print(f"  Deletion Auth    : {meta.deletion_authorized}")
            return 0

        elif args.command == "release":
            meta = release_worktree(args.worktree_path, released_by=args.released_by)
            print(
                f"Manual owner release recorded for worktree: {args.worktree_path} (released_at: {meta.manual_released_at})"
            )
            return 0

        elif args.command == "claim":
            claim_worktree(args.worktree_path, takeover=args.takeover)
            return 0

        elif args.command == "remove":
            remove_linked_worktree(args.primary, args.worktree_path)
            return 0

        elif args.command == "session-release":
            print(
                f"Session ownership {release_session_claim(args.worktree_path, force=args.force)}: {args.worktree_path}"
            )
            return 0

    except MetadataError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
