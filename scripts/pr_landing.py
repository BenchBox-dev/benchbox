#!/usr/bin/env python3

from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import BinaryIO

REPO_ROOT = Path(__file__).resolve().parents[1]
for _path in (REPO_ROOT, Path(__file__).resolve().parent):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import theseus_cli
from pr_open_rest import published_attribution_line

from _project.scripts import check_suites
from _project.scripts.soundness_manifest import any_soundness_path

CLI_DESCRIPTION = (
    "One cohesive revision/readiness/queue/follow-up helper behind the Make PR targets.\n"
    "\n"
    "Session history shows the failure modes this closes: queued-branch push\n"
    "rejection after readiness was armed, unpublished fixes riding along, wrong-PR\n"
    "operations from an inferred branch, and late-fix merges ahead of corrections.\n"
    "The contract:\n"
    "\n"
    "* Every mutation names the exact repository, PR number/node, expected head,\n"
    "  branch, and worktree. A PR resolved from a reused branch name alone is\n"
    "  refused (wrong-PR protection).\n"
    "* Readiness is withdrawn (auto-merge disabled and verified) before the first\n"
    "  edit. If the merge wins the race, the helper stops and preserves commits\n"
    "  for a correctly identified follow-up instead of modifying a closed PR.\n"
    "* Ready requires local/remote head agreement on the exact expected head, no\n"
    "  unpublished work, completed review evidence on that head, required checks\n"
    "  green at that head, and no durable hold. Enqueue re-checks the remote head\n"
    "  immediately before arming; a head change invalidates readiness.\n"
    "* Feature-batch readiness reads the batch evidence file (batch_evidence_path)\n"
    "  and a fresh tracker read: it binds the final head to the tracker, every\n"
    "  member receipt to an ancestor of that head, current acceptance to the final\n"
    "  head, the changed files to the recomputed diff and the member scopes, and\n"
    "  every member to a usable local review.\n"
    "* Follow-up state (pre-PR assembly through post-merge) persists with an\n"
    "  explicit owner and next action; retries are bounded to evidenced transient\n"
    "  failures on unchanged heads; terminal state is explicit, never inferred\n"
    "  from an empty PR list.\n"
    "\n"
    "All GitHub access goes through an injectable runner so tests replay races\n"
    "with fake hosted events. The live runner shells out to `gh`.\n"
)

HOLD_LABEL = "no-auto-merge"
RESULTS_POLICY = "docs/internal/adr/adr-results-policy.md"
LISTED_FILES_LIMIT = 3000
REQUIRED_CONTEXTS: tuple[str, ...] = (
    "core",
    "explorer",
    "results-data",
    "docs",
    "tooling",
)
TERMINAL_STATUS_FAILURES = frozenset({"failure", "error"})
STATUS_CONTEXTS_JQ = (
    r'.[] | [.context, .state, (.creator.login // ""), (.creator.type // ""), (.description // "")] | @tsv'
)
REVIEW_GATE_CONTEXT = "review-gate"
REVIEW_APP_LOGIN = "benchbox-review"
REVIEW_GATE_WAITING_PREFIX = "Waiting for review-verdict"
MAX_RERUNS_PER_JOB = 1
MAX_REENTRIES_PER_HEAD = 1
PREPARED_RECEIPT_SCHEMA = "prepared_work_v2"
BATCH_CAPABILITY_VERSION = 2
BATCH_STORE_SCHEMA_VERSION = 4
FULL_REVISION_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
REPOSITORY_PART_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
TODO_ID_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$")
MAX_TODO_ID_LEN = 128
BATCH_EVIDENCE_SCHEMA = "benchbox_batch_evidence_v2"
MEMBER_REVIEW_SCHEMA = "benchbox_member_review_v1"
DEVELOP_TRACKING_REF = "refs/remotes/origin/develop"
MEMBER_REVIEW_OUTCOMES = frozenset({"clear", "not-reviewed", "override"})
TRACKER_SHOW_COMMAND = ("uv", "run", "--project", "_project/scripts", "--locked", "--", "tractable", "batch", "show")
TRACKER_WINDOW_BUDGET = 6000
MAX_TRACKER_WINDOWS = 4096
FOLLOWUP_SCHEMA = "pr_followup_v2"
START_RECORD_SCHEMA = "pr_landing_start_v1"
FOLLOWUP_PHASES = frozenset(
    {"prepare", "pre-pr", "merge", "push", "review", "queue", "member-closeout", "post-merge", "blocked"}
)
MAX_FOLLOWUP_KEY_LEN = 128
MAX_FOLLOWUP_TEXT_LEN = 512
MAX_FOLLOWUP_MEMBERS = 64
MAX_FOLLOWUP_RECEIPTS = 64
MAX_FOLLOWUP_PROCESSED = 256
MAX_FOLLOWUP_RETRY_COUNT = 16
MAX_FOLLOWUP_BYTES = 64 * 1024


class LandingError(RuntimeError):
    pass


class WrongPR(LandingError):
    pass


class MergedRace(LandingError):
    pass


def state_dir(repo: Path) -> Path:
    override = os.environ.get("BENCHBOX_PR_LANDING_DIR")
    if override:
        return Path(override).expanduser()
    slug = hashlib.sha1(str(repo.resolve()).encode()).hexdigest()[:16]
    return Path.home() / ".benchbox" / "pr-landing" / slug


def start_record_path(repo: Path, branch: str) -> Path:
    if not branch or len(branch) > 512 or any(ord(char) < 32 for char in branch):
        raise LandingError("branch is invalid for a start-identity record")
    digest = hashlib.sha256(branch.encode("utf-8")).hexdigest()[:32]
    return state_dir(repo) / f"start-{digest}.json"


def _write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(data, indent=2) + "\n"
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        handle.write(encoded)
        handle.flush()
        os.fsync(handle.fileno())
    tmp.replace(path)


def record_start_identity(repo: Path, branch: str, identity: GitIdentity, pr: dict | None) -> Path:
    path = start_record_path(repo, branch)
    record = {
        "schema": START_RECORD_SCHEMA,
        "identity": asdict(identity),
        "pr": (pr or {}).get("number"),
        "pr_node_id": _pr_node_id(pr or {}) or None,
        "remote_head": (pr or {}).get("headRefOid"),
    }
    _write_json_atomic(path, record)
    return path


def load_start_identity(repo: Path, branch: str) -> dict | None:
    path = start_record_path(repo, branch)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("schema") == START_RECORD_SCHEMA else None


def require_start_identity(
    repo: Path,
    identity: GitIdentity,
    branch: str,
    *,
    pr_number: int | None = None,
    pr_node_id: str | None = None,
    require_unchanged_head: bool = False,
) -> dict:
    record = load_start_identity(repo, branch)
    if record is None or not isinstance(record.get("identity"), dict):
        raise LandingError("start identity is missing; run pr-landing-start before this transition")
    declared = record["identity"]
    for key, actual in (
        ("repository", identity.repository),
        ("branch", branch),
        ("worktree", identity.worktree),
        ("base", identity.base),
    ):
        if declared.get(key) != actual:
            raise LandingError(f"persisted start identity field {key!r} does not match the current checkout")
    recorded_lifecycle = declared.get("lifecycle_id")
    if recorded_lifecycle is not None and recorded_lifecycle != identity.lifecycle_id:
        raise LandingError("persisted start identity lifecycle does not match the current checkout")
    if require_unchanged_head and declared.get("head") != identity.head:
        raise LandingError("the checkout changed after start; withdraw must run before the first edit")
    recorded_pr = record.get("pr")
    if recorded_pr is not None and recorded_pr != pr_number:
        raise WrongPR(f"persisted start identity binds PR #{recorded_pr}, not declared PR #{pr_number}")
    recorded_node = record.get("pr_node_id")
    if pr_node_id is not None and recorded_node is not None and recorded_node != pr_node_id:
        raise WrongPR("persisted start identity PR node id does not match the declared PR identity")
    return record


def batch_runtime_capability_available(repo: Path) -> bool:
    evidence_path = repo / "_project" / "analysis" / "batch-rollout-evidence.json"
    try:
        evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    runtime = evidence.get("runtime") if isinstance(evidence, dict) else None
    if not isinstance(runtime, dict):
        return False
    capability = runtime.get("tractable_batch")
    handshake = runtime.get("mcp_handshake")
    if not isinstance(capability, dict) or not isinstance(handshake, dict):
        return False
    version = capability.get("version")
    store_version = capability.get("store_schema_version")
    supported = capability.get("supported_schema_versions")
    return (
        isinstance(version, int)
        and not isinstance(version, bool)
        and version >= BATCH_CAPABILITY_VERSION
        and capability.get("receipt_schema") == PREPARED_RECEIPT_SCHEMA
        and isinstance(store_version, int)
        and not isinstance(store_version, bool)
        and store_version >= BATCH_STORE_SCHEMA_VERSION
        and isinstance(supported, list)
        and BATCH_STORE_SCHEMA_VERSION in supported
        and handshake.get("result") == "pass"
    )


def batch_mode_failures(
    evidence: ReadyEvidence,
    repo: Path,
    identity: GitIdentity,
    head: str | None,
    tracker: Callable[[str], dict],
    run: Runner | None = None,
    discover: Callable[..., tuple[str | None, str]] | None = None,
) -> list[str]:
    failures: list[str] = []
    repo_slug = identity.repository
    discovery_fn = discover or discover_batch
    active_run = run or live_run
    try:
        discovered_id, _rev = discovery_fn(
            active_run, repo_slug, identity.branch, evidence.pr_number, evidence.pr_node_id
        )
    except LandingError as exc:
        failures.append(f"authoritative tracker batch discovery failed: {exc}")
        return failures

    is_batch = discovered_id is not None or evidence.require_batch
    if not is_batch:
        return []

    if discovered_id is not None and getattr(evidence, "declared_delivery_mode", None) == "serial":
        failures.append(f"PR is registered as batch {discovered_id} but caller declared delivery_mode=serial")

    if discovered_id is None and evidence.require_batch and not evidence.batch_evidence:
        failures.append("require-batch asserted but PR is not a registered batch PR")
        return failures
    if not batch_runtime_capability_available(repo):
        failures.append(
            "batch delivery requires the active tractable runtime to advertise capability tractable_batch version 2, "
            f"receipt schema {PREPARED_RECEIPT_SCHEMA} and store schema {BATCH_STORE_SCHEMA_VERSION}"
        )
    batch = evidence.batch_evidence
    if not isinstance(batch, dict):
        failures.append("batch evidence is required for batch-mode readiness")
        return failures
    if head is None:
        return failures
    if batch.get("repository") != evidence.repository:
        failures.append("batch repository does not match the current checkout")
    if batch.get("integration_branch") != evidence.branch:
        failures.append("batch integration branch does not match the current checkout")
    if not isinstance(batch.get("integration_worktree"), str) or not _same_path(
        batch["integration_worktree"], identity.worktree
    ):
        failures.append("batch integration worktree does not match the current checkout")
    batch_id = batch.get("batch_id")
    if not isinstance(batch_id, str):
        failures.append("batch evidence lacks a batch_id")
        return failures
    if discovered_id is not None and batch_id != discovered_id:
        failures.append(f"batch evidence names {batch_id!r} but PR is registered as {discovered_id!r}")
        return failures
    try:
        fresh = tracker(batch_id)
    except LandingError as exc:
        failures.append(str(exc))
        return failures
    if fresh.get("lifecycle") != "active":
        failures.append(f"batch {batch_id} is not active in the tracker")
    final_pr = fresh.get("final_pr")
    if not isinstance(final_pr, dict) or final_pr.get("number") != evidence.pr_number:
        failures.append(f"batch {batch_id} is not bound to PR #{evidence.pr_number} in the tracker")
    if fresh.get("integration_branch") != evidence.branch:
        failures.append("tracker integration branch does not match the current checkout")
    failures.extend(check_batch_evidence(repo, batch, head, fresh))
    return failures


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=repo, check=True, text=True, capture_output=True, timeout=60)
    return proc.stdout.strip()


