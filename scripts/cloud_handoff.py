#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import os
import re
import select
import shutil
import struct
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from string import Template

CONTEXT = "cloud-handoff"
PROMPT = Path(__file__).resolve().parent / "cloud_handoff_prompt.txt"
CLONE_ROOT_ENV = "BENCHBOX_CLOUD_HANDOFF_DIR"
DEFAULT_CLONE_ROOT = Path.home() / ".cache" / "benchbox" / "cloud-handoff"
PROTECTED_BRANCH = re.compile(r"develop|main|master|published-results|release/.+")
MEMBER_BRANCH = re.compile(r"feat/[^/]+--.+")
GITHUB_REMOTE = re.compile(r"github\.com[:/](?P<repo>[^/:]+/[^/]+?)(?:\.git)?/?$")
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\x1b[()][A-Z0-9]|\x1b[=>]")
SESSION = re.compile(r"(?:--teleport\s+|claude\.ai/code/)(?P<id>session_[A-Za-z0-9]+)(?=[^A-Za-z0-9])")
SHA = re.compile(r"[0-9a-f]{40}")
TRUST_PROMPT = "Itrustthisfolder"
FINAL_STATES = {"success": 0, "failure": 1, "error": 1}
STALLED_EXIT = 3
CREATE_TIMEOUT_SECONDS = 180.0


class HandoffError(Exception):
    pass


def _run(cmd: Sequence[str], cwd: Path | None = None) -> str:
    proc = subprocess.run(list(cmd), cwd=cwd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise HandoffError(f"{' '.join(cmd[:3])} failed: {(proc.stderr or proc.stdout).strip()}")
    return proc.stdout.strip()


def repository_slug(remote_url: str) -> str:
    match = GITHUB_REMOTE.search(remote_url.strip())
    if match is None:
        raise HandoffError(f"origin is not a GitHub repository: {remote_url!r}")
    return match.group("repo")


def check_publishable(branch: str, porcelain: str) -> None:
    if not branch:
        raise HandoffError("HEAD is detached; check out the branch to hand off")
    if PROTECTED_BRANCH.fullmatch(branch):
        raise HandoffError(f"{branch} is a protected branch; hand off a feature branch")
    if MEMBER_BRANCH.fullmatch(branch):
        raise HandoffError(f"{branch} is a batch member branch; batch members open no pull request")
    if porcelain:
        raise HandoffError(
            "the worktree has uncommitted or untracked files; only pushed commits reach the cloud session"
        )


def render_prompt(repo: str, branch: str, sha: str) -> str:
    return Template(PROMPT.read_text(encoding="utf-8")).substitute(repo=repo, branch=branch, sha=sha)


def session_id(output: str) -> str | None:
    match = SESSION.search(ANSI.sub("", output).replace("\r", "\n"))
    return match.group("id") if match else None


def trust_prompt_shown(output: str) -> bool:
    return TRUST_PROMPT in re.sub(r"\s+", "", ANSI.sub("", output))


def latest_status(statuses: Sequence[Mapping[str, object]]) -> Mapping[str, object] | None:
    ours = [status for status in statuses if status.get("context") == CONTEXT]
    return max(ours, key=lambda status: (str(status.get("created_at") or ""), int(status.get("id") or 0)), default=None)


def final_exit(status: Mapping[str, object] | None) -> int | None:
    if status is None:
        return None
    return FINAL_STATES.get(str(status.get("state")))


def session_link(statuses: Sequence[Mapping[str, object]]) -> str:
    links = [
        str(status["target_url"])
        for status in statuses
        if status.get("context") == CONTEXT and status.get("target_url")
    ]
    return links[0] if links else ""


def post_status(repo: str, sha: str, state: str, description: str, target_url: str = "") -> None:
    cmd = ["gh", "api", "-X", "POST", f"repos/{repo}/statuses/{sha}", "-f", f"context={CONTEXT}"]
    cmd += ["-f", f"state={state}", "-f", f"description={description[:140]}"]
    if target_url:
        cmd += ["-f", f"target_url={target_url}"]
    _run(cmd)


def prepare_clone(repo: str, branch: str, sha: str, root: Path) -> Path:
    clone = root / repo.replace("/", "-").lower()
    if (clone / ".git").is_dir():
        _run(["git", "fetch", "--quiet", "--depth", "1", "origin", branch], cwd=clone)
        _run(["git", "checkout", "--quiet", "--force", "-B", branch, "FETCH_HEAD"], cwd=clone)
    else:
        root.mkdir(parents=True, exist_ok=True)
        url = f"https://github.com/{repo}.git"
        _run(["git", "clone", "--quiet", "--depth", "1", "--branch", branch, url, str(clone)])
    head = _run(["git", "rev-parse", "HEAD"], cwd=clone)
    if head != sha:
        raise HandoffError(f"the dispatch clone is at {head[:12]}, not the pushed {sha[:12]}")
    return clone


def _stop(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def create_session(prompt: str, cwd: Path, timeout: float = CREATE_TIMEOUT_SECONDS) -> str:
    if shutil.which("claude") is None:
        raise HandoffError("the claude CLI is not on PATH")
    import fcntl
    import termios

    master, slave = os.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 200, 0, 0))
    env = {**os.environ, "TERM": os.environ.get("TERM") or "xterm-256color"}
    proc = subprocess.Popen(
        ["claude", "--cloud", prompt],
        cwd=cwd,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=env,
        start_new_session=True,
    )
    os.close(slave)
    output = ""
    answered_trust = False
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], 1.0)
            if not ready:
                if proc.poll() is not None:
                    break
                continue
            try:
                chunk = os.read(master, 65536)
            except OSError:
                break
            if not chunk:
                break
            output += chunk.decode("utf-8", "replace")
            if not answered_trust and trust_prompt_shown(output):
                time.sleep(0.8)
                os.write(master, b"\x1b[B")
                time.sleep(0.4)
                os.write(master, b"\r")
                answered_trust = True
            found = session_id(output)
            if found:
                return found
    finally:
        _stop(proc)
        os.close(master)
    tail = re.sub(r"\s+", " ", ANSI.sub("", output))[-300:]
    raise HandoffError(f"claude --cloud printed no session id within {timeout:.0f}s; last output: {tail}")


