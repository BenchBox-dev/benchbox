#!/usr/bin/env python3

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import re
import secrets
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from string import Template
from time import monotonic, sleep

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cloud_progress as progress
import cloud_usage as usage
from pr_open_rest import published_attribution_line, without_cloud_proxy_footer

REPORT_REF = "refs/heads/cloud-handoff/{sha}"
MISSING_REPORT_GRACE_SECONDS = 300
REPORT_READ_SECONDS = 30
_WAIT_DEADLINE: ContextVar[float | None] = ContextVar("wait_deadline", default=None)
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
PR_NUMBER = re.compile(r"PR #(?P<number>[0-9]+)")
STALLED_EXIT = 3
CREATE_TIMEOUT_SECONDS = progress.CREATION
USAGE_TIMEOUT_SECONDS = 8
USAGE_INTERVAL_SECONDS = 300
CURSOR_COLUMN = re.compile(r"\x1b\[[0-9]*[CG]")
LIMIT_MESSAGE = re.compile(
    r"you['’]ve hit your (?:session |weekly |claude )?limit\b|"
    r"(?:claude (?:ai |code )?|weekly |session )?usage limit (?:reached|exceeded)\b",
    re.IGNORECASE,
)
EFFORTS = ("low", "medium", "high", "xhigh", "max")
CODEX_TIMEOUT_SECONDS = progress.OVERALL
CODEX_ENV = "BENCHBOX_CODEX_ENV"
CODEX_THREAD = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
SAVED_ENV = re.compile(CODEX_THREAD.pattern + r"~asenvcfg_[0-9a-f]{32}")
CODEX_GH_VERSION = "2.83.2"
CODEX_GH_ARCHIVE = f"gh_{CODEX_GH_VERSION}_linux_amd64"
CODEX_GH_DIR = "/tmp/benchbox-gh"
CODEX_GH_SHA256 = "ca6e7641214fbd0e21429cec4b64a7ba626fd946d8f9d6d191467545b092015e"
PROMPT_PARTS = {
    "claude": {
        "make": "make",
        "bootstrap": "make cloud-bootstrap",
        "gateway": (
            "If tailscaled or the proxy on 127.0.0.1:1055 is down, run make cloud-gateway. Report status words only. "
            "The gateway must be reachable and omp installed, because make pr-open runs the local review. If the "
            "gateway is unavailable, include in your report the error lines of up.log and tailscaled.log in the "
            "benchbox-cloud-gateway directory under the git directory, with every hostname, IP address, and URL "
            "replaced by <host>."
        ),
        "model_report": (
            "the model IDs and CLI version that this session's own transcript records, as printed by "
            """`grep -ohE '"model": ?"claude[^"]*"|"version": ?"[0-9][^"]*"' """
            """~/.claude/projects/*/"$CLAUDE_CODE_SESSION_ID".jsonl | sort | uniq -c` """
            '(or, if it prints no model, the exact model ID you were told you are, marked "self-reported")'
        ),
    },
    "codex": {
        "make": (
            f'PATH="{CODEX_GH_DIR}/{CODEX_GH_ARCHIVE}/bin:$PATH" '
            "BENCHBOX_EPHEMERAL_CLONE=1 BENCHBOX_HEAVY_MIN_FREE_DISK_GIB=5 make"
        ),
        "bootstrap": (
            'BENCHBOX_EPHEMERAL_CLONE=1 BENCHBOX_GIT_NAME="$(git log -1 --format=%an)" '
            'BENCHBOX_GIT_EMAIL="$(git log -1 --format=%ae)" make cloud-bootstrap'
        ),
        "gateway": (
            "Use only the scoped review credentials already configured for this environment. A new pull request "
            "needs a reachable gateway, pinned omp and a classifier key. If the gateway is configured but down, "
            "run make cloud-gateway. If new-PR requirements are missing, report an environment error and stop. "
            "For an existing pull request, let make pr-open determine whether its review record can be reused. "
            "Report review findings without waiving them. "
            "Before preflight check `gh api --help` for `--slurp`. If absent, run exactly: "
            f"`mkdir -p {CODEX_GH_DIR} && gh release download v{CODEX_GH_VERSION} --repo cli/cli --clobber "
            f"--dir {CODEX_GH_DIR} --pattern {CODEX_GH_ARCHIVE}.tar.gz "
            f"&& (cd {CODEX_GH_DIR} && printf '%s  %s\\n' {CODEX_GH_SHA256} {CODEX_GH_ARCHIVE}.tar.gz | sha256sum -c - "
            f"&& tar -xzf {CODEX_GH_ARCHIVE}.tar.gz)`."
            " Stop and report an environment error if setup fails. Do not replace the system CLI."
        ),
        "model_report": 'the exact model ID you were told you are (marked "self-reported")',
    },
}
FINDING_HEADER = re.compile(
    r"^  \[(?P<severity>Critical|High|Medium|Low|Info)\] "
    r"(?:(?P<id>[^\s:]+) )?(?P<file>\S+):(?P<line>[0-9]+) (?P<title>\S.*)$",
    re.IGNORECASE,
)
HOST_SUFFIXES = (
    "ts.net|com|net|org|io|dev|ai|app|cloud|local|localhost|internal|lan|corp|home|intranet|private|test|example|arpa"
)
SECRET_SHAPED = re.compile(
    r"[A-Za-z][A-Za-z0-9+-]*://\S+"
    r"|\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b"
    r"|(?<![\w:])\[?(?:[0-9a-f]{0,4}:){2,7}[0-9a-f]{0,4}\]?"
    rf"|\b(?:[a-z0-9-]+\.)*[a-z0-9-]+\.(?:{HOST_SUFFIXES})(?::\d+)?(?![\w.])"
    r"|\b(?:[A-Za-z0-9_-]*(?:key|token|secret|password)[A-Za-z0-9_-]*)\s*[=:]\s*\S+"
    r"|\b[A-Za-z0-9_+/=-]{32,}\b",
    re.IGNORECASE,
)
LONG_TOKEN = r"|\b[A-Za-z0-9_+/=-]{32,}\b"
PATH_SECRET_SHAPED = re.compile(SECRET_SHAPED.pattern.removesuffix(LONG_TOKEN), re.IGNORECASE)
REVIEW_NOTE = re.compile(
    r"^(?:Local review\b|Refusing\b|The local review\b|Escalated\b|pr-open:|PR_BODY_FILE\b|REPO must\b"
    r"|origin remote\b|Could not resolve\b|Push failed\b|READY=1\b|Opened as a draft\b)"
)
TITLE_LIMIT = 200
FIELD_LIMIT = 120
NOTE_LIMIT = 300


