from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
from pathlib import Path
from time import monotonic

import cloud_progress as progress
from cloud_handoff import HandoffError, _poll_report, _run, parse_report, push_report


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
    if latest != state and latest != beat:
        raise HandoffError("another writer changed the handoff; stop")
    return oid, latest


def supervise(state: progress.Progress, oid: str, command: list[str]) -> int:
    timeout, reason = state.remaining(progress.timestamp())
    deadline = monotonic() + timeout
    overall = monotonic() + state.started + progress.OVERALL - progress.timestamp()
    if timeout <= 0:
        raise HandoffError(reason)
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, start_new_session=True) as child:
        try:
            while True:
                remaining = min(overall, deadline) - monotonic()
                if remaining <= 0:
                    raise HandoffError("handoff stage expired; do not repeat the command")
                try:
                    return child.wait(timeout=min(progress.HEARTBEAT, remaining))
                except subprocess.TimeoutExpired:
                    if child.poll() is not None:
                        return child.returncode
                oid, state = _heartbeat(oid, state)
                deadline = monotonic() + state.remaining(progress.timestamp())[0]
        finally:
            if child.poll() is None:
                if hasattr(os, "killpg") and hasattr(signal, "SIGTERM") and hasattr(signal, "SIGKILL"):
                    try:
                        os.killpg(child.pid, signal.SIGTERM)
                        child.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                else:
                    child.kill()


def run(sha: str, attempt: str, phase: str, command: list[str]) -> int:
    oid, previous = current(sha, attempt)
    if phase == "finish":
        message = Path("/tmp/cloud-handoff-report.txt").read_text(encoding="utf-8").strip()
        kind = message.partition(":")[0]
        if kind not in ("error", "failure", "success") or (kind == "success" and previous.phase != "report"):
            raise HandoffError("invalid or premature final report")
        first, _, body = message.partition("\n")
        push_report(sha, previous.message(first) + "\n\n" + body.strip(), oid)
        return 0
    if previous.remaining(progress.timestamp())[0] <= 0:
        raise HandoffError("pending handoff has expired")
    if (_run(["git", "rev-parse", "HEAD"]), _run(["git", "branch", "--show-current"])) != (sha, previous.branch):
        raise HandoffError("wrong branch or commit for this attempt")
    if phase == "bootstrap" and previous.phase in ("launch", "workspace"):
        if previous.provider == "codex":
            ready = int(Path(f"/tmp/cloud-checkout-{attempt}").read_text(encoding="ascii"))
            now = progress.timestamp()
            if not previous.started <= ready <= now or now - ready >= progress.CHECKOUT:
                raise HandoffError("checkout timed out or workspace timestamp is invalid")
        previous = previous.advance("checkout")
    if phase == previous.phase:
        raise HandoffError("this handoff stage has already started; do not repeat it")
    state = previous.advance(phase)
    oid = push_report(sha, state.message(), oid)
    if not command:
        if phase != "bootstrap":
            raise HandoffError("missing stage command")
        return 0
    log = {"preflight": "/tmp/pr-preflight.log", "publication": "/tmp/cloud-handoff-pr-open.log"}.get(phase)
    if log:
        command = [sys.executable, "scripts/cloud_verify_log.py", log, *command]
    status = supervise(state, oid, command)
    if not status and phase == "publication":
        oid, latest = current(sha, attempt)
        push_report(sha, latest.advance("report").message(), oid)
    return status


def _terminate(signum: int, _frame: object) -> None:
    raise SystemExit(128 + signum)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("sha")
    parser.add_argument("attempt")
    parser.add_argument("phase", choices=("bootstrap", "preflight", "publication", "finish"))
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _terminate)
    try:
        return run(args.sha, args.attempt, args.phase, args.command)
    except (HandoffError, ValueError, OSError) as exc:
        print(f"cloud-stage: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
