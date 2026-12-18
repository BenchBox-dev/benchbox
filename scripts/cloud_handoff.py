#!/usr/bin/env python3

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import secrets
import select
import shutil
import struct
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from string import Template

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cloud_codex
import cloud_usage
from pr_open_rest import published_attribution_line, without_cloud_proxy_footer

REPORT_REF = "refs/heads/cloud-handoff/{sha}"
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
CREATE_TIMEOUT_SECONDS = 180.0
EFFORTS = ("low", "medium", "high", "xhigh", "max")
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
    proc = subprocess.run(
        list(cmd), cwd=cwd, input=stdin, capture_output=True, encoding="utf-8", errors="replace", check=False
    )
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


def render_prompt(repo: str, branch: str, sha: str, *, codex: bool = False) -> str:
    if codex:
        completion = (
            "Verify origin matches the target before fetching. Stop on any mismatch. "
            "Do not push a report branch. Return the report to the caller instead."
        )
        body_failure = "return the publication failure status and explain the body mismatch in a note"
    else:
        signal = PROMPT.with_name("cloud_handoff_claude.txt").read_text(encoding="utf-8")
        completion = Template(signal.rstrip()).substitute(sha=sha)
        body_failure = "publish `failure: PR body does not match the written body file`"
    return Template(PROMPT.read_text(encoding="utf-8")).substitute(
        repo=repo, branch=branch, sha=sha, completion=completion, body_failure=body_failure
    )


def session_id(output: str) -> str | None:
    match = SESSION.search(ANSI.sub("", output).replace("\r", "\n"))
    return match.group("id") if match else None


def trust_prompt_shown(output: str) -> bool:
    return TRUST_PROMPT in re.sub(r"\s+", "", ANSI.sub("", output))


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
    ref = REPORT_REF.format(sha=sha)
    tree = _run(["git", "hash-object", "-t", "tree", "--stdin"], stdin="")
    commit = _run(["git", "commit-tree", tree, "-m", message])
    _run(["git", "push", "--quiet", f"--force-with-lease={ref}:{previous}", "origin", f"{commit}:{ref}"])
    return commit