def start(dry_run: bool) -> int:
    branch = _run(["git", "branch", "--show-current"])
    check_publishable(branch, _run(["git", "status", "--porcelain"]))
    repo = repository_slug(_run(["git", "remote", "get-url", "origin"]))
    sha = _run(["git", "rev-parse", "HEAD"])
    prompt = render_prompt(repo, branch, sha)
    if dry_run:
        print(prompt)
        return 0
    _run(["git", "push", "--quiet", "origin", f"HEAD:refs/heads/{branch}"])
    remote = _run(["git", "ls-remote", "origin", f"refs/heads/{branch}"]).split()
    if not remote or remote[0] != sha:
        raise HandoffError(f"origin/{branch} is not at {sha[:12]} after the push")
    print(f"cloud-handoff: pushed {branch} at {sha}")
    clone = prepare_clone(repo, branch, sha, Path(os.environ.get(CLONE_ROOT_ENV) or DEFAULT_CLONE_ROOT))
    session = create_session(prompt, clone)
    url = f"https://claude.ai/code/{session}"
    post_status(repo, sha, "pending", "cloud session started", url)
    print(f"cloud-handoff: session {session} {url}")
    print(f"cloud-handoff: wait with: make cloud-handoff-wait SHA={sha}")
    return 0


def wait(sha: str, timeout_minutes: float, interval_seconds: float) -> int:
    if not SHA.fullmatch(sha):
        raise HandoffError(f"SHA must be a full 40-character commit hash, not {sha!r}")
    repo = repository_slug(_run(["git", "remote", "get-url", "origin"]))
    deadline = time.monotonic() + timeout_minutes * 60
    last: Mapping[str, object] | None = None
    link = ""
    while True:
        try:
            statuses = json.loads(_run(["gh", "api", f"repos/{repo}/commits/{sha}/statuses?per_page=100"]))
        except HandoffError as exc:
            print(f"cloud-handoff: status read failed, retrying: {exc}", file=sys.stderr, flush=True)
            statuses = []
        link = session_link(statuses) or link
        current = latest_status(statuses)
        if current is not None and (last is None or current.get("id") != last.get("id")):
            print(f"cloud-handoff: {current.get('state')}: {current.get('description')}", flush=True)
            last = current
        code = final_exit(current)
        if code is not None:
            return code
        if time.monotonic() >= deadline:
            print(
                f"cloud-handoff: stalled: no final status after {timeout_minutes:g} minutes; open {link or 'the session'}"
            )
            return STALLED_EXIT
        time.sleep(interval_seconds)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Hand a committed branch to a Claude cloud session for preflight and pr-open."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    start_parser = commands.add_parser("start")
    start_parser.add_argument("--dry-run", action="store_true")
    wait_parser = commands.add_parser("wait")
    wait_parser.add_argument("--sha", required=True)
    wait_parser.add_argument("--timeout-minutes", type=float, default=90.0)
    wait_parser.add_argument("--interval-seconds", type=float, default=60.0)
    args = parser.parse_args(argv)
    try:
        if args.command == "start":
            return start(args.dry_run)
        return wait(args.sha, args.timeout_minutes, args.interval_seconds)
    except HandoffError as exc:
        print(f"cloud-handoff: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
