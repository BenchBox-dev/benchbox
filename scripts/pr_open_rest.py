#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pr_base

BASE_BRANCH = "develop"
BASE_REF = f"origin/{BASE_BRANCH}"
REPOSITORY_PATTERN = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
RECORD_SEPARATOR = "\x1e"
FIELD_SEPARATOR = "\x1f"
INTEGRATION_BRANCHES = frozenset({"develop", "published-results"})
MAX_STACK_DEPTH = 3
RECORD_MARKER = re.compile(r"<!-- (?:review|oracle)-local-record: v1 [A-Za-z0-9_-]+ -->")
UNAVAILABLE_MARKER = re.compile(r"Local review: unavailable \(.*\); the hosted review decides")
RECEIPT_BEGIN = re.compile(r"<!-- preflight-receipt: v1 begin tree=[0-9a-f]+ -->")
RECEIPT_END = "<!-- preflight-receipt: v1 end -->"
RECEIPT_BLOCK = re.compile(RECEIPT_BEGIN.pattern + r".*?" + re.escape(RECEIPT_END) + r"\n?", re.DOTALL)
AGENT_NAMES = r"(?:claude|anthropic|openai|codex|chatgpt|gemini|antigravity|copilot|cursor|aider|windsurf|omp)"
PROHIBITED_ATTRIBUTION = re.compile(
    r"^[ \t>*_-]*(?:<\w+>)?[ \t*_]*(?:🤖[ \t]*)?generated[ \t]+(?:by|with)[ \t]+[\[_*`< \t]*"
    + AGENT_NAMES
    + r"(?![A-Za-z0-9])"
    r"|^[ \t>*-]*co-authored-by:(?:.*noreply@(?:anthropic|openai)\.com|.*\[bot\]|[^<\n]*(?<![A-Za-z0-9])"
    + AGENT_NAMES
    + r"(?![A-Za-z0-9])[^<\n]*<)"
    r"|claude\.ai/code",
    re.IGNORECASE | re.MULTILINE,
)


def prohibited_attribution_line(*texts: str | None) -> str | None:
    for text in texts:
        match = PROHIBITED_ATTRIBUTION.search(text or "")
        if text and match is not None:
            start = text.rfind("\n", 0, match.start()) + 1
            end = text.find("\n", match.start())
            return text[start : None if end == -1 else end].strip()
    return None


def _reject_prohibited_attribution(*texts: str | None) -> None:
    if prohibited_attribution_line(*texts) is not None:
        raise PrOpenError(
            "PR title or body contains a prohibited agent or service attribution "
            "(see AGENTS.md [COMMIT-IDENTITY-001]); remove it before opening"
        )


Runner = Callable[[list[str]], tuple[int, str]]


class PrOpenError(Exception):
    pass


@dataclass(frozen=True)
class Commit:
    subject: str
    body: str


@dataclass(frozen=True)
class PublishedPr:
    status: str
    number: int
    url: str


def live_run(cmd: list[str]) -> tuple[int, str]:
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return proc.returncode, proc.stdout if proc.returncode == 0 else (proc.stderr or proc.stdout)


def _check(run: Runner, cmd: list[str], what: str) -> str:
    code, out = run(cmd)
    if code != 0:
        raise PrOpenError(f"{what} failed: {out.strip()}")
    return out


def _json(out: str, what: str) -> object:
    try:
        return json.loads(out)
    except json.JSONDecodeError as exc:
        raise PrOpenError(f"unreadable {what} response: {exc}") from exc


def branch_commits(run: Runner, base_ref: str = BASE_REF) -> list[Commit]:
    fmt = f"%s{FIELD_SEPARATOR}%b{RECORD_SEPARATOR}"
    out = _check(run, ["git", "log", "--reverse", f"--format={fmt}", f"{base_ref}..HEAD"], "git log")
    commits = []
    for record in out.split(RECORD_SEPARATOR):
        record = record.lstrip("\n")
        if not record:
            continue
        subject, _, body = record.partition(FIELD_SEPARATOR)
        commits.append(Commit(subject.strip(), body.strip()))
    return commits


def default_title(commits: Sequence[Commit], base_ref: str = BASE_REF) -> str:
    if not commits or not commits[0].subject:
        raise PrOpenError(f"no commits ahead of {base_ref}; nothing to open a PR for")
    return commits[0].subject


def default_body(commits: Sequence[Commit]) -> str:
    if len(commits) == 1:
        return commits[0].body
    return "\n".join(f"- {commit.subject}" for commit in commits)