class HandoffError(Exception):
    pass


def _run(cmd: Sequence[str], cwd: Path | None = None, stdin: str | None = None) -> str:
    deadline = _WAIT_DEADLINE.get()
    timeout = None if deadline is None else deadline - monotonic()
    if timeout is not None and timeout <= 0:
        raise HandoffError("wait deadline reached")
    try:
        proc = subprocess.run(
            list(cmd),
            cwd=cwd,
            input=stdin,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise HandoffError(f"{' '.join(cmd[:2])} exceeded the wait deadline") from exc
    except OSError as exc:
        raise HandoffError(f"{cmd[0]} unavailable: {exc.strerror}") from exc
    if proc.returncode != 0:
        raise HandoffError(f"{' '.join(cmd[:2])} failed: {_redacted(proc.stderr or proc.stdout, NOTE_LIMIT)}")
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


def render_prompt(repo: str, branch: str, sha: str, provider: str = "claude", attempt: str = "") -> str:
    origin_check = (
        f"Confirm privately that origin is the GitHub repository {repo}. "
        "Compare owner/name case-insensitively after removing a trailing slash and .git suffix. "
        "Stop before fetching or writing if not. "
        if provider == "codex"
        else ""
    )
    return Template(PROMPT.read_text(encoding="utf-8")).substitute(
        PROMPT_PARTS[provider],
        repo=repo,
        owner=repo.split("/", 1)[0],
        branch=branch,
        sha=sha,
        origin_check=origin_check,
        attempt=attempt or secrets.token_hex(16),
        checkout_timeout=progress.CHECKOUT,
        execution=(
            "Use run_in_background=true with timeout=5400000 ms, and stay in this session until it finishes."
            if provider == "claude"
            else "Use a persistent tool session with a 90-minute timeout and wait for its exit status."
        ),
    )


def session_id(output: str) -> str | None:
    match = SESSION.search(ANSI.sub("", output).replace("\r", "\n"))
    return match.group("id") if match else None


def trust_prompt_shown(output: str) -> bool:
    return TRUST_PROMPT in re.sub(r"\s+", "", ANSI.sub("", output))


def usage_limit_shown(output: str) -> bool:
    visible = ANSI.sub("", CURSOR_COLUMN.sub(" ", output))
    return LIMIT_MESSAGE.search(" ".join(visible.split())) is not None


def parse_report(message: str) -> tuple[str, str]:
    first = message.strip().splitlines()[0] if message.strip() else ""
    state, _, description = first.partition(":")
    if state.strip() not in (*FINAL_STATES, "pending"):
        return "error", f"unreadable report: {first[:200]!r}"
    return state.strip(), description.strip()


def _redacted(text: str, limit: int, pattern: re.Pattern[str] = SECRET_SHAPED) -> str:
    return pattern.sub("<redacted>", text.strip())[:limit]


def review_finding_lines(output: str) -> list[str]:
    lines = []
    for raw in ANSI.sub("", output).replace("\r", "\n").splitlines():
        match = FINDING_HEADER.match(raw)
        if match is not None:
            ident = _redacted(match["id"] or "-", FIELD_LIMIT)
            location = f"{_redacted(match['file'], FIELD_LIMIT, PATH_SECRET_SHAPED)}:{match['line']}"
            lines.append(f"{ident} {match['severity'].title()} {location} {_redacted(match['title'], TITLE_LIMIT)}")
        elif REVIEW_NOTE.match(raw):
            lines.append(f"note: {_redacted(raw, NOTE_LIMIT)}")
    return lines


def final_exit(state: str) -> int | None:
    return FINAL_STATES.get(state)


def push_report(sha: str, message: str, previous: str = "") -> str:
    empty_tree = _run(["git", "hash-object", "-t", "tree", "--stdin"], stdin="")
    commit = _run(["git", "commit-tree", empty_tree, "-m", message])
    ref = REPORT_REF.format(sha=sha)
    token = _WAIT_DEADLINE.set(monotonic() + REPORT_READ_SECONDS)
    try:
        lease = f"--force-with-lease={ref}:{previous}"
        _run(["git", "push", "--quiet", "--no-verify", lease, "origin", f"{commit}:{ref}"])
    finally:
        _WAIT_DEADLINE.reset(token)
    return commit


def read_report(sha: str) -> tuple[str, str] | None:
    ref = REPORT_REF.format(sha=sha)
    oid = remote_head(ref)
    if oid is None:
        return None
    _run(["git", "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "origin", oid])
    return oid, _run(["git", "log", "-1", "--format=%B", oid])


@contextmanager
def _dispatch_root(repo: str) -> Iterator[Path]:
    root = Path(os.environ.get(CLONE_ROOT_ENV) or DEFAULT_CLONE_ROOT)
    root.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        import fcntl

        with (root / f"{repo.replace('/', '-').lower()}.lock").open("ab") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                yield root
                return
    with tempfile.TemporaryDirectory(dir=root, prefix="parallel-") as isolated:
        yield Path(isolated)


def prepare_clone(repo: str, branch: str, sha: str, root: Path) -> Path:
    clone = root / repo.replace("/", "-").lower()
    if (clone / ".git").is_dir():
        _run(["git", "fetch", "--quiet", "--depth", "1", "origin", branch], cwd=clone)
        _run(["git", "checkout", "--quiet", "--force", "-B", branch, "FETCH_HEAD"], cwd=clone)
    else:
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


def codex_command(prompt: str, model: str = "") -> list[str]:
    command = ["codex", "exec", "--cloud", "--json", "--env", os.environ[CODEX_ENV]]
    if model:
        command += ["--model", model]
    return [*command, prompt]


def _initial(provider: str, sha: str, branch: str) -> progress.Progress:
    now = progress.timestamp()
    return progress.Progress(provider, secrets.token_hex(16), branch, sha, now, "launch", now, now)


class _CodexWatch:
    def __init__(self, state: progress.Progress, timeout: float) -> None:
        self.state = state
        self.observed = monotonic()
        self.deadline = self.observed + timeout
        self.timeout = timeout
        self.stopped = threading.Event()
        self.expiry = ""
        self.recovering = bool(state.session)

    def watch(self, proc: subprocess.Popen[str]) -> None:
        from benchbox.utils.process_group import kill_process_group

        while not self.stopped.is_set():
            remaining, reason = self.state.remaining(progress.timestamp())
            if self.recovering:
                remaining = self.state.started + progress.OVERALL - progress.timestamp()
                reason = "overall timeout"
            elif self.state.phase == "launch":
                remaining = self.state.since + progress.CREATION - progress.timestamp()
                reason = "launch timeout"
            elif self.state.worker_start:
                remaining -= int(monotonic() - self.observed)
            budget = self.deadline - monotonic()
            if min(remaining, budget) <= 0:
                self.expiry = reason if remaining <= 0 else f"stopped after the {self.timeout / 60:g}-minute limit"
                break
            if self.stopped.wait(min(remaining, budget, 15)):
                return
            if self.state.phase == "launch":
                continue
            try:
                report = _poll_report(self.state.sha, min(self.deadline, monotonic() + 10))
                if report is None:
                    continue
                kind, _ = parse_report(report[1])
                update = progress.parse(report[1], self.state.sha)
                if not update or not _matches(update, self.state):
                    self.expiry = "Codex report no longer matches the original session"
                    break
                if kind == "success":
                    if self.stopped.wait(max(0, self.deadline - monotonic())):
                        return
                    self.expiry = "client did not close after report completion"
                    break
                if kind in ("failure", "error"):
                    self.expiry = "cloud session reported a failure"
                    break
                if not update.session:
                    update = replace(update, session=self.state.session)
                if update.worker_start and update != self.state:
                    self.state = update
                    self.observed = monotonic()
            except (HandoffError, ValueError):
                continue
        if not self.stopped.is_set():
            kill_process_group(proc)


def _publish_stage(sha: str, state: progress.Progress, previous: str) -> str:
    try:
        return push_report(sha, state.message(), previous)
    except HandoffError as exc:
        print(f"cloud-handoff: warning: pending report not pushed: {exc}", file=sys.stderr, flush=True)
        return previous


def _binding_path(sha: str) -> Path:
    return Path(_run(["git", "rev-parse", "--absolute-git-dir"])) / f"cloud-codex-{sha}.json"


def _binding(state: progress.Progress) -> dict[str, str | int]:
    return {
        "repo": repository_slug(_run(["git", "remote", "get-url", "origin"])).casefold(),
        "branch": state.branch,
        "sha": state.sha,
        "session": state.session,
        "attempt": state.attempt,
        "started": state.started,
        "environment": hashlib.sha256(os.environ[CODEX_ENV].encode()).hexdigest(),
    }


def _save_binding(state: progress.Progress) -> None:
    path = _binding_path(state.sha)
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as output:
            json.dump(_binding(state), output)
        os.replace(output.name, path)
    except OSError as exc:
        raise HandoffError("cannot save the Codex recovery binding; use ACTION=wait, never redispatch") from exc


def _consume_stream(
    proc: subprocess.Popen[str], state: progress.Progress, monitor: _CodexWatch, reservation: str
) -> bool:
    assert proc.stdout is not None
    resume = bool(state.session)
    thread = ""
    completed = False
    for line in proc.stdout:
        try:
            event = json.loads(line)
        except ValueError:
            return False
        kind = event.get("type") if isinstance(event, dict) else None
        if not isinstance(kind, str) or kind in ("turn.failed", "error") or completed:
            return False
        if kind == "thread.started":
            candidate = event.get("thread_id")
            if not isinstance(candidate, str) or not CODEX_THREAD.fullmatch(candidate) or thread:
                return False
            thread = candidate
            if resume:
                if state.session != f"Codex {thread}":
                    return False
                continue
            state = state.advance("workspace", f"Codex {thread}")
            monitor.state = state
            print(f"cloud-handoff: Codex session {thread}; keep this command running until it ends", flush=True)
            print(f"cloud-handoff: wait with: make cloud-handoff ACTION=wait SHA={state.sha}", flush=True)
            if state.branch:
                _save_binding(state)
            _publish_stage(state.sha, state, reservation)
        elif kind == "turn.completed":
            if not thread:
                return False
            completed = True
    return completed


def run_codex(
    command: Sequence[str], sha: str, timeout: float = CODEX_TIMEOUT_SECONDS, *, state: progress.Progress | None = None
) -> None:
    from benchbox.utils.process_group import kill_process_group

    state = state or _initial("codex", sha, "")
    reservation = "" if state.session else push_report(sha, state.message())
    monitor = _CodexWatch(state, timeout)
    with tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as errors:
        with subprocess.Popen(
            list(command),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=errors,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        ) as proc:
            assert proc.stdout is not None

            threading.Thread(target=monitor.watch, args=(proc,), daemon=True).start()
            try:
                completed = _consume_stream(proc, state, monitor, reservation)
                if not completed:
                    kill_process_group(proc)
                proc.wait()
            except BaseException:
                kill_process_group(proc)
                raise
            finally:
                monitor.stopped.set()
        thread = monitor.state.session.removeprefix("Codex ")
        if not proc.returncode and completed and not monitor.expiry:
            report = _poll_report(sha, monotonic() + REPORT_READ_SECONDS)
            kind = parse_report(report[1])[0] if report else "missing"
            current = progress.parse(report[1], sha) if report else None
            if current and not _matches(current, monitor.state):
                current = None
            if kind == "success" and current:
                return
            reason = "unconfirmed success" if kind == "success" else kind
            article = "an" if reason.startswith(("e", "u")) else "a"
            outcome = f"ended with {article} {reason} report"
            progress.failure(f"Codex turn {outcome}", 0, current or monitor.state)
            raise HandoffError(
                f"Codex session {thread} {outcome}. Check the same thread; "
                f"do not redispatch. Reconcile with make cloud-handoff ACTION=wait SHA={sha}."
            )
        errors.seek(0)
        detail = _redacted((errors.read().strip().splitlines() or ["no error text"])[-1], NOTE_LIMIT)
        if monitor.expiry:
            detail = f"{monitor.expiry}; {detail}"
        progress.failure(monitor.expiry or "Codex client failed", 0, monitor.state)
    label = f"Codex session {thread}" if thread else "Codex (no session ID received)"
    raise HandoffError(
        f"{label} ended without a confirmed completion (exit {proc.returncode}): {detail}. It may still have "
        f"reported: run make cloud-handoff ACTION=wait SHA={sha} before starting another one."
    )


def cloud_command(prompt: str, model: str = "", effort: str = "") -> list[str]:
    command = ["claude", "--cloud", prompt]
    if model:
        command += ["--model", model]
    if effort:
        command += ["--effort", effort]
    return command


def _usage_json(command: list[str], deadline: float) -> dict:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError
    raw = subprocess.check_output(command, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=remaining)
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError
    return data


def _claude_usage(login: dict, deadline: float) -> usage.Capacity:
    email, org = login.get("email"), login.get("orgId")
    if not isinstance(email, str) or not email or not isinstance(org, str) or not org or not shutil.which("omp"):
        return usage.Capacity()
    try:
        data = _usage_json(["omp", "usage", "--provider", "anthropic", "--json", "--no-extensions"], deadline)
        (report,) = (
            row
            for row in data["reports"]
            if row["provider"] == "anthropic"
            and row["metadata"].get("email") == email
            and row["metadata"].get("orgId") == org
        )
        return usage.claude_capacity(report, datetime.now(UTC).timestamp() * 1000)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return usage.Capacity()


def _usage_reset() -> str | None:
    if not shutil.which("omp") or not shutil.which("claude"):
        return None
    try:
        return _check_provider("claude", monotonic() + USAGE_TIMEOUT_SECONDS).reset or None
    except HandoffError:
        return None


def create_session(command: Sequence[str], cwd: Path, timeout: float = CREATE_TIMEOUT_SECONDS) -> str:
    if shutil.which("claude") is None:
        raise HandoffError("the claude CLI is not on PATH")
    import fcntl
    import termios

    master, slave = os.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 200, 0, 0))
    env = {**os.environ, "TERM": os.environ.get("TERM") or "xterm-256color"}
    proc = subprocess.Popen(
        list(command),
        cwd=cwd,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=env,
        start_new_session=True,
    )
    os.close(slave)
    output = ""
    received = 0
    answered_trust = False
    deadline = monotonic() + timeout
    reason = f"timed out after {timeout:g}s"
    try:
        while monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], max(0, min(1.0, deadline - monotonic())))
            if not ready:
                if proc.poll() is not None:
                    reason = "client stopped"
                    break
                continue
            try:
                chunk = os.read(master, 65536)
            except OSError as exc:
                if exc.errno != errno.EIO:
                    reason = f"terminal read failed (errno {exc.errno})"
                    break
                chunk = b""
            if not chunk:
                reason = "terminal closed"
                break
            received += len(chunk)
            output += chunk.decode("utf-8", "replace")
            if not answered_trust and trust_prompt_shown(output):
                sleep(0.8)
                os.write(master, b"\x1b[B")
                sleep(0.4)
                os.write(master, b"\r")
                answered_trust = True
            found = session_id(output)
            if found:
                return found
            if usage_limit_shown(output):
                raise HandoffError(
                    "Claude reported a usage limit. Check /usage for the reset and https://claude.ai/code "
                    "for an existing session before retrying."
                )
        status = proc.poll()
        if status is None and reason == "terminal closed":
            with suppress(subprocess.TimeoutExpired):
                status = proc.wait(timeout=min(0.1, max(0, deadline - monotonic())))
        state = "still running" if status is None else f"exited with status {status}"
        raise HandoffError(
            f"claude --cloud returned no session ID: {reason}; client {state} before cleanup "
            f"({received} bytes received). A session may exist. Check https://claude.ai/code before retrying."
        )
    finally:
        _stop(proc)
        os.close(master)


