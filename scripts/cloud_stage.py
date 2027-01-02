from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import cloud_progress as progress
from cloud_handoff import HandoffError, _poll_report, _run, parse_report, push_report

monotonic = progress.mono_time


def _pending(report: tuple[str, str] | None, sha: str, attempt: str) -> tuple[str, progress.Progress]:
    if report and parse_report(report[1])[0] == "pending":
        state = progress.parse(report[1], sha)
        if state and state.attempt == attempt:
            return report[0], state
    raise HandoffError("no matching pending handoff; do not publish or restart")


def current(sha: str, attempt: str) -> tuple[str, progress.Progress]:
    return _pending(_poll_report(sha, monotonic() + 30), sha, attempt)


def _heartbeat(oid: str, state: progress.Progress) -> tuple[str, progress.Progress]:
    beat = state.advance(state.phase)
    try:
        return push_report(state.sha, beat.message(), oid), beat
    except HandoffError:
        try:
            report = _poll_report(state.sha, monotonic() + 30)
        except HandoffError:
            return oid, state
    oid, latest = _pending(report, state.sha, state.attempt)
    if latest.updated < state.updated or replace(latest, updated=state.updated) != state:
        raise HandoffError("another writer changed the handoff; stop")
    return oid, latest


def _stop(child: subprocess.Popen) -> None:
    if hasattr(os, "killpg") and hasattr(signal, "SIGTERM") and hasattr(signal, "SIGKILL"):
        try:
            os.killpg(child.pid, signal.SIGTERM)
            child.wait(timeout=10)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            pass
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    else:
        child.kill()


def supervise(state: progress.Progress, oid: str, command: list[str]) -> int:
    now = progress.timestamp()
    timeout, reason = state.remaining(now, worker=True)
    if timeout <= 0:
        raise HandoffError(reason)
    started = monotonic()
    deadline = started + state.worker_start + progress.OVERALL - now
    if state.phase in progress.LIMITS:
        deadline = min(deadline, started + state.since + progress.LIMITS[state.phase] - now)
    idle = started + timeout
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, start_new_session=True) as child:
        try:
            while True:
                remaining = min(deadline, idle) - monotonic()
                if remaining <= 0:
                    raise HandoffError("handoff stage expired; do not repeat the command")
                try:
                    return child.wait(timeout=min(progress.HEARTBEAT, remaining))
                except subprocess.TimeoutExpired:
                    if child.poll() is not None:
                        return child.returncode
                before = oid
                sent = monotonic()
                oid, state = _heartbeat(oid, state)
                if oid != before:
                    idle = sent + progress.IDLE
        finally:
            if child.poll() is None:
                _stop(child)


def _completion(state: progress.Progress) -> Path:
    git_dir = Path(_run(["git", "rev-parse", "--absolute-git-dir"]))
    return git_dir / f"handoff-{state.attempt}-{state.phase}"


def _reconcile(state: progress.Progress) -> progress.Progress:
    if state.done or state.failed:
        return state
    proof = _completion(state)
    if proof.is_file():
        binding, result, completed = proof.read_text(encoding="ascii").rsplit(":", 2)
        if binding == f"{state.sha}:{state.since}" and result in ("passed", "failed"):
            return replace(state, done=result == "passed", failed=result == "failed", updated=int(completed))
    return state


def _complete(state: progress.Progress, status: int = 0) -> None:
    result = "failed" if status else "passed"
    _completion(state).write_text(f"{state.sha}:{state.since}:{result}:{progress.timestamp()}", encoding="ascii")
    try:
        oid, latest = current(state.sha, state.attempt)
        if latest.phase != state.phase or latest.since != state.since:
            raise HandoffError("another stage is already active")
        push_report(state.sha, _reconcile(latest).message(), oid)
    except HandoffError:
        print("cloud-stage: completion recorded locally; next stage will reconcile the report", file=sys.stderr)


def run(sha: str, attempt: str, phase: str, command: list[str]) -> int:
    oid, previous = current(sha, attempt)
    previous = _reconcile(previous)
    if phase == "finish":
        message = Path("/tmp/cloud-handoff-report.txt").read_text(encoding="utf-8").strip()
        kind = message.partition(":")[0]
        if kind not in ("error", "failure", "success") or (kind == "success" and previous.completed != "publication"):
            raise HandoffError("invalid or premature final report")
        first, _, body = message.partition("\n")
        push_report(sha, previous.message(first) + "\n\n" + body.strip(), oid)
        return 0
    previous = previous.on_worker()
    if previous.remaining(progress.timestamp(), worker=True)[0] <= 0:
        raise HandoffError("pending handoff has expired")
    if (_run(["git", "rev-parse", "HEAD"]), _run(["git", "branch", "--show-current"])) != (sha, previous.branch):
        raise HandoffError("wrong branch or commit for this attempt")
    if previous.phase == "launch":
        previous = previous.advance("workspace")
    if phase == "pulse":
        if previous.phase != "workspace" and not previous.done and not previous.failed:
            raise HandoffError("cannot extend a running stage")
        push_report(sha, previous.advance(previous.phase).message(), oid)
        return 0
    if phase == previous.phase:
        raise HandoffError("this handoff stage has already started; do not repeat it")
    if phase != "bootstrap" and (not previous.done or not command):
        raise HandoffError("previous stage did not complete or command missing")
    state = previous.advance(phase)
    oid = push_report(sha, state.message(), oid)
    if not command:
        _complete(state)
        return 0
    log = {"preflight": "/tmp/pr-preflight.log", "publication": "/tmp/cloud-handoff-pr-open.log"}.get(phase)
    if log:
        command = [sys.executable, "scripts/cloud_verify_log.py", log, *command]
    status = 1
    try:
        status = supervise(state, oid, command)
        return status
    finally:
        _complete(state, status)


def _pin_identity() -> None:
    name = os.environ.get("BENCHBOX_GIT_NAME", "").strip()
    email = os.environ.get("BENCHBOX_GIT_EMAIL", "").strip()
    if not name or not email or os.environ.get("BENCHBOX_EPHEMERAL_CLONE") != "1":
        raise HandoffError("set the human cloud Git identity in a disposable clone before reporting")
    if name.lower() in {"chatgpt", "claude", "codex", "gemini", "openai"} or email.lower() in {
        "noreply@anthropic.com",
        "noreply@openai.com",
    }:
        raise HandoffError("a human cloud Git identity is required")
    if len(_run(["git", "worktree", "list", "--porcelain"]).split("\n\n")) != 1:
        raise HandoffError("cloud reporting requires a single disposable checkout")
    _run(["git", "config", "--local", "user.name", name])
    _run(["git", "config", "--local", "user.email", email])
    if not _run(["git", "var", "GIT_AUTHOR_IDENT"]).startswith(f"{name} <{email}> "):
        raise HandoffError("cloud author differs from the configured human identity")


def _terminate(signum: int, _frame: object) -> None:
    raise SystemExit(128 + signum)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("sha")
    parser.add_argument("attempt")
    parser.add_argument("phase", choices=("bootstrap", "preflight", "publication", "pulse", "finish"))
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _terminate)
    try:
        _pin_identity()
        return run(args.sha, args.attempt, args.phase, args.command)
    except (HandoffError, ValueError, OSError) as exc:
        print(f"cloud-stage: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
