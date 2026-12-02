from __future__ import annotations

import argparse
import ast
import ctypes
import hashlib
import importlib.util
import json
import os
import posixpath
import queue
import re
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import zipfile
from collections.abc import Callable, Collection
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

REPOSITORY = "BenchBox-dev/BenchBox"
WORKFLOW = ".github/workflows/trunk.yml"
PRODUCER_BRANCH = "develop"
MAINTENANCE_BRANCH = re.compile(r"release/[0-9]+\.[0-9]+\.x")
PRODUCER_EVENT = "push"
JOB_NAME = "dist-artifact"
PRODUCER_RECEIPT = "producer-receipt.json"
MAX_PAYLOAD_BYTES = 256 * 1024 * 1024
DOWNLOAD_TIMEOUT_SECONDS = 60.0
PRODUCER_WAIT_SECONDS = 60.0
NEAREST_CANDIDATE_LIMIT = 40
PRODUCER_POLL_SECONDS = 3.0
Api = Callable[[str], dict[str, Any]]
ListApi = Callable[[str], list[dict[str, Any]]]

_CHILD_ENVIRONMENT_KEYS = frozenset({"PATH", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT"})
_GIT_ENVIRONMENT = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0"}
TAG_PATTERN = r"v[0-9][A-Za-z0-9.+-]*"
_DENIED_TRANSPORTS = ("ext", "file", "git", "http", "ssh")
_GH_ENVIRONMENT_KEYS = frozenset(
    {
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "HOME",
        "XDG_CONFIG_HOME",
        "GH_CONFIG_DIR",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "NO_PROXY",
        "ALL_PROXY",
        "https_proxy",
        "http_proxy",
        "no_proxy",
        "all_proxy",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "CURL_CA_BUNDLE",
        "REQUESTS_CA_BUNDLE",
    }
)


def _child_environment(**extra: str) -> dict[str, str]:
    environment = {key: value for key, value in os.environ.items() if key in _CHILD_ENVIRONMENT_KEYS}
    environment.update(extra)
    return environment


def _gh_environment() -> dict[str, str]:
    environment = _child_environment(GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1")
    environment.update({key: value for key, value in os.environ.items() if key in _GH_ENVIRONMENT_KEYS})
    return environment


def _run_git(root: Path, *args: str, **options: Any) -> subprocess.CompletedProcess[Any]:
    command = [
        "git",
        "--no-replace-objects",
        "-c",
        "core.fsmonitor=false",
        "-c",
        f"core.hooksPath={os.devnull}",
        "-c",
        "protocol.allow=never",
        *[item for name in _DENIED_TRANSPORTS for item in ("-c", f"protocol.{name}.allow=never")],
        "-c",
        "protocol.https.allow=always",
        "-c",
        "credential.helper=",
        "-c",
        "core.askPass=",
        "-C",
        str(root),
        *args,
    ]
    return subprocess.run(command, env=_child_environment(**_GIT_ENVIRONMENT), **options)


def _require_private_parent(parent: Path) -> None:
    if not hasattr(os, "getuid"):
        return
    info = parent.stat()
    writable_by_others = bool(info.st_mode & (stat.S_IWGRP | stat.S_IWOTH))
    _require(
        info.st_uid in {os.getuid(), 0} and (not writable_by_others or bool(info.st_mode & stat.S_ISVTX)),
        "output parent directory is writable by other users",
    )


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _is_repository(name: Any) -> bool:
    return isinstance(name, str) and name.casefold() == REPOSITORY.casefold()


def _positive(value: Any) -> bool:
    return type(value) is int and value > 0


def _timestamp(value: Any) -> datetime:
    _require(isinstance(value, str), "missing API timestamp")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    _require(parsed.tzinfo is not None, "API timestamp lacks timezone")
    return parsed.astimezone(timezone.utc)


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        _require(key not in result, f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _gh_api(path: str) -> Any:
    endpoint = f"repos/{REPOSITORY}" + (f"/{path}" if path else "")
    result = subprocess.run(
        ["gh", "api", "--hostname", "github.com", endpoint],
        capture_output=True,
        check=True,
        timeout=60,
        env=_gh_environment(),
    )
    return json.loads(result.stdout, object_pairs_hook=_object)


def github_json(path: str) -> dict[str, Any]:
    value = _gh_api(path)
    _require(isinstance(value, dict), "API response is not an object")
    return value


def github_json_list(path: str) -> list[dict[str, Any]]:
    value = _gh_api(path)
    _require(isinstance(value, list) and all(isinstance(row, dict) for row in value), "API response is not a list")
    return value


def _pages(api: Api, path: str, key: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    total: int | None = None
    for page in range(1, 101):
        payload = api(f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}")
        count = payload.get("total_count")
        part = payload.get(key)
        _require(type(count) is int and count >= 0, "missing API pagination count")
        if not isinstance(part, list) or len(part) > 100:
            raise ValueError("malformed API page")
        _require(all(isinstance(row, dict) and _positive(row.get("id")) for row in part), "malformed API row")
        if total is None:
            total = count
        _require(total == count, "API population changed during pagination")
        rows.extend(part)
        if len(part) < 100:
            _require(len(rows) == total, "incomplete API pagination")
            _require(len({row["id"] for row in rows}) == len(rows), "duplicate API rows")
            return rows
    raise ValueError("API pagination limit exceeded")


def _is_producer_branch(branch: Any) -> bool:
    return branch == PRODUCER_BRANCH or (isinstance(branch, str) and MAINTENANCE_BRANCH.fullmatch(branch) is not None)


def _run_identity(run: dict[str, Any], sha: str, repository_id: int, branch: Any) -> None:
    _require(bool(re.fullmatch(r"[0-9a-f]{40}", sha)), "invalid candidate SHA")
    _require(_positive(repository_id), "invalid repository ID")
    _require(run.get("head_sha") == sha and run.get("event") == PRODUCER_EVENT, "wrong producer SHA or event")
    _require(_is_producer_branch(branch) and run.get("head_branch") == branch, "wrong producer branch")
    _require(run.get("path") == WORKFLOW, "wrong producer workflow")
    for field in ("repository", "head_repository"):
        repository = run.get(field)
        _require(isinstance(repository, dict), "missing producer repository")
        _require(
            repository.get("id") == repository_id and _is_repository(repository.get("full_name")),
            "wrong producer repository",
        )
    _require(_positive(run.get("id")) and _positive(run.get("run_attempt")), "invalid producer run identity")


class NoProducerRun(ValueError):
    pass


def select_producer(
    sha: str, api: Api = github_json, *, branch: str = PRODUCER_BRANCH
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    repository = api("")
    _require(_is_repository(repository.get("full_name")), "wrong repository")
    _require(_is_producer_branch(branch), "invalid producer branch")
    runs = _pages(
        api,
        f"actions/workflows/trunk.yml/runs?head_sha={sha}&event={PRODUCER_EVENT}&branch={quote(branch, safe='')}",
        "workflow_runs",
    )
    if not runs:
        raise NoProducerRun(f"no trunk producer on {branch}")
    for run in runs:
        _run_identity(run, sha, repository.get("id"), branch)
        _timestamp(run.get("created_at"))
        _timestamp(run.get("run_started_at") or run["created_at"])
    latest = max(runs, key=lambda run: (_timestamp(run["created_at"]), run["id"]))
    for other in runs:
        if other["id"] == latest["id"]:
            continue
        _require(other.get("status") == "completed", "another producer run for this SHA is still pending")
        _require(
            _timestamp(other.get("run_started_at") or other["created_at"])
            <= _timestamp(latest.get("run_started_at") or latest["created_at"]),
            "an older producer run has a newer attempt",
        )
    run = api(f"actions/runs/{latest['id']}")
    _run_identity(run, sha, repository["id"], branch)
    _require(run["id"] == latest["id"] and run["run_attempt"] == latest["run_attempt"], "producer attempt changed")
    _require(
        run.get("status") == "completed" and run.get("conclusion") == "success", "latest producer is not successful"
    )
    attempt = run["run_attempt"]
    jobs = _pages(api, f"actions/runs/{run['id']}/attempts/{attempt}/jobs", "jobs")
    producers = [job for job in jobs if job.get("name") == JOB_NAME]
    _require(len(producers) == 1, "missing or ambiguous distribution producer job")
    job = producers[0]
    _require(
        job.get("run_id") == run["id"] and job.get("run_attempt") == attempt and job.get("head_sha") == sha,
        "wrong producer job identity",
    )
    _require(job.get("status") == "completed" and job.get("conclusion") == "success", "producer job is not successful")
    name = f"dist-{sha}-attempt-{attempt}"
    artifacts = _pages(api, f"actions/runs/{run['id']}/artifacts", "artifacts")
    matches = [artifact for artifact in artifacts if artifact.get("name") == name]
    _require(len(matches) == 1, "missing or ambiguous attempt-bound artifact")
    artifact = api(f"actions/artifacts/{matches[0]['id']}")
    _require(artifact == matches[0], "artifact metadata changed")
    _require(
        _positive(artifact.get("size_in_bytes")) and artifact["size_in_bytes"] <= MAX_PAYLOAD_BYTES,
        "invalid artifact size",
    )
    origin = artifact.get("workflow_run", {})
    _require(
        origin.get("id") == run["id"]
        and origin.get("head_sha") == sha
        and origin.get("repository_id") == repository["id"]
        and origin.get("head_repository_id") == repository["id"],
        "wrong artifact producer",
    )
    _require(artifact.get("expired") is False, "expired artifact")
    expiry = _timestamp(artifact.get("expires_at"))
    _require(expiry > datetime.now(timezone.utc), "artifact expiration is not in the future")
    _require(bool(re.fullmatch(r"sha256:[0-9a-f]{64}", str(artifact.get("digest", "")))), "missing artifact digest")
    return run, job, artifact


def _files(directory: Path) -> dict[str, dict[str, Any]]:
    distributions = [path for path in directory.iterdir() if path.name.endswith((".whl", ".tar.gz"))]
    _require(
        sum(path.name.endswith(".whl") for path in distributions) == 1
        and sum(path.name.endswith(".tar.gz") for path in distributions) == 1,
        "expected one wheel and one sdist",
    )
    result = {}
    for path in distributions:
        _require(path.is_file() and not path.is_symlink(), "distribution is not regular")
        _require(path.stat().st_size <= MAX_PAYLOAD_BYTES, "distribution exceeds size limit")
        result[path.name] = {"size": path.stat().st_size, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    return result


def _describe_jobs(jobs: list[dict[str, Any]]) -> str:
    return (
        ", ".join(f"id={job.get('id')} run_attempt={job.get('run_attempt')} status={job.get('status')}" for job in jobs)
        or "none"
    )


def running_producer_job(
    run_id: int,
    attempt: int,
    api: Api = github_json,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    wait_seconds: float = PRODUCER_WAIT_SECONDS,
    poll_seconds: float = PRODUCER_POLL_SECONDS,
) -> dict[str, Any]:
    started = clock()
    deadline = started + wait_seconds
    first_lagging: str | None = None
    while True:
        jobs = _pages(api, f"actions/runs/{run_id}/attempts/{attempt}/jobs", "jobs")
        matches = [job for job in jobs if job.get("name") == JOB_NAME]
        detail = f"{len(matches)} job(s) named {JOB_NAME}: {_describe_jobs(matches)}"
        _require(len(matches) <= 1, f"producer job is not unique: {detail}")
        if matches and matches[0].get("status") == "in_progress":
            if first_lagging is not None:
                print(
                    f"::notice::Producer job was not listed as running at first; waited {clock() - started:.1f}s "
                    f"for run {run_id} attempt {attempt}. First non-running listing: {first_lagging}"
                )
            return matches[0]
        if first_lagging is None:
            first_lagging = f"{detail} (run_attempt={attempt})"
        _require(
            not matches or matches[0].get("status") in {"queued", "waiting", "pending", "requested"},
            f"producer job is not running: {detail}",
        )
        _require(clock() < deadline, f"producer job did not become running within {wait_seconds:g}s: {detail}")
        sleep(poll_seconds)


def producer_receipt(directory: Path, run: dict[str, Any], job: dict[str, Any]) -> dict[str, Any]:
    _run_identity(run, run["head_sha"], run["repository"]["id"], run.get("head_branch"))
    _require(job.get("name") == JOB_NAME and _positive(job.get("id")), "invalid producer job")
    _require(
        job.get("run_id") == run["id"]
        and job.get("run_attempt") == run["run_attempt"]
        and job.get("head_sha") == run["head_sha"],
        "wrong producer job identity",
    )
    return {
        "schema": 1,
        "repository": REPOSITORY,
        "repository_id": run["repository"]["id"],
        "head_repository_id": run["head_repository"]["id"],
        "workflow_path": WORKFLOW,
        "head_sha": run["head_sha"],
        "run_id": run["id"],
        "run_attempt": run["run_attempt"],
        "job_id": job["id"],
        "job_name": JOB_NAME,
        "artifact_name": f"dist-{run['head_sha']}-attempt-{run['run_attempt']}",
        "sha256sums_sha256": hashlib.sha256((directory / "SHA256SUMS").read_bytes()).hexdigest(),
        "files": _files(directory),
    }


def verify_archive(archive: Path, artifact: dict[str, Any]) -> dict[str, bytes]:
    _require(archive.stat().st_size <= MAX_PAYLOAD_BYTES, "archive exceeds size limit")
    with archive.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    _require(artifact.get("digest") == f"sha256:{digest}", "artifact ZIP digest mismatch")
    with zipfile.ZipFile(archive) as bundle:
        members = bundle.infolist()
        _require(len(members) == 4, "expected four artifact members; legacy producers are unsupported")
        _require(sum(member.file_size for member in members) <= MAX_PAYLOAD_BYTES, "payload exceeds size limit")
        names: set[str] = set()
        payloads = {}
        for member in members:
            name = member.filename
            _require(
                member.orig_filename == name
                and PurePosixPath(name).name == name
                and name not in {"", ".", ".."}
                and not any(char in name for char in "\\:\0")
                and name.rstrip(" .") == name,
                "unsafe artifact member",
            )
            _require(name.casefold() not in names, "duplicate artifact member")
            names.add(name.casefold())
            _require(
                not member.is_dir()
                and not member.external_attr & 0x10
                and not member.flag_bits & 1
                and stat.S_IFMT(member.external_attr >> 16) in {0, stat.S_IFREG},
                "nonregular artifact member",
            )
            payloads[name] = bundle.read(member)
    distributions = {name for name in payloads if name.endswith((".whl", ".tar.gz"))}
    _require(
        len(distributions) == 2
        and sum(name.endswith(".whl") for name in distributions) == 1
        and set(payloads) == distributions | {"SHA256SUMS", PRODUCER_RECEIPT},
        "unexpected artifact membership",
    )
    sums: dict[str, str] = {}
    for line in payloads["SHA256SUMS"].decode("ascii").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  ([^/\\]+)", line)
        _require(match is not None, "malformed SHA256SUMS record")
        assert match is not None
        digest, name = match.groups()
        _require(name not in sums, "duplicate SHA256SUMS record")
        sums[name] = digest
    _require(set(sums) == distributions, "SHA256SUMS membership differs")
    _require(
        all(hashlib.sha256(payloads[name]).hexdigest() == sums[name] for name in sums), "distribution hash mismatch"
    )
    return payloads


def verify_producer_receipt(directory: Path, run: dict[str, Any], job: dict[str, Any]) -> dict[str, Any]:
    receipt = json.loads((directory / PRODUCER_RECEIPT).read_bytes(), object_pairs_hook=_object)
    expected = producer_receipt(directory, run, job)
    _require(
        json.dumps(receipt, sort_keys=True) == json.dumps(expected, sort_keys=True),
        "producer receipt does not bind this attempt and payload",
    )
    return expected


def remote_branch_tip(root: Path, branch: str) -> str | None:
    result = _run_git(
        root,
        "rev-parse",
        "--verify",
        "--quiet",
        f"refs/remotes/origin/{branch}^{{commit}}",
        stdout=subprocess.PIPE,
        text=True,
        timeout=60,
    )
    return result.stdout.strip() if result.returncode == 0 else None


def _contains_commit(root: Path, commit: str, branch: str) -> bool:
    if remote_branch_tip(root, branch) is None:
        return False
    result = _run_git(
        root,
        "merge-base",
        "--is-ancestor",
        commit,
        f"refs/remotes/origin/{branch}",
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=60,
    )
    _require(result.returncode in (0, 1), f"cannot compare the tagged commit with {branch}")
    return result.returncode == 0


def maintenance_branch(version: str) -> str:
    from packaging.version import Version

    major, minor = (*Version(version).release, 0)[:2]
    return f"release/{major}.{minor}.x"


def protected_line(root: Path, tag: str, commit: str) -> str:
    _require(bool(re.fullmatch(TAG_PATTERN, tag)), "invalid version tag")
    maintenance = maintenance_branch(tag[1:])
    on_develop = _contains_commit(root, commit, PRODUCER_BRANCH)
    on_maintenance = _contains_commit(root, commit, maintenance)
    _require(
        on_develop or on_maintenance,
        f"tagged commit is on neither {PRODUCER_BRANCH} nor {maintenance}; {tag} must be tagged on one of them",
    )
    _require(
        not (on_develop and on_maintenance),
        f"tagged commit is on both {PRODUCER_BRANCH} and {maintenance}; a release must come from exactly one line",
    )
    if on_maintenance:
        return maintenance
    _require(
        remote_branch_tip(root, maintenance) is None,
        f"{maintenance} exists, so {tag} must be tagged on it, not on {PRODUCER_BRANCH}",
    )
    return PRODUCER_BRANCH


def _git_text(root: Path, *args: str) -> str:
    return _run_git(root, *args, check=True, text=True, stdout=subprocess.PIPE, timeout=600).stdout


def _base_release_tags(root: Path, commit: str, branch: str, tag: str | None) -> list[str]:
    from packaging.version import InvalidVersion, Version

    released = Version(tag[1:]) if tag else None
    tags = []
    for name in _git_text(root, "tag", "--points-at", commit, "--list", "v*").split():
        try:
            version = Version(name[1:])
        except InvalidVersion:
            continue
        if version.is_prerelease or version.is_devrelease or version.is_postrelease or version.local:
            continue
        if maintenance_branch(name[1:]) == branch and (released is None or version < released):
            tags.append(name)
    return tags


def _merged_into(commit: str, branch: str, pulls: ListApi) -> bool:
    return any(
        row.get("merge_commit_sha") == commit
        and isinstance(row.get("merged_at"), str)
        and (row.get("base") or {}).get("ref") == branch
        and _is_repository(((row.get("base") or {}).get("repo") or {}).get("full_name"))
        for row in pulls(f"commits/{commit}/pulls")
    )


CREATION_SOURCE_TRAILER = "Develop-Source"
CREATION_REVIEW_PATHS = (
    ".github/review.yml",
    ".github/review-omp-config.yml",
    ".github/review-guidance.md",
    ".github/theseus-lock.json",
    ".github/soundness-paths.txt",
    ".github/inert-paths.txt",
    "scripts/theseus_cli.py",
    "scripts/theseus_release_check.py",
    "_project/scripts/theseus_bootstrap.py",
    "_project/scripts/soundness_paths.py",
    "_project/scripts/review_gateway_host.sh",
)
CREATION_REVIEW_TESTS = (
    "tests/fixtures/review_provider_diversity/omp_catalog_windows.json",
    "tests/unit/scripts/test_review_gateway_host.py",
    "tests/unit/scripts/test_review_policy_pin.py",
    "tests/unit/scripts/test_review_provider_diversity.py",
    "tests/unit/scripts/test_soundness_manifest.py",
    "tests/unit/scripts/test_theseus_cli_base.py",
    "tests/unit/scripts/test_theseus_lock.py",
    "tests/unit/scripts/test_theseus_release_check.py",
    "tests/unit/scripts/test_theseus_release_tree.py",
    "tests/unit/workflows/test_review_gate_workflow.py",
    "tests/unit/workflows/test_review_posting_detector.py",
    "tests/unit/workflows/test_review_verdict_workflow.py",
    "tests/unit/workflows/test_review_workflow.py",
    "tests/unit/workflows/test_theseus_pin_consistency.py",
)
CREATION_REVIEW_WORKFLOW = re.compile(r"\.github/workflows/(review|oracle)-[^/]+")
CREATION_LANDING_PATHS = (
    "make/pr-landing.mk",
    "scripts/agent_write_preflight.sh",
    "scripts/check_primary_clone_clean.sh",
    "scripts/check_primary_clone_stale.py",
    "scripts/make_timing.py",
    "scripts/make_timing_shell.sh",
    "scripts/ci_text_edit_verdict.py",
    "scripts/gh_transient.py",
    "scripts/local_review.py",
    "scripts/pr_arm.py",
    "scripts/pr_base.py",
    "scripts/pr_landing.py",
    "scripts/pr_open_rest.py",
    "scripts/pr_rerun.py",
    "scripts/pr_stale_base.py",
    "scripts/preflight_receipt.py",
    "scripts/trunk_revert.py",
    "scripts/worktree_lifecycle_metadata.py",
    "_project/scripts/check_suites.py",
    "_project/scripts/inert_paths.py",
    "_project/scripts/preflight_targets.py",
    "_project/scripts/soundness_manifest.py",
    "_project/scripts/theseus_prefetch.py",
)
CREATION_LANDING_TESTS = (
    "tests/integration/worktree/test_pr_process.py",
    "tests/unit/scripts/test_ci_text_edit_verdict.py",
    "tests/unit/scripts/test_gh_transient.py",
    "tests/unit/scripts/test_local_review.py",
    "tests/unit/scripts/test_pr_arm.py",
    "tests/unit/scripts/test_pr_base.py",
    "tests/unit/scripts/test_pr_open_rest.py",
    "tests/unit/scripts/test_pr_ready_make.py",
    "tests/unit/scripts/test_pr_rerun.py",
    "tests/unit/scripts/test_pr_stale_base.py",
    "tests/unit/scripts/test_theseus_prefetch.py",
    "tests/unit/scripts/test_trunk_revert.py",
    "tests/fixtures/trunk_red_20261024.json",
    "tests/unit/test_agent_write_preflight_hook_interpreter.py",
    "tests/unit/test_check_primary_clone_stale.py",
    "tests/unit/scripts/test_pr_landing.py",
    "tests/unit/scripts/test_pr_open_base.py",
    "tests/unit/scripts/test_pr_preflight_base.py",
    "tests/unit/scripts/test_preflight_receipt.py",
    "tests/unit/test_release_infrastructure.py",
)


def _creation_sources(root: Path, commit: str) -> list[str]:
    return _git_text(root, "log", "-1", f"--format=%(trailers:key={CREATION_SOURCE_TRAILER},valueonly)", commit).split()


def _earlier_creation_sources(root: Path, base: str) -> list[str]:
    develop = f"refs/remotes/origin/{PRODUCER_BRANCH}"
    found = []
    for earlier in _git_text(root, "rev-list", "--first-parent", base, "--not", develop).split():
        sources = _creation_sources(root, earlier)
        if len(sources) == 1 and re.fullmatch(r"[0-9a-f]{40}", sources[0]) is not None:
            found.append(sources[0])
    return found


def _creation_source(root: Path, creation: str, base: str, branch: str) -> str:
    develop = f"refs/remotes/origin/{PRODUCER_BRANCH}"
    sources = _creation_sources(root, creation)
    _require(
        len(sources) == 1 and re.fullmatch(r"[0-9a-f]{40}", sources[0]) is not None,
        f"{branch} creation commit must name one full {PRODUCER_BRANCH} commit in a {CREATION_SOURCE_TRAILER} trailer",
    )
    source = sources[0]
    fork = _git_text(root, "merge-base", base, develop).strip()
    first_parent = set(_git_text(root, "rev-list", "--first-parent", develop, f"^{fork}").split())
    descends = _run_git(root, "merge-base", "--is-ancestor", fork, source, timeout=60).returncode == 0
    first_parent = first_parent if descends else set()
    _require(
        source in first_parent,
        f"{branch} creation source {source} is not a first-parent {PRODUCER_BRANCH} commit newer than the line's tag",
    )
    for previous in _earlier_creation_sources(root, base):
        _require(
            _run_git(root, "merge-base", "--is-ancestor", previous, source, timeout=60).returncode == 0,
            f"{branch} creation source {source} is older than {previous}, a {CREATION_SOURCE_TRAILER} "
            "already on the line",
        )
    return source


def _state_at(root: Path, revision: str, path: str) -> str:
    return _run_git(root, "ls-tree", "-z", revision, "--", path, stdout=subprocess.PIPE, text=True, timeout=60).stdout


def _plain_target(node: ast.stmt) -> ast.Name | None:
    if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
        return node.targets[0]
    if isinstance(node, ast.AnnAssign) and node.value is not None and isinstance(node.target, ast.Name):
        return node.target
    return None


def _source_landing_paths(root: Path, source: str) -> set[str]:
    result = _run_git(
        root,
        "show",
        f"{source}:scripts/release_artifact_consumer.py",
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    if result.returncode != 0:
        return set()
    try:
        module = ast.parse(result.stdout)
    except SyntaxError as error:
        raise ValueError(
            f"{PRODUCER_BRANCH} at {source} has a release_artifact_consumer.py that does not parse"
        ) from error
    names = {"CREATION_LANDING_PATHS", "CREATION_LANDING_TESTS"}
    declared: dict[str, tuple[str, ...]] = {}
    for node in module.body:
        target = _plain_target(node)
        if target is None:
            bound = {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)} & names
            _require(
                not bound,
                f"{PRODUCER_BRANCH} at {source} declares {sorted(bound)[0] if bound else ''} in a form the creation "
                "check cannot read; declare each as a plain assignment of a tuple of paths",
            )
            continue
        if target.id not in names:
            continue
        try:
            value = ast.literal_eval(node.value)
        except ValueError as error:
            raise ValueError(f"{PRODUCER_BRANCH} at {source} declares {target.id} as a non-literal") from error
        _require(
            isinstance(value, tuple) and all(isinstance(path, str) for path in value),
            f"{PRODUCER_BRANCH} at {source} declares {target.id} as something other than a tuple of paths",
        )
        declared[target.id] = value
    _require(
        not declared or declared.keys() == names,
        f"{PRODUCER_BRANCH} at {source} declares only one of {', '.join(sorted(names))}",
    )
    return {path for value in declared.values() for path in value}


def creation_carried_paths(root: Path, *revisions: str, landing: Collection[str] | None = None) -> set[str]:
    paths = {*CREATION_REVIEW_PATHS, *CREATION_REVIEW_TESTS}
    paths |= {*CREATION_LANDING_PATHS, *CREATION_LANDING_TESTS} if landing is None else set(landing)
    for revision in revisions:
        listing = _git_text(root, "ls-tree", "-r", "-z", "--name-only", revision, "--", ".github/workflows")
        paths.update(path for path in listing.split("\0") if CREATION_REVIEW_WORKFLOW.fullmatch(path))
    return paths


def _creation_changes(root: Path, parent: str, creation: str) -> list[tuple[str, str, str, str]]:
    fields = _git_text(root, "diff-tree", "-r", "-z", "--no-renames", "--raw", parent, creation).split("\0")
    changes = []
    for header, path in zip(fields[0::2], fields[1::2], strict=False):
        if not header:
            continue
        _, new_mode, _, new_blob, status = header.lstrip(":").split(" ")
        changes.append((status, path, new_mode, new_blob))
    return changes


def _verify_line(root: Path, branch: str, tip: str, pulls: ListApi, tag: str | None) -> None:
    develop = f"refs/remotes/origin/{PRODUCER_BRANCH}"
    line = _git_text(root, "rev-list", "--first-parent", tip, "--not", develop).split()
    _require(bool(line), f"{tag or tip} has no commits of its own on {branch}")
    for entry in _git_text(root, "rev-list", "--parents", "--no-walk", *line).splitlines():
        _require(len(entry.split()) == 2, f"{branch} commit {entry.split()[0]} is not a single-parent commit")
    older = f" older than {tag}" if tag else ""
    _require(
        bool(_base_release_tags(root, _git_text(root, "rev-parse", f"{line[-1]}^1").strip(), branch, tag)),
        f"{branch} does not start from a final release tag of its minor{older}",
    )
    if tag:
        _require(_merged_into(tip, branch, pulls), f"{tag} does not point at a pull request merged into {branch}")
    for candidate in line[1:] if tag else line:
        if _merged_into(candidate, branch, pulls):
            continue
        base = _git_text(root, "rev-parse", f"{candidate}^1").strip()
        _require(
            bool(_base_release_tags(root, base, branch, tag)),
            f"{branch} commit {candidate} is neither a pull request merged into it "
            "nor a creation commit on a final release tag of its minor",
        )
        _verify_creation(root, candidate, base, branch)


def verify_maintenance_line(root: Path, tag: str, commit: str, branch: str, pulls: ListApi) -> None:
    _verify_line(root, branch, commit, pulls, tag)


def verify_line(root: Path, branch: str, tip: str, pulls: ListApi) -> None:
    _require(MAINTENANCE_BRANCH.fullmatch(branch) is not None, "invalid maintenance branch")
    _verify_line(root, branch, tip, pulls, None)


def _verify_creation(root: Path, creation: str, base: str, branch: str) -> None:
    source = _creation_source(root, creation, base, branch)
    for status, path, mode, blob in _creation_changes(root, base, creation):
        expected = "" if status == "D" else f"{mode} blob {blob}\t{path}\0"
        _require(
            _state_at(root, source, path) == expected,
            f"{branch} creation {'deletes' if status == 'D' else 'sets'} {path}, "
            f"which differs from {PRODUCER_BRANCH} at {source}",
        )
    for path in sorted(creation_carried_paths(root, creation, source, landing=_source_landing_paths(root, source))):
        _require(
            _state_at(root, creation, path) == _state_at(root, source, path),
            f"{branch} creation does not carry {path} as {PRODUCER_BRANCH} has it at {source}",
        )
    _verify_derived_paths_attested(root, creation, branch)


def _load_yaml(text: str, label: str) -> Any:
    import yaml

    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError(f"cannot parse {label} while checking the derived paths") from exc


def _derived_path_entries(policy_text: str) -> list[dict[str, Any]]:
    policy = _load_yaml(policy_text, "review.yml")
    if not isinstance(policy, dict) or policy.get("evidence") is None:
        return []
    evidence = policy["evidence"]
    _require(isinstance(evidence, dict), "review.yml evidence must be a mapping")
    entries = evidence.get("derived_paths")
    if entries is None:
        return []
    _require(isinstance(entries, list), "review.yml evidence.derived_paths must be a list")
    _require(all(isinstance(entry, dict) for entry in entries), "each review.yml derived path must be a mapping")
    return entries


def _derived_directory(entry: dict[str, Any]) -> str:
    files = entry.get("files")
    summary = entry.get("summary")
    if not isinstance(files, list) or not files or not isinstance(summary, str):
        return ""
    paths = [*files, summary]
    if not all(isinstance(path, str) and path for path in paths):
        return ""
    common = posixpath.commonpath([posixpath.dirname(path) or "." for path in paths])
    return "" if common in (".", "/") else common


def _detects_directory_change(run: str, name: str, directory: str) -> bool:
    lines = [line.strip() for line in run.splitlines()]
    lines = [line for line in lines if line and not line.startswith("#")]
    opener = [
        index
        for index, line in enumerate(lines)
        if line.startswith(f"if grep -q '^{directory}/' ") and line.endswith("; then")
    ]
    writes = [line for line in lines if f"{name}=" in line]
    if len(opener) != 1 or len(writes) != 2:
        return False
    start = opener[0]
    return lines[start + 1 : start + 5] == [
        f'echo "{name}=true" >> "$GITHUB_OUTPUT"',
        "else",
        f'echo "{name}=false" >> "$GITHUB_OUTPUT"',
        "fi",
    ]


def _ci_paths_flag_tests_directory(jobs: dict[str, Any], flag: str, directory: str) -> bool:
    ci_paths = jobs.get("ci-paths")
    outputs = ci_paths.get("outputs") if isinstance(ci_paths, dict) else None
    value = outputs.get(flag) if isinstance(outputs, dict) else None
    mapped = re.fullmatch(r"\$\{\{ steps\.([\w-]+)\.outputs\.([\w-]+) \}\}", value) if isinstance(value, str) else None
    steps = ci_paths.get("steps") if isinstance(ci_paths, dict) else None
    if not mapped or not isinstance(steps, list) or not directory:
        return False
    for step in steps:
        if isinstance(step, dict) and step.get("id") == mapped.group(1):
            return _detects_directory_change(str(step.get("run", "")), mapped.group(2), directory)
    return False


def _tooling_requires_attesting_job(workflow_text: str, entry: dict[str, Any]) -> bool:
    workflow = _load_yaml(workflow_text, "ci.yml")
    jobs = workflow.get("jobs") if isinstance(workflow, dict) else None
    tooling = jobs.get("tooling") if isinstance(jobs, dict) else None
    if not isinstance(tooling, dict):
        return False
    needs = tooling.get("needs")
    needs = [needs] if isinstance(needs, str) else needs if isinstance(needs, list) else []
    steps = tooling.get("steps")
    runs = (
        "\n".join(str(step.get("run", "")) for step in steps if isinstance(step, dict))
        if isinstance(steps, list)
        else ""
    )
    directory = _derived_directory(entry)
    for job_id, job in jobs.items():
        if not isinstance(job, dict) or job.get("name") != entry.get("attested_by") or job_id not in needs:
            continue
        escaped = re.escape(str(job_id))
        if len(re.findall(rf"--(?:always|expect) {escaped}(?![\w.-])", runs)) != 1:
            continue
        if re.search(rf"--always {escaped}(?![\w.-])", runs):
            return True
        flagged = re.search(
            rf"--expect {escaped}=\$\{{\{{ needs\.ci-paths\.outputs\.([\w-]+) == 'true' \}}\}}(?![\w.-])", runs
        )
        if flagged and _ci_paths_flag_tests_directory(jobs, flagged.group(1), directory):
            return True
    return False


def _verify_derived_paths_attested(root: Path, creation: str, branch: str) -> None:
    policy_path = ".github/review.yml"
    if not _state_at(root, creation, policy_path):
        return
    entries = _derived_path_entries(_git_text(root, "show", f"{creation}:{policy_path}"))
    if not entries:
        return
    ci_path = ".github/workflows/ci.yml"
    workflow = _git_text(root, "show", f"{creation}:{ci_path}") if _state_at(root, creation, ci_path) else ""
    for entry in entries:
        attested_by = entry.get("attested_by")
        _require(
            bool(workflow) and isinstance(attested_by, str) and _tooling_requires_attesting_job(workflow, entry),
            f"{branch} creation carries the derived path {entry.get('name')!r} attested by {attested_by!r}, "
            f"but its {ci_path} has no job of that name that tooling needs and requires, with --always or with "
            "--expect on a needs.ci-paths.outputs flag that tests the derived data directory, once",
        )


def resolve_tag(root: Path, tag: str) -> dict[str, str]:
    _require(bool(re.fullmatch(TAG_PATTERN, tag)), "invalid version tag")

    def git(*args: str) -> str:
        return _run_git(root, *args, check=True, text=True, stdout=subprocess.PIPE, timeout=60).stdout.strip()

    ref = f"refs/tags/{tag}"
    _require(git("cat-file", "-t", ref) == "tag", "lightweight tags are unsupported")
    commit = git("rev-parse", f"{ref}^{{commit}}")
    _require(git("rev-parse", "HEAD") == commit, "checkout differs from tagged source")
    _require(not git("status", "--porcelain", "--untracked-files=all"), "tagged source checkout is dirty")
    spec = importlib.util.spec_from_file_location("_release_version", Path(__file__).with_name("release_flow.py"))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    version = tomllib.loads(git("show", f"{commit}:pyproject.toml"))["project"]["version"]
    _require(module.normalize_version(tag[1:]) == module.normalize_version(version) is not None, "tag/version mismatch")
    protected_line(root, tag, commit)
    return {"tag": tag, "tag_object": git("rev-parse", ref), "head_sha": commit, "version": version}


def _committed_snapshot(root: Path, commit: str, destination: Path) -> None:
    _require(bool(re.fullmatch(r"[0-9a-f]{40}", commit)), "invalid snapshot commit")
    entries = _run_git(
        root,
        "ls-tree",
        "-rlz",
        commit,
        "--",
        "benchbox",
        "scripts",
        "pyproject.toml",
        check=True,
        stdout=subprocess.PIPE,
        timeout=60,
    ).stdout
    files = []
    declared_total = 0
    for entry in entries.split(b"\0"):
        if not entry:
            continue
        identity, raw_name = entry.split(b"\t", 1)
        mode, kind, oid, raw_size = identity.split()
        name = raw_name.decode("utf-8")
        path = PurePosixPath(name)
        _require(
            mode in {b"100644", b"100755"}
            and kind == b"blob"
            and not path.is_absolute()
            and all(part not in {".", ".."} for part in path.parts)
            and not any(char in name for char in "\\:\0"),
            "unsafe committed snapshot member",
        )
        declared_size = int(raw_size)
        declared_total += declared_size
        _require(declared_total <= MAX_PAYLOAD_BYTES, "committed snapshot exceeds size limit")
        files.append((name, mode, oid, declared_size))
    _require(len(files) <= 10000, "committed snapshot has too many files")
    with tempfile.TemporaryFile() as batch:
        _run_git(
            root,
            "cat-file",
            "--batch",
            input=b"".join(oid + b"\n" for _, _, oid, _ in files),
            stdout=batch,
            check=True,
            timeout=60,
        )
        batch.seek(0)
        for name, mode, oid, declared_size in files:
            header = batch.readline().split()
            _require(len(header) == 3 and header[:2] == [oid, b"blob"], "snapshot object identity differs")
            size = int(header[2])
            _require(size == declared_size, "snapshot object size differs from its tree entry")
            target = destination / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                remaining = size
                while remaining:
                    chunk = batch.read(min(remaining, 1024 * 1024))
                    _require(bool(chunk), "truncated snapshot object")
                    stream.write(chunk)
                    remaining -= len(chunk)
            _require(batch.read(1) == b"\n", "malformed snapshot object boundary")
            target.chmod(0o755 if mode == b"100755" else 0o644)


_VERIFIER_BOOTSTRAP = r"""
import runpy
import sys
import types
from pathlib import Path

snapshot, verifier = Path(sys.argv[1]), sys.argv[2]
for name, relative in (("benchbox", "benchbox"), ("benchbox.utils", "benchbox/utils")):
    stub = types.ModuleType(name)
    stub.__path__ = [str(snapshot / relative)]
    sys.modules[name] = stub
sys.argv = [verifier, *sys.argv[3:]]
runpy.run_path(verifier, run_name="__main__")
"""


def _verify_committed_binaries(root: Path, commit: str, distributions: list[Path]) -> None:
    with tempfile.TemporaryDirectory(prefix="release-source-") as temporary:
        snapshot = Path(temporary)
        _committed_snapshot(root, commit, snapshot)
        verifier = snapshot / "scripts/verify_distribution_binaries.py"
        _require(verifier.is_file(), "tagged source lacks required distribution binary verifier")
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-S",
                "-B",
                "-c",
                _VERIFIER_BOOTSTRAP,
                str(snapshot),
                str(verifier),
                *[str(path.resolve()) for path in distributions],
                "--source-root",
                str(snapshot / "benchbox/_binaries"),
            ],
            cwd=snapshot,
            env=_child_environment(),
            check=True,
            timeout=120,
        )


def _publish_output(stage: Path, output: Path) -> None:
    if os.name == "nt":
        os.rename(stage, output)
        return
    library = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        operation = getattr(library, "renamex_np", None)
        _require(operation is not None, "atomic no-replace publication is unsupported")
        operation.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        operation.restype = ctypes.c_int
        result = operation(os.fsencode(stage), os.fsencode(output), 0x4)
    elif sys.platform.startswith("linux"):
        operation = getattr(library, "renameat2", None)
        _require(operation is not None, "atomic no-replace publication is unsupported")
        operation.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        operation.restype = ctypes.c_int
        result = operation(-100, os.fsencode(stage), -100, os.fsencode(output), 1)
    else:
        raise ValueError("atomic no-replace publication is unsupported")
    if result != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(output))


def _reap_download(process: subprocess.Popen[bytes], reader: threading.Thread | None, stop: threading.Event) -> None:
    stop.set()
    try:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    finally:
        if process.poll() is None:
            process.kill()
        try:
            process.wait(timeout=5)
        finally:
            assert process.stdout is not None
            process.stdout.close()
            if reader is not None and reader.ident is not None:
                reader.join(timeout=0.2)


def _download(artifact_id: int, archive: Path) -> None:
    _require(os.name != "nt", "artifact download needs POSIX process-group ownership; Windows is unsupported")
    spec = importlib.util.spec_from_file_location(
        "_release_clock", Path(__file__).resolve().parents[1] / "benchbox/utils/clock.py"
    )
    assert spec is not None and spec.loader is not None
    clock = importlib.util.module_from_spec(spec)
    previous_clock = sys.modules.get(spec.name)
    sys.modules[spec.name] = clock
    try:
        spec.loader.exec_module(clock)
    finally:
        if previous_clock is None:
            sys.modules.pop(spec.name, None)
        else:
            sys.modules[spec.name] = previous_clock
    started = clock.mono_time()
    chunks: queue.Queue[bytes | Exception] = queue.Queue(maxsize=1)
    stop = threading.Event()
    total = 0
    created = False
    try:
        with archive.open("xb") as stream:
            created = True
            process = subprocess.Popen(
                ["gh", "api", "--hostname", "github.com", f"repos/{REPOSITORY}/actions/artifacts/{artifact_id}/zip"],
                stdout=subprocess.PIPE,
                bufsize=0,
                start_new_session=True,
                env=_gh_environment(),
            )
            assert process.stdout is not None

            def read() -> None:
                assert process.stdout is not None
                while not stop.is_set():
                    try:
                        chunk: bytes | Exception = process.stdout.read(1024 * 1024)
                    except Exception as exc:
                        chunk = exc
                    while not stop.is_set():
                        try:
                            chunks.put(chunk, timeout=0.05)
                            break
                        except queue.Full:
                            continue
                    if not chunk or isinstance(chunk, Exception):
                        return

            reader: threading.Thread | None = None
            try:
                reader = threading.Thread(target=read, daemon=True)
                reader.start()
                while True:
                    remaining = DOWNLOAD_TIMEOUT_SECONDS - clock.elapsed_seconds(started)
                    _require(remaining > 0, "artifact download deadline exceeded")
                    try:
                        chunk = chunks.get(timeout=remaining)
                    except queue.Empty as exc:
                        raise ValueError("artifact download deadline exceeded") from exc
                    if isinstance(chunk, Exception):
                        raise chunk
                    if not chunk:
                        break
                    total += len(chunk)
                    _require(total <= MAX_PAYLOAD_BYTES, "archive exceeds size limit")
                    stream.write(chunk)
                remaining = DOWNLOAD_TIMEOUT_SECONDS - clock.elapsed_seconds(started)
                _require(remaining > 0, "artifact download deadline exceeded")
                _require(process.wait(timeout=remaining) == 0, "artifact download failed")
            finally:
                _reap_download(process, reader, stop)
    except BaseException:
        if created:
            archive.unlink(missing_ok=True)
        raise


def hosted_refspecs(tag: str | None) -> list[str]:
    refspecs = ["refs/heads/develop:refs/remotes/origin/develop", "refs/heads/release/*:refs/remotes/origin/release/*"]
    if tag is not None:
        _require(bool(re.fullmatch(TAG_PATTERN, tag)), "invalid version tag")
        refspecs.append(f"+refs/tags/{tag}:refs/tags/{tag}")
    return refspecs


def fetch_hosted_refs(source: Path, tag: str | None, *, prune: bool = False) -> None:
    _run_git(
        source,
        "fetch",
        "--no-tags",
        *(["--prune"] if prune else []),
        f"https://github.com/{REPOSITORY}.git",
        *hosted_refspecs(tag),
        check=True,
        timeout=600,
    )


def resolve_line_tip(root: Path, branch: str, tip: str | None) -> str:
    _require(MAINTENANCE_BRANCH.fullmatch(branch) is not None, "invalid maintenance branch")
    if tip is None:
        tip = remote_branch_tip(root, branch)
        _require(tip is not None, f"{branch} does not exist on the hosted repository")
    _require(re.fullmatch(r"[0-9a-f]{40}", tip) is not None, "line tip must be a full commit SHA")
    _require(
        _run_git(root, "cat-file", "-e", f"{tip}^{{commit}}", stderr=subprocess.DEVNULL, timeout=60).returncode == 0,
        f"line tip {tip} is not a commit in the checkout",
    )
    return tip


def _commit_distance(root: Path, commit: str, other: str) -> tuple[int, int] | None:
    result = _run_git(
        root,
        "rev-list",
        "--left-right",
        "--count",
        f"{commit}...{other}",
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        timeout=60,
    )
    if result.returncode != 0:
        return None
    only_commit, only_other = (int(value) for value in result.stdout.split())
    return only_commit, only_other


def nearest_tested_commits(
    root: Path, commit: str, api: Api, branch: str, limit: int = NEAREST_CANDIDATE_LIMIT
) -> dict[str, str]:
    payload = api(
        f"actions/workflows/trunk.yml/runs?branch={quote(branch, safe='')}"
        f"&event={PRODUCER_EVENT}&status=success&per_page=100&page=1"
    )
    runs = payload.get("workflow_runs")
    _require(isinstance(runs, list), "malformed API page")
    runs = [run for run in runs if isinstance(run, dict) and run.get("conclusion") == "success"]
    runs.sort(
        key=lambda run: (str(run.get("created_at")), run.get("id") if type(run.get("id")) is int else 0), reverse=True
    )
    candidates: list[str] = []
    for run in runs:
        sha = run.get("head_sha")
        if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha) and sha != commit and sha not in candidates:
            candidates.append(sha)
    descendants: list[tuple[int, str]] = []
    ancestors: list[tuple[int, str]] = []
    for sha in candidates[:limit]:
        distance = _commit_distance(root, commit, sha)
        if distance is None:
            continue
        only_commit, only_other = distance
        if only_commit == 0 and only_other > 0:
            descendants.append((only_other, sha))
        elif only_other == 0 and only_commit > 0:
            ancestors.append((only_commit, sha))
    found: dict[str, str] = {}
    for label, rows in (("descendant", descendants), ("ancestor", ancestors)):
        for _, sha in sorted(rows):
            try:
                select_producer(sha, api, branch=branch)
            except ValueError:
                continue
            found[label] = sha
            break
    return found


def _replaced_commit_hint(root: Path, commit: str, api: Api, branch: str) -> str:
    try:
        found = nearest_tested_commits(root, commit, api, branch)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return f"the nearest tested commit could not be determined ({exc})"
    if not found:
        return f"no tested {branch} commit with a distribution artifact was found among the newest {NEAREST_CANDIDATE_LIMIT} successful trunk runs"
    parts = [
        f"nearest tested {label} on {branch}: {found[label]}" for label in ("descendant", "ancestor") if label in found
    ]
    return "; ".join(parts)


def admit(
    root: Path, tag: str, output: Path, api: Api = github_json, pulls: ListApi = github_json_list
) -> dict[str, Any]:
    source = resolve_tag(root, tag)
    branch = protected_line(root, tag, source["head_sha"])
    if branch != PRODUCER_BRANCH:
        verify_maintenance_line(root, tag, source["head_sha"], branch, pulls)
    try:
        run, job, artifact = select_producer(source["head_sha"], api, branch=branch)
    except NoProducerRun as exc:
        hint = _replaced_commit_hint(root, source["head_sha"], api, branch)
        raise ValueError(
            f"{exc} for {source['head_sha']} (its push may have been replaced while waiting); {hint}"
        ) from exc
    _require(not output.exists(), "output already exists")
    output.parent.mkdir(parents=True, exist_ok=True)
    output = output.parent.resolve(strict=True) / output.name
    _require_private_parent(output.parent)
    with tempfile.TemporaryDirectory(prefix="release-admission-", dir=output.parent) as temporary:
        stage = Path(temporary)
        staged = stage.stat()
        archive = stage / "download.zip"
        _download(artifact["id"], archive)
        payloads = verify_archive(archive, artifact)
        archive.unlink()
        for name, payload in payloads.items():
            (stage / name).write_bytes(payload)
        receipt = verify_producer_receipt(stage, run, job)
        from packaging.utils import parse_sdist_filename, parse_wheel_filename
        from packaging.version import Version

        for name in receipt["files"]:
            package, version = parse_wheel_filename(name)[:2] if name.endswith(".whl") else parse_sdist_filename(name)
            _require(
                package == "benchbox" and version == Version(source["version"]), "distribution package/version mismatch"
            )
        _verify_committed_binaries(root, source["head_sha"], [stage / name for name in receipt["files"]])
        current = select_producer(source["head_sha"], api, branch=branch)
        _require(current == (run, job, artifact), "producer changed during admission")
        _require(resolve_tag(root, tag) == source, "tagged source changed during admission")
        _require(protected_line(root, tag, source["head_sha"]) == branch, "release line changed during admission")
        if branch != PRODUCER_BRANCH:
            verify_maintenance_line(root, tag, source["head_sha"], branch, pulls)
        summary = {
            **source,
            "producer": receipt,
            "artifact_id": artifact["id"],
            "artifact_digest": artifact["digest"],
            "expires_at": artifact["expires_at"],
        }
        (stage / "admission-receipt.json").write_text(json.dumps(summary, indent=2) + "\n")
        _require(not output.exists(), "output appeared during admission")
        now = stage.stat()
        _require(
            not stage.is_symlink() and (now.st_dev, now.st_ino) == (staged.st_dev, staged.st_ino),
            "staging directory changed during admission",
        )
        _publish_output(stage, output)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    produce = commands.add_parser("producer")
    produce.add_argument("--dist", type=Path, required=True)
    consume = commands.add_parser("admit")
    consume.add_argument("--source", type=Path, required=True)
    consume.add_argument("--tag", required=True)
    consume.add_argument("--output", type=Path, required=True)
    line = commands.add_parser("line")
    line.add_argument("--source", type=Path, required=True)
    line.add_argument("--tag", required=True)
    verify = commands.add_parser("verify-line")
    verify.add_argument("--source", type=Path, required=True)
    verify.add_argument("--branch", required=True)
    verify.add_argument("--tip")
    args = parser.parse_args(argv)
    try:
        if args.command == "producer":
            run_id, attempt = int(os.environ["GITHUB_RUN_ID"]), int(os.environ["GITHUB_RUN_ATTEMPT"])
            run = github_json(f"actions/runs/{run_id}")
            _require(
                run["id"] == run_id and run["run_attempt"] == attempt and run["head_sha"] == os.environ["GITHUB_SHA"],
                "workflow context differs from API producer",
            )
            _require(run["repository"]["id"] == int(os.environ["GITHUB_REPOSITORY_ID"]), "repository context differs")
            job = running_producer_job(run_id, attempt)
            receipt = producer_receipt(args.dist, run, job)
            (args.dist / PRODUCER_RECEIPT).write_text(json.dumps(receipt, indent=2) + "\n")
        elif args.command == "line":
            source = args.source.resolve()
            print(protected_line(source, args.tag, resolve_tag(source, args.tag)["head_sha"]))
        elif args.command == "verify-line":
            source = args.source.resolve()
            fetch_hosted_refs(source, None, prune=True)
            tip = resolve_line_tip(source, args.branch, args.tip)
            verify_line(source, args.branch, tip, github_json_list)
            print(f"{args.branch} {tip} verified")
        else:
            fetch_hosted_refs(args.source, args.tag)
            print(json.dumps(admit(args.source.resolve(), args.tag, args.output.absolute()), indent=2))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        parser.exit(1, f"Release artifact admission failed: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