def remote_head(ref: str) -> str | None:
    listed = _run(["git", "ls-remote", "origin", ref]).split()
    return listed[0] if listed else None


def is_ancestor(old: str, new: str) -> bool:
    def probe() -> int:
        return subprocess.run(
            ["git", "merge-base", "--is-ancestor", old, new], capture_output=True, check=False
        ).returncode

    code = probe()
    if code > 1:
        _run(["git", "fetch", "--quiet", "--no-tags", "origin", old])
        code = probe()
    if code > 1:
        raise HandoffError(f"cannot compare the remote head {old[:12]} with {new[:12]}")
    return code == 0


def push_branch(branch: str, sha: str) -> None:
    ref = f"refs/heads/{branch}"
    read = remote_head(ref)
    command = ["git", "push", "--quiet", "--set-upstream"]
    rewrite = read is not None and not is_ancestor(read, sha)
    if rewrite:
        command.append(f"--force-with-lease={ref}:{read}")
    try:
        _run([*command, "origin", f"HEAD:{ref}"])
    except HandoffError as exc:
        raise HandoffError(f"could not push {ref}: {exc}") from exc
    if rewrite:
        print(f"cloud-handoff: rewrote {branch} on origin from {read} to {sha}")


def open_fork_pulls(repo: str) -> list[tuple[int, str]]:
    fields = "number,isCrossRepository,headRefOid"
    listed = _run(["gh", "pr", "list", "--repo", repo, "--state", "open", "--limit", "1000", "--json", fields])
    return [(pull["number"], pull["headRefOid"]) for pull in json.loads(listed) if pull["isCrossRepository"]]