def find_open_pr(
    run: Runner, repo: str, head_owner: str, branch: str, base: str | None = BASE_BRANCH
) -> dict[str, object] | None:
    cmd = ["gh", "api", "--method", "GET", f"repos/{repo}/pulls", "-f", f"head={head_owner}:{branch}"]
    if base is not None:
        cmd += ["-f", f"base={base}"]
    cmd += ["-f", "state=open", "-f", "per_page=100"]
    pulls = _json(_check(run, cmd, "open PR lookup"), "open PR lookup")
    if not isinstance(pulls, list):
        raise PrOpenError("unreadable open PR lookup response: expected a list")
    for pull in pulls:
        if not isinstance(pull, dict):
            raise PrOpenError("unreadable open PR lookup response: expected PR objects")
        head = pull.get("head") or {}
        owner = ((head.get("repo") or {}).get("owner") or {}).get("login") or (head.get("user") or {}).get("login")
        if str(owner).lower() == head_owner.lower() and head.get("ref") == branch:
            return pull
    return None


def verify_parent(run: Runner, repo: str, branch: str, parent: str, base_branch: str = BASE_BRANCH) -> None:
    if parent == branch:
        raise PrOpenError(f"--parent {parent} is the branch being opened")
    if parent in INTEGRATION_BRANCHES or pr_base.LINE.fullmatch(parent):
        raise PrOpenError(f"--parent {parent} is an integration branch; omit PARENT to target it")
    roots = INTEGRATION_BRANCHES if base_branch == BASE_BRANCH else frozenset({base_branch})
    repo_owner = repo.split("/", 1)[0]
    depth = 1
    level = parent
    seen = {parent, branch}
    while True:
        pull = find_open_pr(run, repo, repo_owner, level, None)
        if pull is None:
            raise PrOpenError(f"stack parent {level} is not an open pull request branch of {repo}")
        base = str((pull.get("base") or {}).get("ref") or "")
        if not base:
            raise PrOpenError(f"unreadable open PR lookup response: no base for {level}")
        if base in roots:
            break
        if base in seen:
            raise PrOpenError(f"stack parent {parent} has a cyclic base chain")
        seen.add(base)
        depth += 1
        level = base
    if depth + 1 > MAX_STACK_DEPTH:
        raise PrOpenError(
            f"stack parent {parent} is already level {depth}; a stack is at most {MAX_STACK_DEPTH} PRs deep "
            "(use independent PRs or a feature batch instead)"
        )


def _pr_from(response: object, status: str) -> PublishedPr:
    if not isinstance(response, dict) or "number" not in response or "html_url" not in response:
        raise PrOpenError(f"unreadable {status} PR response: missing number or html_url")
    return PublishedPr(status, int(response["number"]), str(response["html_url"]))


def unavailable_marker(cause: str) -> str:
    return f"Local review: unavailable ({' '.join(cause.split())[:200]}); the hosted review decides"


def _without_markers(body: str) -> list[str]:
    return [
        line
        for line in body.replace("\r\n", "\n").split("\n")
        if not RECORD_MARKER.fullmatch(line.strip()) and not UNAVAILABLE_MARKER.fullmatch(line.strip())
    ]


def with_record(body: str, marker: str) -> str:
    return "\n".join(_without_markers(body)).rstrip() + f"\n\n{marker}\n"


def with_unavailable(body: str, cause: str) -> str:
    return "\n".join(_without_markers(body)).rstrip() + f"\n\n{unavailable_marker(cause)}\n"


def with_receipt(body: str, block: str) -> str:
    kept: list[str] = []
    markers: list[str] = []
    for line in RECEIPT_BLOCK.sub("", body.replace("\r\n", "\n")).split("\n"):
        is_marker = RECORD_MARKER.fullmatch(line.strip()) or UNAVAILABLE_MARKER.fullmatch(line.strip())
        (markers if is_marker else kept).append(line)
    stamped = "\n".join(kept).rstrip() + f"\n\n{block.strip()}\n"
    return stamped + "".join(f"\n{marker}\n" for marker in markers)


def _stamp(text: str, record: str, unavailable: str, clear: bool = False, receipt: str = "") -> str | None:
    stamped = with_receipt(text, receipt) if receipt else None
    current = text if stamped is None else stamped
    if unavailable:
        return with_unavailable(current, unavailable)
    if record:
        return with_record(current, record)
    if clear and any(UNAVAILABLE_MARKER.fullmatch(line.strip()) for line in current.replace("\r\n", "\n").split("\n")):
        return "\n".join(_without_markers(current)).rstrip() + "\n"
    return stamped