def read_report(sha: str) -> tuple[str, str] | None:
    ref = REPORT_REF.format(sha=sha)
    listed = _run(["git", "ls-remote", "origin", ref]).split()
    if not listed:
        return None
    _run(["git", "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "origin", ref])
    return listed[0], _run(["git", "log", "-1", "--format=%B", listed[0]])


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


def cloud_command(prompt: str, model: str = "", effort: str = "") -> list[str]:
    command = ["claude", "--cloud", prompt]
    if model:
        command += ["--model", model]
    if effort:
        command += ["--effort", effort]
    return command


def create_session(command: Sequence[str], cwd: Path, timeout: float = CREATE_TIMEOUT_SECONDS) -> str:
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


def _codex_dispatch(args: list[str], prompt: str, branch: str, sha: str, previous: str = "", thread: str = "") -> int:
    marker = f"pending: codex {branch} {sha}"
    attempt = previous or push_report(sha, f"{marker}\nAttempt: {secrets.token_hex(16)}")
    current = attempt

    def started(session: str) -> None:
        nonlocal current
        if thread and session != thread:
            raise HandoffError("resumed thread does not match the pending handoff")
        if not thread:
            current = push_report(sha, f"{marker}\nSession: {session}", attempt)
        print(f"cloud-handoff: Codex session {session}", flush=True)

    prompt += (
        f"\nReturn plain text only. First line: {attempt} {sha} followed by one of "
        "'success: PR #<number> opened', 'failure: preflight', 'failure: review', "
        "'failure: publication', 'error: environment'. Success requires matching HEAD, full history, "
        "gateway, receipt, review and PR. Include the sanitized report on following lines."
    )
    try:
        answer = cloud_codex.run(args, prompt, Path.cwd(), started)
    except (ValueError, TimeoutError, OSError) as exc:
        raise HandoffError(
            "Codex outcome unknown; check the PR and resume the pending report, do not redispatch"
        ) from exc
    first, _, details = answer.partition("\n")
    prefix = f"{attempt} {sha} "
    if not first.startswith(prefix) or not re.fullmatch(
        r"success: PR #[1-9]\d* opened|failure: (?:preflight|review|publication)|error: environment",
        first[len(prefix) :],
    ):
        raise HandoffError("unverified Codex result; reconcile the pending report before retrying")
    result = first[len(prefix) :]
    if thread and result == "error: environment":
        raise HandoffError("recovery unavailable; keep the pending report and reconcile the original session")
    if result.startswith("success:"):
        problem = opened_pr_problem(result, sha, branch)
        if problem:
            raise HandoffError(problem)
    findings = [
        _redacted(line, NOTE_LIMIT)
        for line in details.splitlines()
        if line.startswith("note: ") or re.match(r"^\S+ (Critical|High|Medium|Low|Info) ", line)
    ]
    report = "\n".join([result, "", *findings, f"Codex: {branch} {sha}"])
    push_report(sha, report, current)
    for finding in findings:
        print(finding)
    print(f"cloud-handoff: wait with: make cloud-handoff ACTION=wait SHA={sha}")
    return final_exit(parse_report(result)[0]) or 0


def _resume(sha: str) -> int:
    if os.environ.get("BENCHBOX_CLOUD_PILOT") != "1":
        raise HandoffError("resume requires an authorized cloud pilot")
    branch = _run(["git", "branch", "--show-current"])
    check_publishable(branch, _run(["git", "status", "--porcelain"]))
    if not SHA.fullmatch(sha) or sha != _run(["git", "rev-parse", "HEAD"]):
        raise HandoffError("resume requires the original head")
    report = read_report(sha)
    if not report or remote_head(f"refs/heads/{branch}") != sha:
        raise HandoffError("missing handoff or changed remote head")
    prefix = f"pending: codex {branch} {sha}\nSession: "
    thread = report[1].removeprefix(prefix)
    if not report[1].startswith(prefix) or not cloud_codex.THREAD.fullmatch(thread):
        raise HandoffError("no matching pending Codex thread; check the existing PR and report")
    cloud_codex.check_cli(resume=True)
    prs = _run(["gh", "pr", "list", "--head", branch, "--state", "all", "--json", "number,headRefOid,state"])
    prompt = (
        f"Recover the prior report for {branch} at {sha}. PR metadata: {prs}. "
        "Read only. Do not modify files, publish, rerun or create a PR. "
        "Use only verified prior evidence. If the workspace or proof is unavailable return error: environment."
    )
    return _codex_dispatch(cloud_codex.command("", "", thread), prompt, branch, sha, report[0], thread)


def start(dry_run: bool, model: str = "", effort: str = "", provider: str = "claude") -> int:
    branch = _run(["git", "branch", "--show-current"])
    check_publishable(branch, _run(["git", "status", "--porcelain"]))
    repo = repository_slug(_run(["git", "remote", "get-url", "origin"]))
    sha = _run(["git", "rev-parse", "HEAD"])
    if provider not in ("auto", "claude", "codex"):
        raise HandoffError("unknown provider")
    if provider != "claude" and not dry_run and os.environ.get("BENCHBOX_CLOUD_PILOT") != "1":
        raise HandoffError("Codex and auto routing require an authorized cloud pilot")
    if provider == "auto":
        provider = asyncio.run(cloud_usage.automatic_provider())
        print(f"cloud-handoff: selected {provider} by subscription capacity")
    prompt = render_prompt(repo, branch, sha, codex=provider == "codex")
    args = []
    if provider == "codex":
        args = cloud_codex.command(model, effort)
        if not dry_run:
            cloud_codex.check_cli()
    if dry_run:
        print(prompt)
        return 0
    if remote_head(REPORT_REF.format(sha=sha)):
        raise HandoffError("existing handoff for this commit; wait or reconcile it before starting another")
    push_branch(branch, sha)
    remote = _run(["git", "ls-remote", "origin", f"refs/heads/{branch}"]).split()
    if not remote or remote[0] != sha:
        raise HandoffError(f"origin/{branch} is not at {sha[:12]} after the push")
    print(f"cloud-handoff: pushed {branch} at {sha}")
    if provider == "codex":
        return _codex_dispatch(args, prompt, branch, sha)
    if shutil.which("claude") is None:
        raise HandoffError("the claude CLI is not on PATH")
    clone = prepare_clone(repo, branch, sha, Path(os.environ.get(CLONE_ROOT_ENV) or DEFAULT_CLONE_ROOT))
    reservation = push_report(sha, f"pending: starting Claude\nAttempt: {secrets.token_hex(16)}")
    session = create_session(cloud_command(prompt, model, effort), clone)
    url = f"https://claude.ai/code/{session}"
    print(f"cloud-handoff: session {session} {url}")
    try:
        push_report(sha, f"pending: cloud session started\n\nSession: {url}", reservation)
    except HandoffError:
        if remote_head(REPORT_REF.format(sha=sha)) in (None, reservation):
            raise
    print(f"cloud-handoff: wait with: make cloud-handoff ACTION=wait SHA={sha}")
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


def wait(sha: str, timeout_minutes: float, interval_seconds: float) -> int:
    if not SHA.fullmatch(sha):
        raise HandoffError(f"SHA must be a full 40-character commit hash, not {sha!r}")
    deadline = time.monotonic() + timeout_minutes * 60
    seen = ""
    link = ""
    while True:
        try:
            report = read_report(sha)
        except HandoffError as exc:
            print(f"cloud-handoff: report read failed, retrying: {exc}", file=sys.stderr, flush=True)
            report = None
        if report is not None and report[0] != seen:
            seen, message = report
            link = link or next(
                (line.split(":", 1)[1].strip() for line in message.splitlines() if line.startswith("Session:")), ""
            )
            state, description = parse_report(message)
            print(f"cloud-handoff: {state}: {description}", flush=True)
            code = final_exit(state)
            if code is not None:
                if "\nCodex: " in message:
                    branch = _run(["git", "branch", "--show-current"])
                    if not message.endswith(f"\nCodex: {branch} {sha}") or remote_head(f"refs/heads/{branch}") != sha:
                        raise HandoffError("stale Codex report or wrong branch")
                print(message)
                problem = (
                    opened_pr_problem(description, sha, _run(["git", "branch", "--show-current"]))
                    if state == "success"
                    else None
                )
                if problem is not None:
                    print(f"cloud-handoff: failure: {problem}", flush=True)
                    code = 1
                ref = REPORT_REF.format(sha=sha)
                _run(["git", "push", "--quiet", f"--force-with-lease={ref}:{seen}", "origin", "--delete", ref])
                return code
        if time.monotonic() >= deadline:
            print(
                f"cloud-handoff: stalled: no final report after {timeout_minutes:g} minutes; open {link or 'the session'}"
            )
            return STALLED_EXIT
        time.sleep(interval_seconds)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Hand a committed branch to a cloud session for preflight and pr-open."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    start_parser = commands.add_parser("start")
    start_parser.add_argument("--provider", choices=("claude", "codex", "auto"), default="claude")
    commands.add_parser("resume").add_argument("--sha", required=True)
    start_parser.add_argument("--dry-run", action="store_true")
    start_parser.add_argument("--model", default="")
    start_parser.add_argument("--effort", choices=EFFORTS, default=None)
    wait_parser = commands.add_parser("wait")
    wait_parser.add_argument("--sha", required=True)
    wait_parser.add_argument("--timeout-minutes", type=float, default=90.0)
    wait_parser.add_argument("--interval-seconds", type=float, default=60.0)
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
        if args.command == "start":
            return start(args.dry_run, args.model, args.effort or "", args.provider)
        if args.command == "resume":
            return _resume(args.sha)
        return wait(args.sha, args.timeout_minutes, args.interval_seconds)
    except (HandoffError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
        print(f"cloud-handoff: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