def contains_commit(sha: str, commit: str) -> bool:
    command = ["git", "merge-base", "--is-ancestor", commit, sha]
    return subprocess.run(command, capture_output=True, check=False).returncode == 0


def tracks_another_repository(branch: str, repo: str) -> bool:
    def configured(key: str) -> str:
        return _run(["git", "config", "--default", "", "--get", f"branch.{branch}.{key}"])

    if configured("merge").startswith("refs/pull/"):
        return True
    remotes = set(_run(["git", "remote"]).split())
    for remote in filter(None, (configured("remote"), configured("pushRemote"))):
        if remote in {".", "origin"}:
            continue
        url = _run(["git", "remote", "get-url", remote]) if remote in remotes else remote
        match = GITHUB_REMOTE.search(url)
        if match is None or match["repo"].lower() != repo.lower():
            return True
    return False


def refuse_fork_branch(repo: str, branch: str, sha: str) -> None:
    pull = next((number for number, head in open_fork_pulls(repo) if contains_commit(sha, head)), None)
    if pull is not None:
        reason = f"{branch} contains the head of fork pull request #{pull}"
    elif tracks_another_repository(branch, repo):
        reason = f"{branch} tracks a branch outside {repo}"
    else:
        return
    raise HandoffError(
        f"{reason}; a hand-off would open a second pull request for the same work. "
        "Run make pr-preflight here, then fast-forward the contributor's branch"
    )