def publish(
    repo: str,
    head_owner: str,
    branch: str,
    head_spec: str,
    title: str | None,
    body_file: Path | None,
    run: Runner = live_run,
    draft: bool = False,
    parent: str | None = None,
    record: str = "",
    unavailable: str = "",
    receipt: str = "",
    base_branch: str = BASE_BRANCH,
) -> PublishedPr:
    base = parent or base_branch
    if parent:
        verify_parent(run, repo, branch, parent, base_branch)
    existing = find_open_pr(run, repo, head_owner, branch, base)
    if existing is not None:
        pr = _pr_from(existing, "reused")
        _reject_prohibited_attribution(title)
        fields = []
        if title and title.strip() != str(existing.get("title") or "").strip():
            fields += ["-f", f"title={title}"]
        stamped = _stamp(
            body_file.read_text(encoding="utf-8") if body_file is not None else str(existing.get("body") or ""),
            record,
            unavailable,
            clear=body_file is None,
            receipt=receipt,
        )
        if stamped is not None:
            _reject_prohibited_attribution(stamped)
            if stamped.rstrip() != str(existing.get("body") or "").replace("\r\n", "\n").rstrip():
                fields += ["-f", f"body={stamped}"]
        elif body_file is not None:
            body = body_file.read_text(encoding="utf-8")
            _reject_prohibited_attribution(body)
            current_body = str(existing.get("body") or "")
            if body.replace("\r\n", "\n").rstrip() != current_body.replace("\r\n", "\n").rstrip():
                fields += ["-F", f"body=@{body_file}"]
        if fields:
            cmd = ["gh", "api", "--method", "PATCH", f"repos/{repo}/pulls/{pr.number}"]
            _check(run, cmd + fields, "PR text update")
        return pr
    base_ref = f"origin/{base}"
    commits = branch_commits(run, base_ref)
    resolved_title = title or default_title(commits, base_ref)
    cmd = ["gh", "api", "--method", "POST", f"repos/{repo}/pulls"]
    cmd += ["-f", f"title={resolved_title}", "-f", f"head={head_spec}", "-f", f"base={base}"]
    text = body_file.read_text(encoding="utf-8") if body_file is not None else default_body(commits)
    _reject_prohibited_attribution(resolved_title, text)
    if record or unavailable or receipt:
        cmd += ["-f", f"body={_stamp(text, record, unavailable, receipt=receipt)}"]
    elif body_file is not None:
        cmd += ["-F", f"body=@{body_file}"]
    else:
        cmd += ["-f", f"body={text}"]
    if draft:
        cmd += ["-F", "draft=true"]
    return _pr_from(_json(_check(run, cmd, "PR create"), "PR create"), "created")


def main(argv: Sequence[str] | None = None, run: Runner = live_run) -> int:
    parser = argparse.ArgumentParser(description="Find, create, or update the develop PR for a branch over REST.")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--head-owner", required=True)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--head-spec", required=True)
    parser.add_argument("--title", default="")
    parser.add_argument("--body-file", default="")
    parser.add_argument("--record-file", default="")
    parser.add_argument("--local-review-unavailable", default="")
    parser.add_argument("--receipt-file", default="")
    parser.add_argument("--draft", action="store_true")
    parser.add_argument("--parent", default="")
    parser.add_argument("--verify-parent", action="store_true")
    parser.add_argument("--base", default="", help="base branch: develop (default) or a release/X.Y.x line")
    args = parser.parse_args(argv)
    if not re.fullmatch(REPOSITORY_PATTERN, args.repo):
        print(f"pr-open: --repo must be owner/name, got {args.repo!r}", file=sys.stderr)
        return 2
    body_file = Path(args.body_file) if args.body_file else None
    if body_file is not None and not body_file.is_file():
        print(f"PR_BODY_FILE does not exist: {body_file}", file=sys.stderr)
        return 1
    record = ""
    if args.record_file:
        try:
            record = Path(args.record_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            print(f"pr-open: the findings record file cannot be read: {exc}", file=sys.stderr)
            return 1
        if record and not RECORD_MARKER.fullmatch(record):
            print("pr-open: the findings record file does not hold one record marker", file=sys.stderr)
            return 1
    receipt = ""
    if args.receipt_file:
        try:
            receipt = Path(args.receipt_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            print(f"pr-open: the preflight receipt summary cannot be read: {exc}", file=sys.stderr)
            return 1
        if not RECEIPT_BLOCK.fullmatch(receipt + "\n") or receipt.count(RECEIPT_END) != 1:
            print("pr-open: the preflight receipt summary is not one receipt block", file=sys.stderr)
            return 1
    try:
        base_branch = pr_base.validate(args.base)
        if args.verify_parent:
            verify_parent(run, args.repo, args.branch, args.parent, base_branch)
            return 0
        pr = publish(
            args.repo,
            args.head_owner,
            args.branch,
            args.head_spec,
            args.title or None,
            body_file,
            run,
            args.draft or bool(args.parent) or bool(args.local_review_unavailable),
            args.parent or None,
            record,
            args.local_review_unavailable,
            receipt,
            base_branch,
        )
    except (PrOpenError, ValueError, OSError) as exc:
        print(f"pr-open: {exc}", file=sys.stderr)
        return 1
    print(f"{pr.status} {pr.number} {pr.url}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