@dataclass
class GitIdentity:
    repo: str
    branch: str
    worktree: str
    head: str
    base: str | None
    upstream: str | None
    repository: str = ""
    lifecycle_id: str | None = None


def git_identity(repo: Path) -> GitIdentity:
    branch = _git(repo, "branch", "--show-current")
    if not branch:
        raise LandingError("detached HEAD has no branch identity; refuse to guess the PR")
    try:
        upstream = _git(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    except subprocess.CalledProcessError:
        upstream = None
    try:
        base = _git(repo, "rev-parse", "origin/develop")
    except subprocess.CalledProcessError:
        base = None
    try:
        lifecycle_id = _git(repo, "config", "--worktree", "--get", "benchbox.worktree.lifecycle-id")
    except subprocess.CalledProcessError:
        lifecycle_id = None
    repository = github_repository(_git(repo, "config", "--get", "remote.origin.url"))
    return GitIdentity(
        repo=str(repo.resolve()),
        repository=repository,
        branch=branch,
        worktree=_git(repo, "rev-parse", "--show-toplevel"),
        head=_git(repo, "rev-parse", "HEAD"),
        base=base,
        upstream=upstream,
        lifecycle_id=lifecycle_id,
    )


Runner = Callable[[list[str]], tuple[int, str]]


def live_run(cmd: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(cmd, text=True, capture_output=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LandingError(f"cannot run the tracker read: {exc}") from exc
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def normalize_github_repository(value: object) -> str:
    if not isinstance(value, str) or not value or any(ord(char) < 32 for char in value):
        raise LandingError("repository must be a GitHub owner/name identity")
    parts = value.split("/")
    if len(parts) != 2 or not all(REPOSITORY_PART_RE.fullmatch(part) for part in parts):
        raise LandingError(f"repository must be a GitHub owner/name identity, got {value!r}")
    return "/".join(part.lower() for part in parts)


def github_repository(origin_url: str) -> str:
    if not isinstance(origin_url, str) or not origin_url or any(ord(char) < 32 for char in origin_url):
        raise LandingError("origin remote is missing or malformed; refusing repository binding")
    match = re.fullmatch(r"git@github\.com:([^/]+)/([^/]+?)(?:\.git)?", origin_url, re.IGNORECASE)
    if match:
        return normalize_github_repository(f"{match.group(1)}/{match.group(2)}")
    match = re.fullmatch(
        r"(?:https|ssh)://(?:git@)?github\.com/([^/]+)/([^/]+?)(?:\.git)?/?", origin_url, re.IGNORECASE
    )
    if match:
        return normalize_github_repository(f"{match.group(1)}/{match.group(2)}")
    raise LandingError(f"origin remote is not a supported GitHub URL or SSH form: {origin_url!r}")


def _pr_node_id(pr: dict) -> str:
    return str(pr.get("node_id") or pr.get("id") or "")


def _check_pr_identity(
    pr: dict,
    *,
    branch: str | None = None,
    number: int | None = None,
    node_id: str | None = None,
    head: str | None = None,
) -> None:
    if branch is not None and pr.get("headRefName") != branch:
        raise WrongPR(
            f"resolved PR #{pr.get('number')} points at {pr.get('headRefName')!r}, "
            f"not declared branch {branch!r}; refusing wrong-PR operation"
        )
    if number is not None and pr.get("number") != number:
        raise WrongPR(f"resolved PR #{pr.get('number')} is not declared PR #{number}")
    if node_id is not None and _pr_node_id(pr) != node_id:
        raise WrongPR(f"PR #{pr.get('number')} node id does not match the declared PR identity")
    if head is not None and pr.get("headRefOid") != head:
        raise WrongPR(f"PR #{pr.get('number')} head does not match the declared PR identity")


def _require_revision(value: object, label: str) -> str:
    if not isinstance(value, str) or not FULL_REVISION_RE.fullmatch(value):
        raise LandingError(f"{label} must be a full lowercase commit SHA")
    return value


def _same_path(left: str, right: str) -> bool:
    try:
        return Path(left).resolve() == Path(right).resolve()
    except (OSError, RuntimeError):
        return os.path.abspath(left) == os.path.abspath(right)


def check_worktree_binding(
    identity: GitIdentity,
    *,
    repository: str | None = None,
    branch: str | None = None,
    worktree: str | None = None,
    worktree_id: str | None = None,
) -> None:
    if repository is not None and normalize_github_repository(repository) != identity.repository:
        raise LandingError(f"repository binding {repository!r} does not match {identity.repository!r}")
    if branch is not None and branch != identity.branch:
        raise LandingError(f"branch binding {branch!r} does not match {identity.branch!r}")
    if worktree is not None and not _same_path(worktree, identity.worktree):
        raise LandingError(f"worktree binding {worktree!r} does not match {identity.worktree!r}")
    if worktree_id is not None and worktree_id not in {identity.worktree, identity.lifecycle_id}:
        raise LandingError("worktree lifecycle identity does not match the current checkout")


def resolve_pr(
    run: Runner,
    repo_full: str,
    branch: str,
    *,
    expected_number: int | None = None,
    expected_node_id: str | None = None,
    expected_head: str | None = None,
) -> dict | None:
    repo_full = normalize_github_repository(repo_full)
    if expected_head is not None:
        _require_revision(expected_head, "expected head")
    rc, out = run(
        [
            "gh",
            "pr",
            "list",
            "--repo",
            repo_full,
            "--base",
            "develop",
            "--head",
            branch,
            "--state",
            "open",
            "--json",
            "number,id,url,headRefName,headRefOid,labels,reviewDecision",
        ]
    )
    if rc != 0:
        raise LandingError(f"gh pr list failed for branch {branch!r}")
    try:
        matches = json.loads(out or "[]")
    except ValueError as exc:
        raise LandingError(f"unparseable gh pr list output: {exc}") from exc
    if not isinstance(matches, list):
        raise LandingError("gh pr list returned a non-list payload; refusing to guess")
    if not matches:
        return None
    if len(matches) != 1:
        raise WrongPR(f"branch {branch!r} has {len(matches)} open develop PRs; refusing to guess")
    pr = matches[0]
    _check_pr_identity(
        pr,
        branch=branch,
        number=expected_number,
        node_id=expected_node_id,
        head=expected_head,
    )
    return pr


def unpublished_work(repo: Path) -> list[str]:
    problems: list[str] = []
    if _git(repo, "status", "--porcelain=v1"):
        problems.append("uncommitted working-tree changes")
    try:
        ahead = int(_git(repo, "rev-list", "--count", "@{u}..HEAD") or 0)
        behind = int(_git(repo, "rev-list", "--count", "HEAD..@{u}") or 0)
    except subprocess.CalledProcessError:
        return problems + ["no upstream tracking branch to compare"]
    if ahead:
        problems.append(f"{ahead} local commit(s) not pushed to upstream")
    if behind:
        problems.append(f"upstream is {behind} commit(s) ahead of local HEAD")
    return problems


def attribution_refusals(view: dict) -> list[str]:
    line = published_attribution_line(str(view.get("title") or ""), str(view.get("body") or ""))
    if line is None:
        return []
    return [
        "the PR title or body carries a prohibited agent or service attribution "
        f"(AGENTS.md [COMMIT-IDENTITY-001]); remove it: {line}"
    ]


def view_pr(
    run: Runner,
    repo_full: str,
    pr_number: int,
    *,
    expected_branch: str | None = None,
    expected_node_id: str | None = None,
    expected_head: str | None = None,
) -> dict:
    repo_full = normalize_github_repository(repo_full)
    if expected_head is not None:
        _require_revision(expected_head, "expected head")
    rc, out = run(
        [
            "gh",
            "pr",
            "view",
            "--repo",
            repo_full,
            str(pr_number),
            "--json",
            "number,state,autoMergeRequest,labels,id,headRefName,headRefOid,baseRefName,reviewDecision,title,body",
        ]
    )
    if rc != 0:
        raise LandingError(f"gh pr view failed for PR #{pr_number}")
    try:
        pr = json.loads(out or "{}")
    except ValueError as exc:
        raise LandingError(f"unparseable gh pr view output: {exc}") from exc
    if not isinstance(pr, dict):
        raise LandingError(f"gh pr view returned a non-object payload for PR #{pr_number}")
    _check_pr_identity(
        pr,
        branch=expected_branch,
        number=pr_number if expected_branch or expected_node_id or expected_head else None,
        node_id=expected_node_id,
        head=expected_head,
    )
    return pr


def withdraw_readiness(
    run: Runner,
    repo_full: str,
    pr_number: int,
    *,
    expected_branch: str | None = None,
    expected_node_id: str | None = None,
    expected_head: str | None = None,
) -> dict:
    pr = view_pr(
        run,
        repo_full,
        pr_number,
        expected_branch=expected_branch,
        expected_node_id=expected_node_id,
        expected_head=expected_head,
    )
    if str(pr.get("state", "")).upper() in ("MERGED", "CLOSED"):
        raise MergedRace(
            f"PR #{pr_number} is {pr.get('state')}; merge won the race. "
            "Stop modifying; preserve commits for a correctly identified follow-up."
        )
    if pr.get("autoMergeRequest"):
        rc, out = run(["gh", "pr", "merge", "--repo", repo_full, "--disable-auto", str(pr_number)])
        if rc != 0:
            raise LandingError(f"could not disable auto-merge on PR #{pr_number}: {out.strip()[:200]}")
        bound_node_id = expected_node_id or _pr_node_id(pr) or None
        if expected_node_id is not None or expected_head is not None:
            reverified = view_pr(
                run,
                repo_full,
                pr_number,
                expected_branch=expected_branch,
                expected_node_id=bound_node_id,
                expected_head=expected_head,
            )
        else:
            rc, out = run(["gh", "pr", "view", "--repo", repo_full, str(pr_number), "--json", "autoMergeRequest"])
            if rc != 0:
                raise LandingError(f"could not re-read PR #{pr_number} after disabling auto-merge")
            try:
                reverified = json.loads(out or "{}")
            except ValueError as exc:
                raise LandingError(f"unparseable re-verification output: {exc}") from exc
            if not isinstance(reverified, dict):
                raise LandingError(f"unparseable re-verification output for PR #{pr_number}")
        if reverified.get("autoMergeRequest"):
            raise LandingError(f"auto-merge still armed on PR #{pr_number} after disable; refusing revision")
        return {"pr": pr_number, "withdrew": "auto-merge", "verified": True}
    return {"pr": pr_number, "withdrew": "nothing-armed", "verified": True}


@dataclass
class ReadyEvidence:
    expected_head: str
    review_decision: str
    dispositions_complete: bool
    check_runs: list
    required: tuple = REQUIRED_CONTEXTS
    hold_labels: list | None = None
    soundness_paths_changed: bool = False
    maintainer_approved: bool = False
    review_gate_state: str | None = None
    batch_evidence: dict | None = None
    require_batch: bool = False
    repository: str | None = None
    branch: str | None = None
    worktree: str | None = None
    worktree_id: str | None = None
    pr_number: int | None = None
    pr_node_id: str | None = None
    declared_delivery_mode: str | None = None


def live_check_runs(run: Runner, repo_full: str, head: str) -> list[dict]:
    rc, out = run(
        [
            "gh",
            "api",
            "--paginate",
            "--jq",
            check_suites.LATEST_JQ,
            check_suites.latest_check_runs_endpoint(repo_full, head),
        ]
    )
    if rc != 0:
        raise LandingError(f"live check verification failed for {head[:12]}")
    try:
        return check_suites.parse_check_run_lines(out)
    except ValueError as exc:
        raise LandingError(f"unparseable live check payload: {exc}") from exc


def live_check_verdicts(run: Runner, repo_full: str, head: str) -> dict[str, dict]:
    return check_suites.verdicts(live_check_runs(run, repo_full, head))


def ruleset_required_contexts(run: Runner, repo_full: str, branch: str) -> tuple[str, ...]:
    rc, out = run(
        [
            "gh",
            "api",
            "--jq",
            check_suites.REQUIRED_CONTEXTS_JQ,
            check_suites.required_contexts_endpoint(repo_full, branch),
        ]
    )
    if rc != 0:
        raise LandingError(f"could not read the required checks of {branch!r}: {out.strip()[:200]}")
    try:
        return check_suites.parse_required_contexts(out)
    except ValueError as exc:
        raise LandingError(str(exc)) from exc


def _hidden_failures(run: Runner, repo_full: str, branch: str, records: list[dict]) -> list[str]:
    required = ruleset_required_contexts(run, repo_full, branch)
    return check_suites.hidden_failure_reasons(check_suites.evaluate(records, required, check_suites.NON_BLOCKING))


def hidden_failed_suites(run: Runner, repo_full: str, branch: str, head: str) -> list[str]:
    return _hidden_failures(run, repo_full, branch, live_check_runs(run, repo_full, head))


def review_gate_waiting(description: str, head: str) -> bool:
    if description.startswith(f"review: waiting for the review's verdict on {head},"):
        return True
    return description.startswith(REVIEW_GATE_WAITING_PREFIX) and f"Stand-in review: APPROVE {head}" in description


def _live_status_rows(run: Runner, repo_full: str, head: str) -> dict[str, tuple[str, str]]:
    rc, out = run(
        [
            "gh",
            "api",
            "--paginate",
            "--jq",
            STATUS_CONTEXTS_JQ,
            f"repos/{repo_full}/commits/{head}/statuses?per_page=100",
        ]
    )
    if rc != 0:
        raise LandingError(f"live status verification failed for {head[:12]}")
    rows: dict[str, tuple[str, str]] = {}
    for line in out.splitlines():
        parts = line.rstrip("\n").split("\t", 4)
        if len(parts) < 2 or parts[0] in rows:
            continue
        name, state, login, account_type, description = [*parts, "", "", ""][:5]
        if name == REVIEW_GATE_CONTEXT and (login.removesuffix("[bot]") != REVIEW_APP_LOGIN or account_type != "Bot"):
            continue
        rows[name] = (state, description)
    return rows


def live_commit_statuses(run: Runner, repo_full: str, head: str) -> dict[str, str]:
    statuses: dict[str, str] = {}
    for name, (state, description) in _live_status_rows(run, repo_full, head).items():
        waiting = name == REVIEW_GATE_CONTEXT and state == "failure" and review_gate_waiting(description, head)
        statuses[name] = "pending" if waiting else state
    return statuses


def changes_results_policy(run: Runner, repo_full: str, number: int) -> bool:
    names = ".[] | .filename, (.previous_filename // empty)"
    endpoint = f"repos/{repo_full}/pulls/{number}/files?per_page=100"
    rc, out = run(["gh", "api", "--paginate", "--jq", names, endpoint])
    if rc != 0:
        raise LandingError(f"cannot list the files changed by PR #{number}: {out.strip()[:200]}")
    listed = out.splitlines()
    return RESULTS_POLICY in listed or len(listed) >= LISTED_FILES_LIMIT


def live_review_gate(run: Runner, repo_full: str, head: str) -> tuple[str, str]:
    return _live_status_rows(run, repo_full, head).get(REVIEW_GATE_CONTEXT, ("", ""))


def visible_required_failure_reasons(
    run: Runner, repo_full: str, head: str, evaluations: Mapping[str, check_suites.NameEvaluation]
) -> list[str]:
    statuses = live_commit_statuses(run, repo_full, head)
    reasons: list[str] = []
    for name, item in evaluations.items():
        suites = item.suites
        if suites and suites[0].completed and suites[0].conclusion not in check_suites.NON_BLOCKING:
            reasons.append(
                f"required check {name!r} completed with conclusion {suites[0].conclusion!r} "
                f"on {head[:9]}; pending checks do not block arming"
            )
        state = statuses.get(name)
        if state in TERMINAL_STATUS_FAILURES:
            reasons.append(
                f"required status {name!r} completed with state {state!r} "
                f"on {head[:9]}; pending checks do not block arming"
            )
    return reasons


def verify_evidence_live(run: Runner, repo_full: str, pr: dict, evidence: ReadyEvidence) -> None:
    head = evidence.expected_head
    _check_pr_identity(
        pr,
        branch=evidence.branch,
        number=evidence.pr_number,
        node_id=evidence.pr_node_id,
        head=head,
    )
    records = live_check_runs(run, repo_full, head)
    verdicts = check_suites.verdicts(records)
    for name in evidence.required:
        live = verdicts.get(name)
        if live is None:
            raise LandingError(f"live verification: required context {name!r} has no check run at {head[:12]}")
        if str(live.get("head_sha") or "") != head or live.get("conclusion") != "success":
            raise LandingError(
                f"live verification: {name!r} is {live.get('conclusion')} "
                f"at {str(live.get('head_sha') or '')[:12]}, not success at {head[:12]}"
                f" (suite {live.get('suite_id')}, {live.get('url') or 'no run URL'})"
            )
    for reason in _hidden_failures(run, repo_full, str(pr.get("baseRefName") or "develop"), records):
        raise LandingError(f"live verification: {reason}")
    live_decision = str(pr.get("reviewDecision") or "")
    if live_decision != evidence.review_decision:
        raise LandingError(
            f"live verification: review decision is {live_decision!r}, evidence claims {evidence.review_decision!r}"
        )
    live_labels = {str(label.get("name") or "") for label in pr.get("labels") or []}
    if HOLD_LABEL in live_labels:
        raise LandingError(f"live verification: durable hold label {HOLD_LABEL!r} is present")
    for claimed in evidence.hold_labels or []:
        if claimed not in live_labels:
            raise LandingError(f"live verification: claimed label {claimed!r} absent from live labels")
    if unresolved_review_threads(run, repo_full, int(pr.get("number") or 0)):
        raise LandingError("live verification: unresolved review threads remain (outdated ones included)")


def unresolved_review_threads(run: Runner, repo_full: str, pr_number: int) -> list[dict]:
    return [
        thread
        for thread in review_threads(run, repo_full, pr_number, "id isResolved isOutdated path")
        if isinstance(thread, dict) and not thread.get("isResolved")
    ]


def describe_unresolved_threads(threads: Sequence[dict]) -> str:
    named = ", ".join(
        f"{thread.get('path') or thread.get('id') or 'unnamed thread'}{' (outdated)' if thread.get('isOutdated') else ''}"
        for thread in threads
    )
    return (
        f"{len(threads)} unresolved review thread(s) block the merge, outdated ones included, because the ruleset "
        f"requires every conversation to be resolved: {named}"
    )


def review_threads(
    run: Runner, repo_full: str, pr_number: int, fields: str = "id isResolved isOutdated"
) -> Iterator[object]:
    try:
        owner, name = repo_full.split("/", 1)
    except ValueError as exc:
        raise LandingError(f"repository must be owner/name, got {repo_full!r}") from exc
    if not owner or not name or not pr_number:
        raise LandingError("live review-thread verification lacks a repository or PR number")
    query = (
        """
      query($owner:String!, $name:String!, $number:Int!, $cursor:String) {
        repository(owner:$owner, name:$name) {
          pullRequest(number:$number) {
            reviewThreads(first:100, after:$cursor) {
              nodes { """
        + fields
        + """ }
              pageInfo { hasNextPage endCursor }
            }
          }
        }
      }
    """
    )
    cursor: str | None = None
    seen_cursors: set[str] = set()
    while True:
        cmd = [
            "gh",
            "api",
            "graphql",
            "-f",
            f"query={query}",
            "-F",
            f"owner={owner}",
            "-F",
            f"name={name}",
            "-F",
            f"number={pr_number}",
        ]
        if cursor is not None:
            cmd.extend(["-F", f"cursor={cursor}"])
        rc, out = run(cmd)
        if rc != 0:
            raise LandingError(f"live review-thread verification failed for PR #{pr_number}")
        try:
            payload = json.loads(out or "{}")
            threads = payload["data"]["repository"]["pullRequest"]["reviewThreads"]
            nodes = threads["nodes"]
            page = threads["pageInfo"]
        except (KeyError, TypeError, ValueError) as exc:
            raise LandingError(f"unparseable live review-thread payload for PR #{pr_number}") from exc
        if not isinstance(nodes, list):
            raise LandingError(f"live review threads for PR #{pr_number} are not a list")
        yield from nodes
        if not page.get("hasNextPage"):
            return
        next_cursor = str(page.get("endCursor") or "")
        if not next_cursor or next_cursor in seen_cursors:
            raise LandingError("live review-thread pagination did not advance; refusing")
        seen_cursors.add(next_cursor)
        cursor = next_cursor


def checks_green_at_head(check_runs: list, required: tuple, head: str) -> list[str]:
    failures: list[str] = []
    for name in required:
        matches = [run for run in check_runs if run.get("name") == name]
        if not matches:
            failures.append(f"{name}: no check run observed")
            continue
        latest = max(matches, key=lambda run: str(run.get("started_at") or ""))
        if latest.get("head_sha") != head:
            failures.append(f"{name}: latest run bound to {str(latest.get('head_sha'))[:12]}, not expected head")
        elif latest.get("status") != "completed" or latest.get("conclusion") != "success":
            failures.append(f"{name}: {latest.get('status')}/{latest.get('conclusion')}")
    return failures


def _revision(value: object) -> str | None:
    return value if isinstance(value, str) and FULL_REVISION_RE.fullmatch(value) else None


def _is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    try:
        subprocess.run(
            ["git", "merge-base", "--is-ancestor", ancestor, descendant],
            cwd=repo,
            check=True,
            capture_output=True,
            timeout=60,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return False
    return True


def _tracker_stdout(cmd: list[str], timeout: float = 120) -> tuple[int, str]:
    try:
        proc = subprocess.run(cmd, text=True, capture_output=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LandingError(f"cannot run the tracker read: {exc}") from exc
    return proc.returncode, (proc.stdout or "") if proc.returncode == 0 else (proc.stdout or "") + (proc.stderr or "")


def _tracker_call(run: Runner, batch_id: str, *options: str) -> dict:
    code, out = run([*TRACKER_SHOW_COMMAND, batch_id, *options])
    try:
        envelope = json.loads(out)
    except ValueError as exc:
        raise LandingError(f"cannot read tracker batch {batch_id}: unparseable output (exit {code})") from exc
    if not isinstance(envelope, dict):
        raise LandingError(f"cannot read tracker batch {batch_id}: unexpected output (exit {code})")
    if code != 0 or envelope.get("ok") is not True or not isinstance(envelope.get("data"), dict):
        raise LandingError(f"cannot read tracker batch {batch_id}: {str(envelope.get('error') or out)[:200]}")
    return envelope["data"]


def _tracker_section(run: Runner, batch_id: str, name: str, rev: str) -> object:
    windows: list[str] = []
    offset = 0
    for _ in range(MAX_TRACKER_WINDOWS):
        options = ("--field", name, "--offset", str(offset), "--budget", str(TRACKER_WINDOW_BUDGET), "--rev", rev)
        data = _tracker_call(run, batch_id, *options)
        if data.get("stale") or data.get("cached_rev") or data.get("rev") != rev:
            raise LandingError(f"tracker batch {batch_id} section {name} is stale or revision drifted from {rev}")
        window = data.get("window")
        if not isinstance(window, str):
            raise LandingError(f"tracker batch {batch_id} section {name} returned no window")
        windows.append(window)
        continuation = data.get("continuation")
        if continuation is None:
            try:
                return json.loads("".join(windows))
            except ValueError as exc:
                raise LandingError(f"tracker batch {batch_id} section {name} is not valid JSON") from exc
        if not isinstance(continuation, dict) or continuation.get("rev", rev) != rev or continuation.get("stale"):
            raise LandingError(f"tracker batch {batch_id} section {name} continuation is stale or malformed")
        next_offset = continuation.get("offset")
        if not isinstance(next_offset, int) or isinstance(next_offset, bool) or next_offset <= offset:
            raise LandingError(f"tracker batch {batch_id} section {name} did not advance")
        total = data.get("total")
        if isinstance(total, int) and not isinstance(total, bool) and next_offset >= total:
            raise LandingError(f"tracker batch {batch_id} section {name} continues past its end")
        offset = next_offset
    raise LandingError(f"tracker batch {batch_id} section {name} exceeds the read bound")


def _batch_summary(run: Runner, batch_id: str) -> tuple[dict, str]:
    if len(batch_id) > MAX_TODO_ID_LEN or not TODO_ID_RE.fullmatch(batch_id):
        raise LandingError(f"batch id {batch_id!r} is not a tracker batch id")
    summary = _tracker_call(run, batch_id)
    rev = summary.get("rev")
    if summary.get("stale") or not isinstance(rev, str) or not rev:
        raise LandingError(f"tracker batch {batch_id} read is stale or unrevisioned; refusing")
    return summary, rev


def read_batch_lifecycle(batch_id: str, run: Runner = _tracker_stdout) -> object:
    return _batch_summary(run, batch_id)[0].get("lifecycle")


def read_batch_tracker(batch_id: str, run: Runner = _tracker_stdout) -> dict:
    summary, rev = _batch_summary(run, batch_id)
    sections = summary.get("sections")
    if not isinstance(sections, dict):
        raise LandingError(f"tracker batch {batch_id} read has no sections")
    tracker = {key: value for key, value in summary.items() if key != "sections"}
    for name in sections:
        if name not in tracker:
            tracker[name] = _tracker_section(run, batch_id, name, rev)
    return tracker


def _load_batch_evidence(repo: Path, path_value: object) -> dict | None:
    if path_value is None:
        return None
    if not isinstance(path_value, str) or not path_value:
        raise LandingError("batch_evidence_path must be a non-empty path")
    path = Path(path_value)
    try:
        data = json.loads((path if path.is_absolute() else repo / path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LandingError(f"unreadable batch evidence file: {exc}") from exc
    if not isinstance(data, dict):
        raise LandingError("batch evidence must be a JSON object")
    return data


def _tracker_members(tracker: dict) -> list[str]:
    rows = tracker.get("members")
    if not isinstance(rows, list):
        return []
    return [member for row in rows if isinstance(member := row.get("id") if isinstance(row, dict) else row, str)]


def _tracker_map(tracker: dict, key: str) -> dict:
    value = tracker.get(key)
    return value if isinstance(value, dict) else {}


def _batch_scope_paths(
    repo: Path, head: str, tracker: dict, receipts: dict, *, start_head: str | None = None
) -> tuple[set[str], list[str]]:
    entries = []
    failures: list[str] = []
    has_merge = False
    log = tracker.get("integration_log")
    for entry in log if isinstance(log, list) else []:
        if not isinstance(entry, dict):
            continue
        if entry.get("kind") == "fix":
            entries.append(entry)
            continue
        if entry.get("kind") != "develop-merge":
            continue
        merge = _revision(entry.get("head"))
        label = f"develop-merge {merge or entry.get('seq')}"
        if merge is None or not _is_ancestor(repo, merge, head):
            failures.append(f"{label} head is not an ancestor of the PR head")
            continue
        try:
            parents = _git(repo, "rev-list", "--parents", "-n", "1", merge).split()[1:]
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
            failures.append(f"{label} head could not be read from Git")
            continue
        if len(parents) != 2:
            failures.append(f"{label} head is not a two-parent merge")
            continue
        if not _is_ancestor(repo, parents[1], DEVELOP_TRACKING_REF):
            failures.append(f"{label} merged parent is not an ancestor of origin/develop")
            continue
        if entry.get("merged_parent") != parents[1]:
            failures.append(f"{label} recorded develop parent does not match its second parent")
            continue
        has_merge = True
        entries.append(entry)
    if failures or (start_head is None and not has_merge):
        return set(), failures

    receipt_paths = []
    for member, receipt in receipts.items():
        paths = receipt.get("changed_files") if isinstance(receipt, dict) else None
        if not isinstance(paths, list) or any(not isinstance(path, str) or not path for path in paths):
            return set(), [f"member {member} receipt does not have a valid changed_files list"]
        receipt_paths.append({"changed_files": paths})

    scripts_project = REPO_ROOT / "_project" / "scripts"
    request = {
        "head": head,
        "start_head": start_head,
        "integration_log": entries,
        "receipts": receipt_paths,
    }
    try:
        result = subprocess.run(
            [sys.executable, "-I", str(scripts_project / "batch_scope_paths.py")],
            input=json.dumps(request),
            text=True,
            capture_output=True,
            cwd=repo,
            timeout=120,
        )
        if result.returncode:
            return set(), [f"pinned Tractable could not calculate batch scope: {result.stderr.strip()}"]
        return set(json.loads(result.stdout)), []
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        return set(), [f"pinned Tractable could not calculate batch scope: {exc}"]


def develop_exclusions(repo: Path, head: str, tracker: dict, receipts: dict) -> tuple[set[str], list[str]]:
    return _batch_scope_paths(repo, head, tracker, receipts)


def batch_changed_files(repo: Path, head: str, tracker: dict, receipts: dict) -> tuple[set[str], list[str]]:
    start_head = _revision(tracker.get("start_head"))
    if start_head is None:
        return set(), ["tracker start head is not a full revision"]
    return _batch_scope_paths(repo, head, tracker, receipts, start_head=start_head)


def _check_evidence_binding(repo: Path, evidence: dict, head: str, tracker: dict) -> list[str]:
    failures: list[str] = []
    if evidence.get("schema") != BATCH_EVIDENCE_SCHEMA:
        failures.append(f"batch evidence schema is not {BATCH_EVIDENCE_SCHEMA}")
    if evidence.get("batch_id") != tracker.get("batch_id"):
        failures.append("batch evidence names a different batch than the tracker")
    if _revision(head) is None:
        failures.append("batch evidence check requires a full head revision")
    if evidence.get("final_head") != head:
        failures.append("batch evidence final_head is not the PR head")
    if tracker.get("integration_head") != head:
        failures.append("tracker integration head is not the PR head")
    final_pr = tracker.get("final_pr")
    if not isinstance(final_pr, dict) or final_pr.get("head") != head:
        failures.append("tracker final PR binding is not at the PR head")
    recorded = evidence.get("tracker")
    if not isinstance(recorded, dict):
        failures.append("batch evidence lacks the tracker read it was built from")
    else:
        failures.extend(
            f"tracker {key} changed since the batch evidence was built"
            for key in ("integration_head", "final_pr", "members", "receipts")
            if recorded.get(key) != tracker.get(key)
        )
    worktree = tracker.get("integration_worktree")
    if not isinstance(worktree, str) or not _same_path(worktree, str(repo)):
        failures.append("tracker integration worktree is not the current checkout")
    try:
        if _git(repo, "rev-parse", "HEAD") != head:
            failures.append("current integration checkout HEAD is not the PR head")
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        failures.append("could not read the current integration checkout HEAD")
    return failures


def _check_evidence_receipts(repo: Path, members: list[str], receipts: dict, head: str) -> list[str]:
    failures: list[str] = []
    for member in members:
        receipt = receipts.get(member)
        if not isinstance(receipt, dict) or receipt.get("schema") != PREPARED_RECEIPT_SCHEMA:
            failures.append(f"member {member} lacks a {PREPARED_RECEIPT_SCHEMA} receipt")
            continue
        accepted = _revision(receipt.get("accepted_head"))
        if accepted is None or not _is_ancestor(repo, accepted, head):
            failures.append(f"member {member} accepted head is not an ancestor of the PR head")
    return failures


def _check_evidence_acceptance(repo: Path, evidence: dict, head: str, tracker: dict, receipts: dict) -> list[str]:
    failures: list[str] = []
    acceptance = evidence.get("current_acceptance")
    if not isinstance(acceptance, dict):
        return ["batch evidence lacks current_acceptance"]
    failures.extend(
        f"current acceptance is missing for member {member}"
        for member in _tracker_members(tracker)
        if member not in acceptance
    )
    worktree = tracker.get("integration_worktree")
    for member, row in sorted(acceptance.items()):
        receipt = receipts.get(member)
        verification = receipt.get("verification") if isinstance(receipt, dict) else None
        if not isinstance(verification, dict):
            failures.append(f"current acceptance names member {member} without a prepared receipt")
            continue
        if not isinstance(row, dict):
            failures.append(f"current acceptance for member {member} is not an object")
            continue
        if row.get("status") != "passed" or row.get("clean") is not True:
            failures.append(f"current acceptance for member {member} is not passed and clean")
        if row.get("revision") != head:
            failures.append(f"current acceptance for member {member} is not at the PR head")
        if not isinstance(row.get("worktree"), str) or not isinstance(worktree, str):
            failures.append(f"current acceptance for member {member} names no worktree")
        elif not _same_path(row["worktree"], worktree):
            failures.append(f"current acceptance for member {member} ran outside the integration worktree")
        if row.get("suite") != verification.get("suite") or row.get("command") != verification.get("command"):
            failures.append(f"current acceptance for member {member} is not its own receipt verification")
        failures.extend(_check_ran_command(member, row, verification.get("command"), evidence))
    return failures


def _command_without_paths(command: object, dropped: set[str]) -> list | None:
    if not isinstance(command, list):
        return None
    if not dropped:
        return list(command)
    start = trailing_test_run_start(command)
    if start is None:
        return None
    return [*command[:start], *(arg for arg in command[start:] if str(arg).split("::", 1)[0] not in dropped)]


def _check_ran_command(member: str, row: dict, recorded: object, evidence: dict) -> list[str]:
    claimed = evidence.get("dropped_receipt_paths", {})
    listed = claimed.get(member, []) if isinstance(claimed, dict) else []
    dropped = row.get("dropped_paths", [])
    if not isinstance(dropped, list) or not all(isinstance(path, str) for path in dropped):
        return [f"current acceptance for member {member} has malformed dropped_paths"]
    if not isinstance(listed, list) or sorted(dropped) != sorted(listed):
        return [f"current acceptance for member {member} dropped paths differ from the evidence dropped_receipt_paths"]
    if row.get("ran_command", recorded) != _command_without_paths(recorded, set(dropped)):
        return [f"current acceptance for member {member} ran a command other than its receipt minus the dropped paths"]
    return []


def _path_in_tree(repo: Path, head: str, path: str) -> bool:
    return subprocess.run(["git", "cat-file", "-e", f"{head}:{path}"], cwd=repo, capture_output=True).returncode == 0


TEST_RUN_ANCHORS = ("-q", "pytest")


def trailing_test_run_start(command: list) -> int | None:
    start = len(command)
    while start > 0 and isinstance(command[start - 1], str) and command[start - 1].startswith("tests/"):
        start -= 1
    if start == len(command) or start == 0 or command[start - 1] not in TEST_RUN_ANCHORS:
        return None
    return start


def _receipt_verification_paths(receipt: object) -> set[str]:
    verification = receipt.get("verification") if isinstance(receipt, dict) else None
    command = verification.get("command") if isinstance(verification, dict) else None
    if not isinstance(command, list) or "pytest" not in command:
        return set()
    start = trailing_test_run_start(command)
    if start is None:
        return set()
    return {arg.split("::", 1)[0] for arg in command[start:]}


def _git_stdout(repo: Path, *args: str) -> str | None:
    proc = subprocess.run(["git", *args], cwd=repo, check=False, capture_output=True, encoding="utf-8", timeout=120)
    return proc.stdout if proc.returncode == 0 else None


def _develop_anchors(repo: Path, tracker: dict) -> list[str] | None:
    start_head = _revision(tracker.get("start_head"))
    log = tracker.get("integration_log")
    if start_head is None or not isinstance(log, list):
        return None
    anchors = [start_head]
    for entry in log:
        if not isinstance(entry, dict) or entry.get("kind") != "develop-merge":
            continue
        merge = _revision(entry.get("head"))
        parents = _git_stdout(repo, "rev-list", "--parents", "-n", "1", merge) if merge else None
        if parents is None or len(parents.split()) != 3:
            return None
        anchors.append(parents.split()[2])
    return anchors


def _plainly_deleted(repo: Path, anchor: str, tip: str, path: str) -> bool:
    logged = _git_stdout(
        repo, "log", "--format=%H", "--no-renames", "--diff-filter=D", f"{anchor}..{tip}", "--", f":(literal){path}"
    )
    commits = logged.split() if logged else []
    if not commits:
        return False
    for commit in commits:
        shown = _git_stdout(repo, "show", "--format=", "--no-renames", "--name-status", "-z", "--diff-filter=A", commit)
        if shown is None or any(token.startswith("tests/") for token in shown.split("\0")[1::2]):
            return False
    return True


def develop_plainly_deleted(repo: Path, tracker: dict, path: str) -> bool:
    anchors = _develop_anchors(repo, tracker)
    if anchors is None:
        return False
    present = []
    for anchor in anchors:
        listed = _git_stdout(repo, "ls-tree", "--name-only", anchor, "--", path)
        if listed is None:
            return False
        if listed.strip():
            present.append(anchor)
    return bool(present) and all(_plainly_deleted(repo, anchor, DEVELOP_TRACKING_REF, path) for anchor in present)


def _check_evidence_dropped_paths(repo: Path, evidence: dict, head: str, tracker: dict, receipts: dict) -> list[str]:
    dropped = evidence.get("dropped_receipt_paths", {})
    if not isinstance(dropped, dict):
        return ["batch evidence dropped_receipt_paths is not an object"]
    excluded, _problems = develop_exclusions(repo, head, tracker, receipts)
    members = _tracker_members(tracker)
    failures = [f"dropped receipt paths name unknown member {member}" for member in sorted(set(dropped) - set(members))]
    for member in members:
        claimed = dropped.get(member, [])
        if not isinstance(claimed, list) or not all(isinstance(path, str) for path in claimed):
            failures.append(f"dropped receipt paths for {member} are malformed")
            continue
        named = _receipt_verification_paths(receipts.get(member))
        expected = {
            path
            for path in named
            if path in excluded and not _path_in_tree(repo, head, path) and develop_plainly_deleted(repo, tracker, path)
        }
        for path in sorted(set(claimed) - named):
            failures.append(f"dropped path {path} is not named by member {member}'s receipt command")
        for path in sorted(set(claimed) & named):
            if path not in excluded:
                failures.append(f"dropped path {path} was not removed by a recorded develop merge")
            elif _path_in_tree(repo, head, path):
                failures.append(f"dropped path {path} still exists at the PR head")
            elif not develop_plainly_deleted(repo, tracker, path):
                failures.append(
                    f"dropped path {path} was not plainly deleted by develop (a rename, replacement or unreadable diff)"
                )
        failures.extend(
            f"member {member} receipt path {path} was removed by a recorded develop merge but is not listed as dropped"
            for path in sorted(expected - set(claimed))
        )
    return failures


def _check_evidence_changed_files(repo: Path, evidence: dict, head: str, tracker: dict, receipts: dict) -> list[str]:
    actual, failures = batch_changed_files(repo, head, tracker, receipts)
    if failures:
        return failures
    claimed = evidence.get("changed_files")
    if not isinstance(claimed, list) or not all(isinstance(path, str) for path in claimed) or set(claimed) != actual:
        failures.append("batch evidence changed_files differ from the recomputed integration diff")
    scope = _tracker_map(tracker, "scope")
    allowed = [pattern for patterns in scope.values() if isinstance(patterns, list) for pattern in patterns]
    outside = sorted(
        path for path in actual if not any(isinstance(p, str) and fnmatch.fnmatch(path, p) for p in allowed)
    )
    failures.extend(f"changed path {path} matches no member scope" for path in outside)
    return failures


TRACKER_CONFIG = REPO_ROOT / ".tractable" / "config.json"


def _same_repository(value: object, repo: str) -> bool:
    try:
        expected = normalize_github_repository(repo)
    except LandingError:
        expected = github_repository(repo)
    for parse in (normalize_github_repository, github_repository):
        try:
            return parse(value) == expected
        except LandingError:
            continue
    return True


def tracker_state_revision(run: Runner = _tracker_stdout, config_path: Path = TRACKER_CONFIG) -> tuple[str, str, str]:
    if not config_path.is_file():
        raise LandingError(f"tracker configuration file not found: {config_path}")
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
        state_repo = github_repository(config["state_remote"])
        branch = config["state_branch"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise LandingError(f"cannot read the tracker configuration {config_path}: {exc}") from exc
    if not isinstance(branch, str) or not re.fullmatch(r"[A-Za-z0-9._/-]+", branch):
        raise LandingError(f"tracker state branch {branch!r} is malformed")
    code, out = run(["gh", "api", f"repos/{state_repo}/git/ref/heads/{branch}", "--jq", ".object.sha"])
    if code != 0 or not out.strip() or len(out.strip()) != 40:
        code, out = run(["git", "ls-remote", config["state_remote"], f"refs/heads/{branch}"])
        if code != 0 or not out.strip():
            raise LandingError(f"cannot resolve tracker state branch {state_repo}@{branch}: {out.strip()[:200]}")
        tip_sha = out.split()[0].strip()
    else:
        tip_sha = out.strip()
    return state_repo, branch, tip_sha


def pinned_tracker_batches(run: Runner = _tracker_stdout, config_path: Path = TRACKER_CONFIG) -> tuple[dict, str]:
    state_repo, branch, tip_sha = tracker_state_revision(run, config_path)
    code, out = run(
        [
            "gh",
            "api",
            "-H",
            "Accept: application/vnd.github.raw+json",
            f"repos/{state_repo}/contents/index.json?ref={tip_sha}",
        ]
    )
    if code != 0:
        raise LandingError(f"cannot read tracker index from {state_repo}@{tip_sha[:12]}: {out.strip()[:200]}")
    try:
        data = json.loads(out)
    except ValueError as exc:
        raise LandingError(f"tracker index from {state_repo}@{tip_sha[:12]} is not valid JSON") from exc
    batches = data.get("batches") if isinstance(data, dict) else None
    if not isinstance(batches, dict):
        raise LandingError("the tracker index has no readable batch registry")
    return batches, tip_sha


def discover_batch(
    run: Runner,
    repo_slug: str,
    branch: str | None,
    pr_number: int | None,
    pr_node_id: str | None,
    config_path: Path = TRACKER_CONFIG,
) -> tuple[str | None, str]:
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
        tracker_repo = github_repository(config.get("state_remote", ""))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise LandingError(f"cannot read the tracker configuration {config_path}: {exc}") from exc
    if not _same_repository(tracker_repo, repo_slug):
        return None, ""
    batches, rev = pinned_tracker_batches(run, config_path)
    matches: list[str] = []
    for batch_id, batch in sorted(batches.items()):
        if not isinstance(batch, dict) or batch.get("lifecycle") == "aborted":
            continue
        if not _same_repository(batch.get("repository"), repo_slug):
            continue
        if branch and branch.startswith(f"feat/{batch_id}--"):
            raise LandingError(f"branch {branch!r} is a member branch of batch {batch_id!r}; batch members open no PR")
        final = batch.get("final_pr") if isinstance(batch.get("final_pr"), dict) else {}
        matches_branch = bool(branch) and batch.get("integration_branch") == branch
        matches_number = bool(final) and pr_number is not None and final.get("number") == pr_number
        matches_node = bool(final) and bool(pr_node_id) and final.get("node_id") == pr_node_id
        if matches_branch or matches_number or matches_node:
            matches.append(batch_id)
    if len(matches) > 1:
        raise LandingError(
            f"ambiguous batch discovery for branch {branch!r} PR #{pr_number}: matches batches {matches}"
        )
    return (matches[0] if matches else None, rev)


def _check_evidence_reviews(repo: Path, evidence: dict, members: list[str], receipts: dict) -> list[str]:
    failures: list[str] = []
    has_reviews = isinstance(evidence.get("member_reviews"), dict)
    reviews = evidence["member_reviews"] if has_reviews else {}
    for member in members:
        receipt = receipts.get(member)
        if not isinstance(receipt, dict):
            failures.append(f"member {member} lacks a prepared receipt")
            continue
        verification = receipt.get("verification")
        review = verification.get("review") if isinstance(verification, dict) else None
        if not isinstance(review, dict) or review.get("schema") != MEMBER_REVIEW_SCHEMA:
            failures.append(f"member {member} receipt has no valid review record")
            continue
        if has_reviews and reviews.get(member) != review:
            failures.append(f"member {member} evidence review differs from the review retained in its receipt")
            continue
        if review.get("base_sha") != receipt.get("source_base") or review.get("head_sha") != receipt.get(
            "accepted_head"
        ):
            failures.append(f"member {member} review is bound to another range than its receipt")
        failures.extend(_review_binding_failures(repo, member, review, receipt))
        if review.get("outcome") not in MEMBER_REVIEW_OUTCOMES:
            failures.append(f"member {member} review outcome {review.get('outcome')!r} does not allow landing")
            continue
        trusted = _revision(review.get("trusted_sha"))
        if trusted is None or not _is_ancestor(repo, trusted, DEVELOP_TRACKING_REF):
            failures.append(f"member {member} review names no trusted commit that is an ancestor of origin/develop")
            continue
    return failures


def _review_binding_failures(repo: Path, member: str, review: dict, receipt: dict) -> list[str]:
    base, head = _revision(receipt.get("source_base")), _revision(receipt.get("accepted_head"))
    if base is None or head is None:
        return [f"member {member} receipt range is not two full revisions"]
    try:
        actual = theseus_cli.member_binding(repo, base, head, DEVELOP_TRACKING_REF)
    except (theseus_cli.TheseusError, OSError):
        return [f"member {member} review binding could not be recomputed from Git"]
    if any(review.get(key) != value for key, value in actual.items()):
        return [f"member {member} review does not match the patch and tree Git computes for its range"]
    return []


def check_batch_evidence(repo: Path, evidence: dict, head: str, tracker: dict) -> list[str]:
    if not isinstance(evidence, dict):
        return ["batch evidence must be an object"]
    if not isinstance(tracker, dict):
        return ["tracker read must be an object"]
    members = _tracker_members(tracker)
    receipts = _tracker_map(tracker, "receipts")
    failures = [] if members else ["tracker batch has no members"]
    failures.extend(_check_evidence_binding(repo, evidence, head, tracker))
    failures.extend(_check_evidence_receipts(repo, members, receipts, head))
    failures.extend(_check_evidence_acceptance(repo, evidence, head, tracker, receipts))
    failures.extend(_check_evidence_changed_files(repo, evidence, head, tracker, receipts))
    failures.extend(_check_evidence_dropped_paths(repo, evidence, head, tracker, receipts))
    failures.extend(_check_evidence_reviews(repo, evidence, members, receipts))
    return failures


def ready_failures(
    identity: GitIdentity,
    remote_head: str,
    evidence: ReadyEvidence,
    repo: Path,
    tracker: Callable[[str], dict] = read_batch_tracker,
    run: Runner | None = None,
    discover: Callable[..., tuple[str | None, str]] | None = None,
) -> list[str]:
    failures: list[str] = []
    active_run = run or live_run
    expected_head = evidence.expected_head if isinstance(evidence.expected_head, str) else ""
    head_valid = bool(FULL_REVISION_RE.fullmatch(expected_head))
    try:
        _require_revision(expected_head, "expected head")
    except LandingError as exc:
        failures.append(str(exc))
    for field, declared, actual in (
        ("repository", evidence.repository, identity.repository),
        ("branch", evidence.branch, identity.branch),
        ("worktree", evidence.worktree, identity.worktree),
    ):
        if declared is not None and (not _same_path(declared, actual) if field == "worktree" else declared != actual):
            failures.append(f"{field} binding does not match the current checkout")
    if evidence.worktree_id is not None and evidence.worktree_id not in {identity.worktree, identity.lifecycle_id}:
        failures.append("worktree lifecycle identity does not match the current checkout")
    if evidence.pr_number is not None and evidence.pr_number <= 0:
        failures.append("PR number binding is invalid")
    if evidence.pr_node_id is not None and not evidence.pr_node_id:
        failures.append("PR GraphQL node id binding is empty")
    if identity.head != expected_head:
        failures.append(f"local head {identity.head[:12]} != expected {expected_head[:12]}")
    if remote_head != expected_head:
        failures.append(f"remote head {remote_head[:12]} != expected {expected_head[:12]}")
    failures.extend(f"unpublished work: {problem}" for problem in unpublished_work(repo))
    soundness_changed = head_valid and soundness_paths_changed(repo, identity.base, expected_head)
    if evidence.review_decision not in {"", "APPROVED"}:
        failures.append(f"review decision is {evidence.review_decision!r}, not APPROVED")
    if not evidence.dispositions_complete:
        failures.append("review dispositions incomplete (every top-level finding needs evidence)")
    failures.extend(checks_green_at_head(evidence.check_runs, evidence.required, expected_head))
    holds = evidence.hold_labels or []
    if HOLD_LABEL in holds:
        failures.append(f"durable hold label {HOLD_LABEL!r} present; a human removes it, never this helper")
    failures.extend(
        batch_mode_failures(
            evidence, repo, identity, expected_head if head_valid else None, tracker, run=active_run, discover=discover
        )
    )
    if soundness_changed and evidence.review_gate_state != "success":
        failures.append(
            f"soundness paths changed and the required {REVIEW_GATE_CONTEXT!r} status at {expected_head[:12]} "
            f"is {evidence.review_gate_state or 'absent'}, not success"
        )
    return failures


def soundness_paths_changed(repo: Path, base: str | None, head: str) -> bool:
    if not base:
        raise LandingError("origin/develop is unavailable; cannot classify soundness paths")
    if base == head:
        return False
    try:
        paths = _git(repo, "diff", "--name-only", "--no-renames", f"{base}...{head}").splitlines()
    except subprocess.CalledProcessError as exc:
        raise LandingError("could not derive soundness paths from the exact base and head") from exc
    return any_soundness_path(paths)


def enqueue_pr(
    run: Runner,
    repo_full: str,
    pr_number: int,
    expected_head: str,
    remote_head: str,
    *,
    expected_branch: str | None = None,
    expected_node_id: str | None = None,
    expected_review_decision: str = "APPROVED",
) -> dict:
    repo_full = normalize_github_repository(repo_full)
    _require_revision(expected_head, "expected head")
    if expected_review_decision not in {"", "APPROVED"}:
        raise LandingError("expected review decision is not ready for enqueue")
    if remote_head != expected_head:
        raise LandingError(
            f"remote head moved to {remote_head[:12]} during enqueue; "
            "readiness is invalid, re-evaluate instead of arming"
        )
    bound = expected_branch is not None or expected_node_id is not None
    if bound and (expected_branch is None or expected_node_id is None):
        raise LandingError("bound enqueue requires both branch and GraphQL node id")
    current = view_pr(
        run,
        repo_full,
        pr_number,
        expected_branch=expected_branch,
        expected_node_id=expected_node_id,
        expected_head=expected_head if bound else None,
    )
    if bound:
        if any(
            str(label.get("name") or "") == HOLD_LABEL
            for label in current.get("labels") or []
            if isinstance(label, dict)
        ):
            return {"pr": pr_number, "withheld": HOLD_LABEL, "verified": True}
        state = str(current.get("state") or "").upper()
        if state in {"MERGED", "CLOSED"}:
            raise MergedRace(
                f"PR #{pr_number} is {state}; merge won the race. "
                "Readiness is invalid and no enqueue will be attempted."
            )
        if state != "OPEN":
            raise LandingError(f"PR #{pr_number} state {state!r} is not OPEN; readiness is invalid")
        if str(current.get("reviewDecision") or "") != expected_review_decision:
            raise LandingError("PR review disposition changed before enqueue; readiness is invalid")
        if unresolved_review_threads(run, repo_full, pr_number):
            raise LandingError(
                "PR review threads changed before enqueue; unresolved threads remain (outdated ones included)"
            )
    attribution = attribution_refusals(current)
    if attribution:
        raise LandingError("; ".join(attribution))
    gate_reasons = theseus_cli.gate_refusals(run, repo_full, pr_number, expected_head, "pr-landing")
    if gate_reasons:
        raise LandingError("; ".join(gate_reasons))
    import pr_combined_tree
    import pr_stale_base

    base = str(current.get("baseRefName") or "develop")
    try:
        refused = pr_stale_base.stale_base_refusals(
            run, repo_full, pr_number, expected_head, base
        ) or pr_combined_tree.combined_tree_refusals(run, repo_full, pr_number, expected_head, base)
    except (pr_combined_tree.CombinedTreeError, pr_stale_base.StaleBaseError) as exc:
        raise LandingError(str(exc)) from exc
    if refused:
        raise LandingError("; ".join(refused))
    if changes_results_policy(run, repo_full, pr_number):
        raise LandingError(
            f"PR #{pr_number} changes the results policy, which auto-merge may not merge; "
            f"make pr-arm PR={pr_number} WAIT=60 merges it once every check has finished"
        )
    rc, out = run(
        [
            "gh",
            "pr",
            "merge",
            "--repo",
            repo_full,
            "--auto",
            "--squash",
            "--match-head-commit",
            expected_head,
            str(pr_number),
        ]
    )
    if rc != 0:
        raise LandingError(f"enqueue refused for PR #{pr_number}: {out.strip()[:300]}")
    return {"pr": pr_number, "enqueued": True, "note": "API success is not proof of merge"}


TERMINAL_OUTCOMES = ("merged", "closed-merged", "abandoned", "superseded")


@dataclass
class FollowupState:
    owner: str
    session: str
    scope: str
    pr: int | None = None
    head: str | None = None
    phase: str = "review"
    processed: list | None = None
    attempts: int = 0
    reentries: int = 0
    due_at: str | None = None
    next_action: str = ""
    terminal: str | None = None
    schema: str = FOLLOWUP_SCHEMA
    batch_id: str | None = None
    owner_generation: str | None = None
    integrator: str | None = None
    integration_head: str | None = None
    members: list[str] | None = None
    pending_worker_heads: dict[str, str] | None = None
    accepted_receipts: dict[str, dict] | None = None
    final_pr: dict | None = None
    claim_expires_at: str | None = None
    blocked_reason: str | None = None


def followup_path(directory: Path, key: str) -> Path:
    if not isinstance(key, str) or not key or len(key) > MAX_FOLLOWUP_KEY_LEN:
        raise LandingError("followup key must be a bounded non-empty string")
    safe = "".join(c if c.isascii() and (c.isalnum() or c in "-_") else "_" for c in key)
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    return directory / f"{safe}-{digest}.json"


def _legacy_followup_path(directory: Path, key: str) -> Path:
    if not isinstance(key, str) or not key or len(key) > MAX_FOLLOWUP_KEY_LEN:
        raise LandingError("followup key must be a bounded non-empty string")
    safe = "".join(c if c.isascii() and (c.isalnum() or c in "-_") else "_" for c in key)
    return directory / f"{safe}.json"


def _followup_locked(directory: Path, key: str) -> BinaryIO:
    import fcntl

    directory.mkdir(parents=True, exist_ok=True)
    handle = open(_legacy_followup_path(directory, key).with_suffix(".lock"), "a+b")
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    return handle


def _reject_followup_conflicts(key: str, existing: FollowupState, state: FollowupState) -> None:
    for field in ("batch_id", "owner_generation", "integrator", "members", "integration_head"):
        old_value = getattr(existing, field)
        new_value = getattr(state, field)
        if old_value is not None and new_value is not None and new_value != old_value:
            raise LandingError(f"followup {key!r} cannot change immutable {field}")
    if existing.accepted_receipts is not None and isinstance(state.accepted_receipts, dict):
        for member, old_receipt in existing.accepted_receipts.items():
            if member in state.accepted_receipts and state.accepted_receipts[member] != old_receipt:
                raise LandingError(f"followup {key!r} cannot replace the accepted receipt for {member!r}")
    if existing.final_pr is not None and state.final_pr is not None and state.final_pr != existing.final_pr:
        raise LandingError(f"followup {key!r} cannot change its final PR binding")
    if existing.terminal is not None and state.terminal not in (None, existing.terminal):
        raise LandingError(f"followup {key!r} cannot regress its terminal outcome")


def _merge_accepted_receipts(existing: dict[str, dict] | None, incoming: object) -> object:
    if existing is None:
        return incoming
    if incoming is None:
        return existing
    if isinstance(incoming, dict):
        return {**existing, **incoming}
    return incoming


def _merge_followup_state(existing: FollowupState, state: FollowupState) -> FollowupState:
    head_changed = existing.head is not None and state.head is not None and existing.head != state.head
    preserved = {
        field: getattr(existing, field)
        for field in ("batch_id", "owner_generation", "integrator", "members", "integration_head", "head")
        if getattr(state, field) is None and getattr(existing, field) is not None
    }
    merged = replace(state, **preserved)
    if existing.pending_worker_heads is not None and merged.pending_worker_heads is None:
        merged = replace(merged, pending_worker_heads=existing.pending_worker_heads)
    if existing.accepted_receipts is not None:
        merged = replace(
            merged, accepted_receipts=_merge_accepted_receipts(existing.accepted_receipts, merged.accepted_receipts)
        )
    if not head_changed and existing.final_pr is not None and merged.final_pr is None:
        merged = replace(merged, final_pr=existing.final_pr)
    if not head_changed and existing.terminal is not None and merged.terminal is None:
        merged = replace(merged, terminal=existing.terminal)
    if head_changed:
        merged = replace(merged, final_pr=None, terminal=None)
    if head_changed:
        attempts = 0
        reentries = 0
    else:
        attempts = merged.attempts
        if isinstance(attempts, int) and not isinstance(attempts, bool):
            attempts = max(attempts, existing.attempts)
        reentries = merged.reentries
        if isinstance(reentries, int) and not isinstance(reentries, bool):
            reentries = max(reentries, existing.reentries)
    return replace(merged, attempts=attempts, reentries=reentries)


def record_followup(directory: Path, key: str, state: FollowupState) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = followup_path(directory, key)
    with _followup_locked(directory, key):
        existing = _load_followup_unlocked(directory, key)
        if existing is not None and existing.owner != state.owner:
            raise LandingError(f"followup {key!r} is owned by {existing.owner!r}; refusing cross-owner overwrite")
        if existing is not None:
            _reject_followup_conflicts(key, existing, state)
            merged = _merge_followup_state(existing, state)
        else:
            merged = state
        validate_followup(merged)
        _write_followup_atomic(path, merged)
    return path


def _write_followup_atomic(path: Path, state: FollowupState) -> None:
    encoded = json.dumps(asdict(state), indent=2) + "\n"
    if len(encoded.encode("utf-8")) > MAX_FOLLOWUP_BYTES:
        raise LandingError("followup state exceeds its size bound")
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        handle.write(encoded)
        handle.flush()
        os.fsync(handle.fileno())
    tmp.replace(path)


def _valid_text(value: object, label: str, *, required: bool = False) -> list[str]:
    if value is None and not required:
        return []
    if not isinstance(value, str) or (required and not value.strip()):
        return [f"followup {label} must be a non-empty string"]
    if len(value) > MAX_FOLLOWUP_TEXT_LEN or any(ord(char) < 32 for char in value):
        return [f"followup {label} is too long or contains control characters"]
    return []


def _parse_followup_time(value: object, label: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, str):
        return [f"followup {label} must be an ISO-8601 timestamp"]
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return [f"followup {label} must be an ISO-8601 timestamp"]
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return [f"followup {label} must include an explicit timezone"]
    return []


def _valid_revision_map(value: object, label: str, members: set[str]) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, dict):
        return [f"followup {label} must be an object"]
    if len(value) > MAX_FOLLOWUP_MEMBERS:
        return [f"followup {label} exceeds the member bound"]
    failures: list[str] = []
    for member, head in value.items():
        if not isinstance(member, str) or member not in members:
            failures.append(f"followup {label} names an undeclared member")
        if not isinstance(head, str) or not FULL_REVISION_RE.fullmatch(head):
            failures.append(f"followup {label} contains an invalid worker head")
    return failures


def _validate_followup_receipts(state: FollowupState, members: set[str]) -> list[str]:
    receipts = state.accepted_receipts
    if receipts is None:
        return []
    if not isinstance(receipts, dict) or len(receipts) > MAX_FOLLOWUP_RECEIPTS:
        return ["followup accepted_receipts exceeds its bound"]
    failures: list[str] = []
    if receipts and state.integration_head is None:
        failures.append("followup accepted_receipts require an integration_head")
    for member, receipt in receipts.items():
        if member not in members:
            failures.append("followup accepted_receipts names an undeclared member")
        try:
            receipt_size = len(json.dumps(receipt, separators=(",", ":")))
        except (TypeError, ValueError):
            receipt_size = MAX_FOLLOWUP_BYTES
        if not isinstance(receipt, dict) or receipt_size > 8192:
            failures.append("followup accepted_receipts contains an invalid or oversized receipt")
            continue
        if receipt.get("batch_id") != state.batch_id:
            failures.append(f"followup receipt for {member} has a foreign batch_id")
        if receipt.get("owner_generation") != state.owner_generation:
            failures.append(f"followup receipt for {member} has a stale owner generation")
        if receipt.get("member_id") != member:
            failures.append(f"followup receipt for {member} identifies a different member")
        if receipt.get("integration_head") != state.integration_head:
            failures.append(f"followup receipt for {member} has a stale integration head")
        accepted_head = receipt.get("accepted_head")
        if not isinstance(accepted_head, str) or not FULL_REVISION_RE.fullmatch(accepted_head):
            failures.append(f"followup receipt for {member} has an invalid accepted head")
    return failures


def _validate_followup_final_pr(state: FollowupState) -> list[str]:
    final_pr = state.final_pr
    if final_pr is None:
        return []
    if (
        not isinstance(final_pr, dict)
        or not isinstance(final_pr.get("number"), int)
        or isinstance(final_pr.get("number"), bool)
        or final_pr.get("number", 0) <= 0
        or not isinstance(final_pr.get("node_id"), str)
        or not final_pr.get("node_id")
        or not isinstance(final_pr.get("head"), str)
        or not FULL_REVISION_RE.fullmatch(final_pr["head"])
        or (state.integration_head is not None and final_pr["head"] != state.integration_head)
    ):
        return ["followup final_pr binding is invalid"]
    return []


def _validate_followup_batch(state: FollowupState) -> list[str]:
    failures: list[str] = []
    if (
        not isinstance(state.batch_id, str)
        or len(state.batch_id) > MAX_TODO_ID_LEN
        or not TODO_ID_RE.fullmatch(state.batch_id or "")
    ):
        failures.append("followup batch_id must be a canonical tracker ID")
    if not isinstance(state.owner_generation, str) or not re.fullmatch(r"[0-9a-f]{32}", state.owner_generation):
        failures.append("followup owner_generation must be a 32-hex value")
    failures.extend(_valid_text(state.integrator, "integrator", required=True))
    if state.integration_head is not None and (
        not isinstance(state.integration_head, str) or not FULL_REVISION_RE.fullmatch(state.integration_head)
    ):
        failures.append("followup integration_head must be a full lowercase commit SHA")
    members = state.members
    if (
        not isinstance(members, list)
        or not members
        or len(members) > MAX_FOLLOWUP_MEMBERS
        or any(not isinstance(member, str) or not TODO_ID_RE.fullmatch(member) for member in members)
        or len(set(members)) != len(members)
    ):
        failures.append("followup members must be a unique non-empty ordered list")
        member_set: set[str] = set()
    else:
        member_set = set(members)
    failures.extend(_valid_revision_map(state.pending_worker_heads, "pending_worker_heads", member_set))
    failures.extend(_validate_followup_receipts(state, member_set))
    failures.extend(_validate_followup_final_pr(state))
    return failures


def validate_followup(state: FollowupState) -> None:
    failures: list[str] = []
    for field in ("owner", "session", "scope"):
        failures.extend(_valid_text(getattr(state, field, None), field, required=True))
    if state.schema not in {"", FOLLOWUP_SCHEMA}:
        failures.append(f"followup schema {state.schema!r} is unsupported")
    if state.pr is not None and (not isinstance(state.pr, int) or isinstance(state.pr, bool) or state.pr <= 0):
        failures.append("followup pr must be a positive integer")
    value = state.head
    if value is not None and (not isinstance(value, str) or not FULL_REVISION_RE.fullmatch(value)):
        failures.append("followup head must be a full lowercase commit SHA")
    if state.phase not in FOLLOWUP_PHASES:
        failures.append(f"followup phase {state.phase!r} is unsupported")
    failures.extend(_valid_text(state.next_action, "next_action"))
    failures.extend(_valid_text(state.blocked_reason, "blocked_reason"))
    if state.terminal is not None and state.terminal not in TERMINAL_OUTCOMES:
        failures.append(f"followup terminal outcome {state.terminal!r} is unsupported")
    for field in ("attempts", "reentries"):
        count = getattr(state, field)
        if not isinstance(count, int) or isinstance(count, bool) or not 0 <= count <= MAX_FOLLOWUP_RETRY_COUNT:
            failures.append(f"followup {field} is outside its bound")
    if state.processed is not None and (
        not isinstance(state.processed, list) or len(state.processed) > MAX_FOLLOWUP_PROCESSED
    ):
        failures.append("followup processed exceeds its bound")
    failures.extend(_parse_followup_time(state.due_at, "due_at"))
    failures.extend(_parse_followup_time(state.claim_expires_at, "claim_expires_at"))
    batch_fields = (state.batch_id, state.owner_generation, state.integrator, state.integration_head, state.members)
    has_batch = any(value is not None for value in batch_fields) or any(
        value is not None for value in (state.pending_worker_heads, state.accepted_receipts, state.final_pr)
    )
    if has_batch:
        failures.extend(_validate_followup_batch(state))
    if failures:
        raise LandingError("; ".join(failures))


def coerce_followup(data: object) -> FollowupState:
    if not isinstance(data, dict):
        raise LandingError("followup state must be an object")
    aliases = {
        "batch_identity": "batch_id",
        "generation": "owner_generation",
        "declared_members": "members",
        "accepted_integration_receipts": "accepted_receipts",
        "final_pr_binding": "final_pr",
    }
    normalized: dict[str, object] = {}
    for key, value in data.items():
        if not isinstance(key, str):
            raise LandingError("followup state field names must be strings")
        normalized_key = aliases.get(key, key)
        if normalized_key in normalized:
            raise LandingError(f"followup state duplicates field {normalized_key!r}")
        normalized[normalized_key] = value
    fields = set(FollowupState.__dataclass_fields__)
    unknown = sorted(set(normalized) - fields)
    if unknown:
        raise LandingError(f"followup state has unknown fields: {', '.join(unknown[:4])}")
    try:
        state = FollowupState(**{k: value for k, value in normalized.items() if k in fields})
    except TypeError as exc:
        raise LandingError(f"followup state has an unexpected shape: {exc}") from exc
    validate_followup(state)
    return state


def load_followup(directory: Path, key: str) -> FollowupState | None:
    with _followup_locked(directory, key):
        return _load_followup_unlocked(directory, key)


def _read_followup(path: Path) -> tuple[bool, FollowupState | None]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False, None
    except (OSError, ValueError):
        return True, None
    try:
        return True, coerce_followup(data)
    except LandingError:
        return True, None


def _load_followup_unlocked(directory: Path, key: str) -> FollowupState | None:
    path = followup_path(directory, key)
    present, state = _read_followup(path)
    if present:
        return state

    legacy_path = _legacy_followup_path(directory, key)
    legacy_present, legacy_state = _read_followup(legacy_path)
    if not legacy_present or legacy_state is None:
        return None

    if path.exists():
        return _read_followup(path)[1]
    try:
        legacy_path.replace(path)
    except FileNotFoundError:
        return _read_followup(path)[1]
    except OSError as exc:
        raise LandingError(f"could not migrate legacy followup {key!r}: {exc}") from exc
    return legacy_state


def resume_followup(state: FollowupState) -> dict:
    validate_followup(state)
    if state.claim_expires_at:
        expires = dt.datetime.fromisoformat(state.claim_expires_at.replace("Z", "+00:00"))
        if expires <= dt.datetime.now(dt.timezone.utc):
            return {
                "status": "claim-expired",
                "next_action": "renew or explicitly transfer the expired claim before continuing",
            }
    if state.blocked_reason:
        return {
            "status": "blocked",
            "reason": state.blocked_reason,
            "next_action": state.next_action or "resolve the recorded blocker with the owner",
        }
    if state.members:
        accepted = set((state.accepted_receipts or {}).keys())
        missing = [member for member in state.members if member not in accepted]
        if state.terminal in {"merged", "closed-merged"} and missing:
            return {
                "status": "incomplete",
                "next_action": f"record accepted integration receipts for {', '.join(missing[:4])}",
                "missing_members": missing,
            }
        if state.terminal in {"merged", "closed-merged"} and state.final_pr is None:
            return {
                "status": "incomplete",
                "next_action": "bind the eventual final PR before declaring the batch merged",
            }
    if state.terminal is not None:
        return {"status": state.terminal, "next_action": ""}
    if not state.next_action:
        return {"status": "unknown", "next_action": "re-verify PR/head state; an empty queue is not completion"}
    return {"status": state.phase, "next_action": state.next_action}


def allow_retry(state: FollowupState, kind: str, head: str) -> dict:
    if state.head != head:
        return {"allowed": False, "reason": "head changed; re-evaluate instead of retrying"}
    if kind == "rerun":
        if state.attempts >= MAX_RERUNS_PER_JOB:
            return {"allowed": False, "reason": "rerun budget exhausted; escalate with owner"}
        return {"allowed": True, "reason": "one rerun of the failed job on the unchanged head"}
    if kind == "requeue":
        if state.reentries >= MAX_REENTRIES_PER_HEAD:
            return {"allowed": False, "reason": "re-entry budget exhausted; escalate with owner"}
        return {"allowed": True, "reason": "one queue re-entry on the unchanged head"}
    return {"allowed": False, "reason": f"unknown retry kind {kind!r}"}


def consume_retry(directory: Path, key: str, kind: str, head: str) -> dict:
    with _followup_locked(directory, key):
        state = _load_followup_unlocked(directory, key)
        if state is None:
            raise LandingError(f"no followup {key!r} recorded; record state before retrying")
        decision = allow_retry(state, kind, head)
        if not decision["allowed"]:
            return decision
        if kind == "rerun":
            state.attempts += 1
        else:
            state.reentries += 1
        _write_followup_atomic(followup_path(directory, key), state)
    return {**decision, "remaining": True}


def bound_withdraw(
    run: Runner,
    repo_full: str,
    branch: str,
    pr_number: int,
    *,
    expected_branch: str | None = None,
    expected_node_id: str | None = None,
    expected_head: str | None = None,
) -> dict:
    owned = resolve_pr(
        run,
        repo_full,
        branch,
        expected_number=pr_number if expected_node_id or expected_head else None,
        expected_node_id=expected_node_id,
        expected_head=expected_head,
    )
    if owned is not None and owned.get("number") != pr_number:
        raise WrongPR(f"branch {branch} owns PR #{owned.get('number')}, not PR #{pr_number}")
    bound_node_id = expected_node_id or (_pr_node_id(owned) if owned else None)
    return withdraw_readiness(
        run,
        repo_full,
        pr_number,
        expected_branch=expected_branch,
        expected_node_id=bound_node_id,
        expected_head=expected_head,
    )


def _run_start(args: argparse.Namespace, identity: GitIdentity, branch: str) -> int:
    pr = resolve_pr(
        live_run,
        args.repo,
        branch,
        expected_node_id=args.pr_node_id,
        expected_head=getattr(args, "expected_head", None),
    )
    path = record_start_identity(Path(identity.repo), branch, identity, pr)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["start_record"] = str(path)
    print(json.dumps(record, indent=2))
    return 0


def _run_withdraw(args: argparse.Namespace, identity: GitIdentity, branch: str) -> int:
    expected_head = args.expected_head or identity.head
    _require_revision(expected_head, "expected head")
    require_start_identity(
        Path(identity.repo),
        identity,
        branch,
        pr_number=args.pr,
        pr_node_id=args.pr_node_id,
        require_unchanged_head=True,
    )
    if expected_head != identity.head:
        raise LandingError("withdraw expected head does not match the current checkout")
    result = bound_withdraw(
        live_run,
        args.repo,
        branch,
        args.pr,
        expected_branch=branch,
        expected_node_id=args.pr_node_id,
        expected_head=expected_head,
    )
    print(json.dumps(result, indent=2))
    return 0


def _run_arm(args: argparse.Namespace, identity: GitIdentity, repo: Path) -> int:
    raise LandingError("direct arm is disabled; use the evidence-backed ready transition")


def _validate_evidence_identity(data: dict, identity: GitIdentity, branch: str, expected_head: str) -> None:
    declared = data.get("identity")
    if declared is None:
        return
    if not isinstance(declared, dict):
        raise LandingError("readiness identity must be a JSON object")
    for key, actual in (
        ("repository", identity.repository),
        ("branch", branch),
        ("worktree", identity.worktree),
        ("head", expected_head),
    ):
        if key not in declared:
            continue
        matches = _same_path(str(declared[key]), actual) if key == "worktree" else declared[key] == actual
        if not matches:
            raise LandingError(f"readiness identity field {key!r} does not match current binding")


def _run_ready(args: argparse.Namespace, identity: GitIdentity, branch: str, repo: Path) -> int:
    _require_revision(args.expected_head, "expected head")
    start_record = require_start_identity(repo, identity, branch, pr_number=args.pr, pr_node_id=args.pr_node_id)
    pr = resolve_pr(
        live_run,
        args.repo,
        branch,
        expected_number=args.pr,
        expected_node_id=args.pr_node_id,
        expected_head=args.expected_head,
    )
    if pr is None:
        raise WrongPR(f"branch {branch} does not own PR #{args.pr}")
    node_id = args.pr_node_id or _pr_node_id(pr)
    if not node_id:
        raise WrongPR(f"PR #{args.pr} has no GraphQL node id; refusing unbound readiness")
    recorded_node_id = start_record.get("pr_node_id")
    if recorded_node_id is not None and recorded_node_id != node_id:
        raise WrongPR("persisted start identity PR node id does not match the live PR")
    pr = view_pr(
        live_run,
        args.repo,
        args.pr,
        expected_branch=branch,
        expected_node_id=node_id,
        expected_head=args.expected_head,
    )
    try:
        evidence_data = json.loads(args.evidence_json.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LandingError(f"unreadable evidence file: {exc}") from exc
    if not isinstance(evidence_data, dict):
        raise LandingError("readiness evidence must be a JSON object")
    delivery_mode = evidence_data.get("delivery_mode")
    if not isinstance(delivery_mode, str) or delivery_mode not in {"serial", "batch"}:
        raise LandingError("readiness evidence must declare delivery_mode as 'serial' or 'batch'")
    _validate_evidence_identity(evidence_data, identity, branch, args.expected_head)
    evidence = ReadyEvidence(
        expected_head=args.expected_head,
        review_decision=evidence_data.get("review_decision", "REVIEW_REQUIRED"),
        dispositions_complete=bool(evidence_data.get("dispositions_complete")),
        check_runs=evidence_data.get("check_runs", []),
        hold_labels=evidence_data.get("hold_labels", []),
        soundness_paths_changed=bool(evidence_data.get("soundness_paths_changed")),
        maintainer_approved=bool(evidence_data.get("maintainer_approved")),
        review_gate_state=live_commit_statuses(live_run, args.repo, args.expected_head).get(REVIEW_GATE_CONTEXT),
        batch_evidence=_load_batch_evidence(repo, evidence_data.get("batch_evidence_path"))
        if delivery_mode == "batch" or args.require_batch
        else None,
        require_batch=args.require_batch or delivery_mode == "batch",
        declared_delivery_mode=delivery_mode,
        repository=identity.repository,
        branch=branch,
        worktree=identity.worktree,
        worktree_id=args.worktree_id or identity.lifecycle_id or identity.worktree,
        pr_number=args.pr,
        pr_node_id=node_id,
    )
    verify_evidence_live(live_run, args.repo, pr, evidence)
    failures = ready_failures(identity, str(pr.get("headRefOid") or ""), evidence, repo, run=live_run)
    if failures:
        print("NOT READY:")
        for failure in failures:
            print(f"  - {failure}")
        return 1
    if args.arm:
        result = enqueue_pr(
            live_run,
            args.repo,
            args.pr,
            args.expected_head,
            str(pr.get("headRefOid") or ""),
            expected_branch=branch,
            expected_node_id=node_id,
            expected_review_decision=evidence.review_decision,
        )
        print(json.dumps(result, indent=2))
    else:
        print(f"READY at {args.expected_head[:12]} (enqueue withheld without --arm)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=CLI_DESCRIPTION, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", default=None)
    parser.add_argument("--worktree", type=Path, default=Path.cwd())
    parser.add_argument("--branch", default=None)
    parser.add_argument("--worktree-id", default=None, help="worktree path or lifecycle id")
    parser.add_argument("--pr-node-id", default=None, help="PR GraphQL node id")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("start", help="record the start-revision identity")

    withdraw = sub.add_parser("withdraw", help="withdraw readiness before a revision")
    withdraw.add_argument("--pr", type=int, required=True)
    withdraw.add_argument("--expected-head", default=None)

    ready = sub.add_parser("ready", help="verify readiness and enqueue on success")
    ready.add_argument("--pr", type=int, required=True)
    ready.add_argument("--expected-head", required=True)
    ready.add_argument("--evidence-json", type=Path, required=True)
    ready.add_argument("--arm", action="store_true", help="enqueue when all checks pass")
    ready.add_argument("--require-batch", action="store_true", help="require a complete prepared-batch binding")

    arm = sub.add_parser("arm", help="arm the exact current checkout PR")
    arm.add_argument("--pr", type=int, default=None)

    rec = sub.add_parser("followup-record", help="persist continuation state")
    rec.add_argument("--key", required=True)
    rec.add_argument("--state-json", type=Path, required=True)

    res = sub.add_parser("followup-resume", help="print the owned next action")
    res.add_argument("--key", required=True)

    retry = sub.add_parser("followup-allow-retry", help="bounded retry decision")
    retry.add_argument("--key", required=True)
    retry.add_argument("--kind", required=True, choices=["rerun", "requeue"])
    retry.add_argument("--head", required=True)
    args = parser.parse_args(argv)

    repo = args.worktree.resolve()
    try:
        identity = None
        branch = None
        if args.command in {"start", "withdraw", "ready", "arm"}:
            identity = git_identity(repo)
            args.repo = args.repo or identity.repository
            check_worktree_binding(
                identity,
                repository=args.repo,
                branch=args.branch,
                worktree=str(repo),
                worktree_id=args.worktree_id,
            )
            branch = args.branch or identity.branch
        if args.command == "start":
            assert identity is not None and branch is not None
            return _run_start(args, identity, branch)
        if args.command == "withdraw":
            assert identity is not None and branch is not None
            return _run_withdraw(args, identity, branch)
        if args.command == "ready":
            assert identity is not None and branch is not None
            return _run_ready(args, identity, branch, repo)
        if args.command == "arm":
            assert identity is not None
            return _run_arm(args, identity, repo)
        directory = state_dir(repo)
        if args.command == "followup-record":
            try:
                data = json.loads(args.state_json.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise LandingError(f"unreadable state file: {exc}") from exc
            path = record_followup(directory, args.key, coerce_followup(data))
            print(f"recorded {path}")
            return 0
        state = load_followup(directory, args.key)
        if state is None:
            print("unknown: no continuation state; re-verify, never assume done")
            return 2
        if args.command == "followup-resume":
            print(json.dumps(resume_followup(state), indent=2))
            return 0
        print(json.dumps(consume_retry(directory, args.key, args.kind, args.head), indent=2))
        return 0
    except (LandingError, MergedRace, WrongPR) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