def _check_provider(provider: str, deadline: float) -> usage.Capacity:
    try:
        if provider == "claude":
            if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
                raise HandoffError("remove Claude API credential overrides before dispatch")
            login = _usage_json(["claude", "auth", "status", "--json"], deadline)
            if login.get("loggedIn") is not True or login.get("authMethod") != "claude.ai":
                raise HandoffError("sign in to Claude with a subscription before dispatch")
            return _claude_usage(login, min(deadline, monotonic() + USAGE_TIMEOUT_SECONDS))
        _check_saved_environment()
        if os.environ.get("CODEX_API_KEY") or os.environ.get("OPENAI_API_KEY"):
            raise HandoffError("remove Codex API credential overrides before dispatch")
        status = subprocess.run(
            ["codex", "login", "status"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=max(0, deadline - monotonic()),
            check=True,
        )
        if b"ChatGPT" not in status.stdout + status.stderr:
            raise HandoffError("sign in to Codex with ChatGPT before dispatch")
        help_text = subprocess.check_output(
            ["codex", "exec", "--help"], stderr=subprocess.DEVNULL, timeout=max(0, deadline - monotonic())
        )
        if not all(option in help_text for option in (b"--cloud", b"--json", b"--env")):
            raise HandoffError("the Codex CLI lacks cloud execution support")
        return usage.codex_usage(min(deadline, monotonic() + USAGE_TIMEOUT_SECONDS))
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError) as exc:
        raise HandoffError(f"{provider} authentication or CLI readiness check failed before dispatch") from exc


def _candidate(provider: str, deadline: float) -> usage.Capacity:
    try:
        return _check_provider(provider, deadline)
    except HandoffError:
        return usage.Capacity(blocked="unavailable")


def _route(provider: str, deadline: float) -> str:
    if provider != "auto":
        capacity = _check_provider(provider, deadline)
        if capacity.blocked or capacity.remaining == 0 or (provider == "codex" and capacity.remaining is None):
            reset = f"; reset expected {capacity.reset}" if capacity.reset else ""
            raise HandoffError(f"{provider} {capacity.summary()}{reset}. No session attempted.")
        return provider
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(_candidate, "codex", deadline)
        claude = _candidate("claude", deadline)
        codex = pending.result()
    reason = f"Claude: {claude.summary()}; Codex: {codex.summary()}"
    try:
        selected = usage.select_provider(claude, codex)
    except ValueError as exc:
        raise HandoffError(f"{exc} ({reason})") from exc
    print(f"cloud-handoff: selected {selected} ({reason}; {usage.RESERVE}% reserve)", file=sys.stderr)
    return selected


def _matches(report: progress.Progress, initial: progress.Progress) -> bool:
    return (
        report.provider == initial.provider == "codex"
        and report.branch == initial.branch
        and report.sha == initial.sha
        and (not report.session or report.session == initial.session)
        and report.attempt == initial.attempt
        and report.started == initial.started
    )


def _check_saved_environment() -> None:
    if not SAVED_ENV.fullmatch(os.environ.get(CODEX_ENV, "")):
        raise HandoffError(f"set {CODEX_ENV} to the saved environment's ID, not a running workspace")


def _resume_target(sha: str) -> tuple[str, progress.Progress]:
    _check_saved_environment()
    if not SHA.fullmatch(sha) or _run(["git", "rev-parse", "HEAD"]) != sha:
        raise HandoffError("recover requires the full SHA of the current checkout")
    branch = _run(["git", "branch", "--show-current"])
    check_publishable(branch, _run(["git", "status", "--porcelain"]))
    if remote_head(f"refs/heads/{branch}") != sha or not remote_head("refs/heads/develop"):
        raise HandoffError("the remote head changed or develop is unavailable")
    report = read_report(sha)
    if not report or parse_report(report[1])[0] != "pending":
        raise HandoffError("no pending Codex report; check ACTION=wait before retrying")
    try:
        state = progress.parse(report[1], sha)
        binding = json.loads(_binding_path(sha).read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise HandoffError("no valid local Codex recovery binding; do not redispatch") from exc
    if state and not state.session and isinstance(binding, dict) and isinstance(binding.get("session"), str):
        state = replace(state, session=binding["session"])
    if not state or state.provider != "codex" or state.branch != branch or binding != _binding(state):
        raise HandoffError("pending report differs from the original Codex handoff")
    if not CODEX_THREAD.fullmatch(state.session.removeprefix("Codex ")):
        raise HandoffError("invalid original Codex thread")
    now = progress.timestamp()
    if not 0 <= now - state.started < progress.OVERALL:
        raise HandoffError("expired Codex recovery binding; verify the original session")
    return report[0], state


def _recovery_pr(state: progress.Progress) -> str:
    repo = repository_slug(_run(["git", "remote", "get-url", "origin"]))
    fields = "number,headRefOid,headRefName,baseRefName,isCrossRepository,autoMergeRequest"
    raw = _run(["gh", "pr", "list", "--repo", repo, "--head", state.branch, "--state", "open", "--json", fields])
    try:
        pulls = json.loads(raw)
        if pulls == []:
            return "no open PR"
        if not isinstance(pulls, list) or len(pulls) != 1:
            raise ValueError
        pull = pulls[0]
        if (
            pull["headRefOid"] != state.sha
            or pull["headRefName"] != state.branch
            or pull["baseRefName"] != "develop"
            or pull["isCrossRepository"] is not False
            or pull["autoMergeRequest"] is not None
            or type(pull["number"]) is not int
        ):
            raise ValueError
        return f"PR #{pull['number']}"
    except (ValueError, TypeError, KeyError) as exc:
        raise HandoffError("PR evidence is ambiguous, stale or armed; refusing recovery") from exc


def recover(sha: str) -> int:
    deadline = monotonic() + progress.READINESS
    token = _WAIT_DEADLINE.set(deadline)
    try:
        oid, state = _resume_target(sha)
        evidence = _recovery_pr(state)
        _route("codex", deadline)
        help_text = _run(["codex", "exec", "resume", "--help"])
        if "--cloud" not in help_text or "--json" not in help_text:
            raise HandoffError("installed Codex does not support cloud resume")
        if remote_head(REPORT_REF.format(sha=sha)) != oid or remote_head(f"refs/heads/{state.branch}") != sha:
            raise HandoffError("progress or head changed; use ACTION=wait")
    finally:
        _WAIT_DEADLINE.reset(token)
    prompt = (
        f"Reconcile only the missing terminal report for {sha}, attempt {state.attempt}, {evidence}. "
        "Do not run bootstrap, preflight or pr-open. Never edit the checkout, create a PR or push a branch. "
        "Confirm the original turn stopped and no commands remain. If uncertain or the workspace is unavailable, "
        "stop without writes. Require exact clean checkout and the original branch. Only if the original "
        "publication succeeded, the preflight receipt matches, local review cleared and the same PR is verified "
        "may you report success. Otherwise report the original failure, never claim unverified success. "
        "Use the original human identity and sanitized report instructions. The only permitted remote write is "
        f"python3 scripts/cloud_stage.py {sha} {state.attempt} finish on the existing pending reservation."
    )
    thread = state.session.removeprefix("Codex ")
    run_codex(["codex", "exec", "resume", "--cloud", "--json", thread, prompt], sha, timeout=progress.IDLE, state=state)
    report = _poll_report(sha, monotonic() + REPORT_READ_SECONDS)
    final = progress.parse(report[1], sha) if report else None
    if not report or not final or not _matches(final, state):
        raise HandoffError("the terminal report changed during recovery; check ACTION=wait")
    kind, description = parse_report(report[1])
    number = PR_NUMBER.search(description)
    if kind != "success" or not number or number.group() != evidence or _recovery_pr(state) != evidence:
        raise HandoffError("the recovered report does not match the original PR; check ACTION=wait")
    return _finish_report(sha, report[0], report[1], monotonic(), final)


def start(dry_run: bool, model: str = "", effort: str = "", provider: str = "claude") -> int:
    if provider == "auto" and (model or effort):
        raise HandoffError("pin PROVIDER=claude or PROVIDER=codex before setting MODEL or EFFORT")
    if provider == "codex" and effort:
        raise HandoffError("codex exec --cloud accepts no effort setting; omit EFFORT")
    branch = _run(["git", "branch", "--show-current"])
    check_publishable(branch, _run(["git", "status", "--porcelain"]))
    repo = repository_slug(_run(["git", "remote", "get-url", "origin"]))
    sha = _run(["git", "rev-parse", "HEAD"])
    refuse_fork_branch(repo, branch, sha)
    if not dry_run and remote_head(REPORT_REF.format(sha=sha)) is not None:
        raise HandoffError(
            f"a report already exists for {sha}; do not start a second session. "
            f"Read it first with: make cloud-handoff ACTION=wait SHA={sha}. "
            "If a pending session has ended without reporting, verify that it stopped and use a new commit."
        )
    if not dry_run or provider == "auto":
        started = monotonic()
        try:
            provider = _route(provider, started + progress.READINESS)
        except HandoffError:
            progress.failure("provider unavailable", monotonic() - started, retry_safe=True)
            raise
    state = _initial(provider, sha, branch)
    prompt = render_prompt(repo, branch, sha, provider, state.attempt)
    if dry_run:
        print(prompt)
        return 0
    push_branch(branch, sha)
    remote = _run(["git", "ls-remote", "origin", f"refs/heads/{branch}"]).split()
    if not remote or remote[0] != sha:
        raise HandoffError(f"origin/{branch} is not at {sha[:12]} after the push")
    print(f"cloud-handoff: pushed {branch} at {sha}", flush=True)
    if provider == "codex":
        run_codex(codex_command(prompt, model), sha, state=state.launching())
        return 0
    with _dispatch_root(repo) as root:
        clone = prepare_clone(repo, branch, sha, root)
        state = state.launching()
        reservation = push_report(sha, state.message())
        try:
            session = create_session(cloud_command(prompt, model, effort), clone)
        except HandoffError:
            progress.failure("Claude launch failed", 0, state)
            raise
    url = f"https://claude.ai/code/{session}"
    print(f"cloud-handoff: session {session} {url}", flush=True)
    print(f"cloud-handoff: wait with: make cloud-handoff ACTION=wait SHA={sha}", flush=True)
    try:
        push_report(sha, state.advance("workspace", url).message(), reservation)
    except HandoffError as exc:
        raise HandoffError(
            f"the cloud session is running at {url}; do not start another one for {sha[:12]}. "
            f"Only its pending report was not pushed, and ACTION=wait works without it: {exc}"
        ) from exc
    return 0


def pr_text(number: str) -> tuple[str, str, str, str]:
    repo = repository_slug(_run(["git", "remote", "get-url", "origin"]))
    data = json.loads(_run(["gh", "pr", "view", number, "--repo", repo, "--json", "title,body,headRefOid,headRefName"]))
    title, body, head, branch = (str(data.get(field) or "") for field in ("title", "body", "headRefOid", "headRefName"))
    return title, body, head, branch


def opened_pr_problem(description: str, sha: str, branch: str) -> str | None:
    match = PR_NUMBER.search(description)
    if match is None:
        return "the success report names no PR number, so its title and body cannot be checked"
    number = match.group("number")
    try:
        title, body, head, head_branch = pr_text(number)
    except (HandoffError, ValueError) as exc:
        return f"cannot read PR #{number} to check its title and body: {exc}"
    if (head, head_branch) != (sha, branch):
        return (
            f"PR #{number} is {head_branch or 'an unknown branch'} at {head[:12] or 'an unknown head'}, "
            f"not the handed-off {branch} at {sha[:12]}"
        )
    line = published_attribution_line(title, body)
    if line is None:
        if without_cloud_proxy_footer(body) != body.replace("\r\n", "\n"):
            print(
                f"cloud-handoff: warning: PR #{number} ends with the footer the Claude cloud proxy appends; "
                "it is exempt (anthropics/claude-code#111636)",
                flush=True,
            )
        return None
    return f"PR #{number} carries a prohibited agent or service attribution (AGENTS.md [COMMIT-IDENTITY-001]): {line}"


def _finish_report(sha: str, oid: str, message: str, started: float, current: progress.Progress | None) -> int:
    state, description = parse_report(message)
    print(message)
    problem = (
        opened_pr_problem(description, sha, _run(["git", "branch", "--show-current"])) if state == "success" else None
    )
    if problem is not None:
        print(f"cloud-handoff: failure: {problem}", flush=True)
    ref = REPORT_REF.format(sha=sha)
    try:
        lease = f"--force-with-lease={ref}:{oid}"
        _run(["git", "push", "--quiet", "--no-verify", lease, "origin", f":{ref}"])
    except HandoffError as exc:
        print(f"cloud-handoff: warning: could not remove report for {sha}: {exc}", file=sys.stderr, flush=True)
    if problem or state != "success":
        progress.failure(
            "PR validation failed" if problem else _redacted(description, NOTE_LIMIT), monotonic() - started, current
        )
        return 1
    return 0


def _progress_update(message: str, sha: str, current: progress.Progress | None) -> progress.Progress | None:
    try:
        update = progress.parse(message, sha)
    except ValueError as exc:
        raise HandoffError(str(exc)) from exc
    if current and update and (current.attempt != update.attempt or current.started != update.started):
        raise HandoffError("the handoff attempt changed during the wait; check the session")
    return update


def wait(sha: str, timeout_minutes: float, interval_seconds: float) -> int:
    if not SHA.fullmatch(sha):
        raise HandoffError(f"SHA must be a full 40-character commit hash, not {sha!r}")
    print(f"cloud-handoff: waiting for the report for {sha}", flush=True)
    budget = min(progress.OVERALL, max(0.0, timeout_minutes * 60))
    started = monotonic()
    deadline = started + (budget or REPORT_READ_SECONDS)
    last_poll = deadline - min(15.0, budget / 4) if budget else started
    seen = ""
    link = ""
    missing_until = None
    next_usage = started
    reset = None
    current = None
    phase_deadline = None
    stall_reason = ""
    read_error = False
    while True:
        now = monotonic()
        final_poll = now >= last_poll
        poll_deadline = deadline if final_poll else min(last_poll, now + REPORT_READ_SECONDS)
        try:
            report = _poll_report(sha, poll_deadline)
            read_error = False
        except HandoffError as exc:
            read_error = True
            print(f"cloud-handoff: report read failed, retrying: {exc}", file=sys.stderr, flush=True)
            missing_until = None
            report = None
        else:
            if report is None and not seen:
                now = monotonic()
                if missing_until is None:
                    missing_until = min(now + MISSING_REPORT_GRACE_SECONDS, deadline)
                if final_poll or now >= missing_until:
                    print(
                        f"cloud-handoff: stalled: no report for {sha}. Check for a wrong commit or a report "
                        "already consumed by another wait. If the initial push failed, check the session link "
                        "and wait again; do not start another session.",
                        flush=True,
                    )
                    progress.failure("report missing", now - started)
                    return STALLED_EXIT
            else:
                missing_until = None
        if report is not None and report[0] != seen:
            seen, message = report
            link = link or next(
                (line.split(":", 1)[1].strip() for line in message.splitlines() if line.startswith("Session:")), ""
            )
            state, description = parse_report(message)
            update = _progress_update(message, sha, current)
            if update is not None:
                current = update
                remaining, stall_reason = current.remaining(progress.timestamp())
                phase_deadline = monotonic() + remaining
            print(f"cloud-handoff: {state}: {description}", flush=True)
            if final_exit(state) is not None:
                return _finish_report(sha, seen, message, started, current)
        now = monotonic()
        if phase_deadline is not None and now >= phase_deadline:
            reason = "progress read failed" if read_error else stall_reason
            print(f"cloud-handoff: stalled: {reason}; check {link or 'the session'} before retrying")
            progress.failure(reason, now - started, current)
            return STALLED_EXIT
        if reset:
            print(
                f"cloud-handoff: local Claude shared usage exhausted; reset expected {reset}. "
                f"No final report confirmed for {sha}. The session may still be running: {link or 'check Claude Code'}. "
                "Keep the pending report and resume ACTION=wait; do not start another session."
            )
            progress.failure("Claude usage exhausted", now - started, current)
            return STALLED_EXIT
        if (
            report
            and not report[1].startswith("pending: Codex ")
            and now >= next_usage
            and last_poll - now > USAGE_TIMEOUT_SECONDS
        ):
            next_usage = now + USAGE_INTERVAL_SECONDS
            reset = _usage_reset()
            if reset:
                continue
            now = monotonic()
        if final_poll or now >= deadline:
            print(
                f"cloud-handoff: stalled: no final report for {sha} within {timeout_minutes:g} minutes; "
                f"open {link or 'the session'}"
            )
            progress.failure("wait timeout", now - started, current)
            return STALLED_EXIT
        wake_at = min(last_poll, missing_until) if missing_until is not None else last_poll
        if phase_deadline is not None:
            wake_at = min(wake_at, phase_deadline)
        sleep(max(0, min(interval_seconds, wake_at - now)))


def _poll_report(sha: str, deadline: float) -> tuple[str, str] | None:
    token = _WAIT_DEADLINE.set(deadline)
    try:
        return read_report(sha)
    finally:
        _WAIT_DEADLINE.reset(token)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Hand a committed branch to a cloud session for preflight and pr-open."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    start_parser = commands.add_parser("start")
    start_parser.add_argument("--dry-run", action="store_true")
    start_parser.add_argument("--provider", choices=(*PROMPT_PARTS, "auto"), default="claude")
    start_parser.add_argument("--model", default="")
    start_parser.add_argument("--effort", choices=EFFORTS, default=None)
    wait_parser = commands.add_parser("wait")
    wait_parser.add_argument("--sha", required=True)
    wait_parser.add_argument("--timeout-minutes", type=float, default=90.0)
    wait_parser.add_argument("--interval-seconds", type=float, default=60.0)
    commands.add_parser("recover").add_argument("--sha", required=True)
    findings_parser = commands.add_parser("findings")
    findings_parser.add_argument("log", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "findings":
            try:
                output = args.log.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                raise HandoffError(f"cannot read {args.log}: {exc.strerror}") from exc
            print("\n".join(review_finding_lines(output)))
            return 0
        if args.command == "recover":
            return recover(args.sha)
        if args.command == "start":
            return start(args.dry_run, args.model, args.effort or "", args.provider)
        return wait(args.sha, args.timeout_minutes, args.interval_seconds)
    except HandoffError as exc:
        print(f"cloud-handoff: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
