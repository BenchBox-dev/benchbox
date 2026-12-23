#!/usr/bin/env python3
from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import quote

REPO_ROOT = Path(__file__).resolve().parents[2]
POLICY_PATH = ".github/review.yml"
THESEUS_MODULES = ("review_check", "adjudication", "edits", "protocol", "policy", "_vendor.yaml")

HISTORICAL_VERDICT_HEADINGS = "review-verdict|oracle-verdict|oracle-review-shadow"
REVIEW_VERDICT_LINE = re.compile(
    rf"### (?:{HISTORICAL_VERDICT_HEADINGS}): (?P<state>[a-z]+) for `(?P<sha>[0-9a-f]{{40}})`"
)
MANIFEST_PATH = ".github/soundness-paths.txt"
PREDICATE_PATH = "_project/scripts/soundness_paths.py"
GOVERNANCE_PATHS = frozenset(
    {
        MANIFEST_PATH,
        PREDICATE_PATH,
        "_project/scripts/soundness_merge_digest.py",
        ".github/workflows/soundness-merge-digest.yml",
    }
)
PREDICATE_DRIVER = (
    "import json, sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); import soundness_paths as sp; "
    "judge = sp.Matcher(sp.load_rules(Path(sys.argv[2]))).is_soundness_path if hasattr(sp, 'Matcher') "
    "else sp.is_soundness_path; "
    "print(json.dumps([p for p in json.load(sys.stdin) if judge(p)]))"
)
DEFAULT_REPO = "BenchBox-dev/benchbox"
BASE_BRANCH = "develop"
LINE_STATE_LABEL = "soundness-merge-digest-line"
STATE_LABEL = "soundness-merge-digest"
RELEASE_LINE_PATTERN = re.compile(r"release/[A-Za-z0-9][A-Za-z0-9._-]*")
BRANCH_MARKER = "<!-- soundness-digest-branch: {branch} -->"
GAP_LABEL = "soundness-review-gap"
CHECKPOINT_PATTERN = re.compile(r"<!-- soundness-digest-checkpoint: ([0-9a-f]{40}) -->")
GAP_MARKER = re.compile(r"<!-- soundness-gap:([0-9a-f]{40}) -->")
MIN_GAP_ABBREVIATION = 7
GAP_NAMING = re.compile(rf"\bcloses\s+soundness\s+gap\s+([0-9a-f]{{{MIN_GAP_ABBREVIATION},40}})\b", re.IGNORECASE)
GAP_CONFIRMATION_LINE = re.compile(r"Soundness gap ([0-9a-f]{40}): addressed[ \t\r]*", re.IGNORECASE)
GAP_CONFIRMATION_TEXT = re.compile(r"soundness\s+gap\s+[0-9a-f]{40}\s*:\s*addressed", re.IGNORECASE)
LINE_MARKERS = r"(?:(?:[-*+]|\d+[.)]|>)[ \t]*)*"
FENCE_LIKE = re.compile(rf"[ \t]*{LINE_MARKERS}(?:`{{3,}}|~{{3,}})")
FENCE_OPEN = re.compile(r" {0,3}(`{3,}|~{3,})")
PRE_LINE = re.compile(r" {0,3}<pre\b", re.IGNORECASE)
FENCE_CLOSE = re.compile(r" {0,3}(`{3,}|~{3,})[ \t\r]*")
PRE_OPEN = re.compile(r"<pre\b", re.IGNORECASE)
PRE_CLOSE = re.compile(r"</pre>", re.IGNORECASE)
GAP_BRANCH_MARKER = re.compile(r"<!-- soundness-gap-branch: (\S+) -->")
GAP_MERGED_TO = re.compile(r"merged to (\S+)\.\n")
GAP_REASON = re.compile(r"Why it is listed: ([^\n]*)\.\n")
REASON_NO_REVIEW = "no completed review after the last content commit"
SEVERITY_WORDS = "Critical|High|Medium|Low"
SEVERITY_MARK = "[\U0001f534\U0001f7e0\U0001f7e1\U0001f535\u26aa]\ufe0f?"
FINDING_SEVERITY = re.compile(rf"\*\*({SEVERITY_WORDS})\*\*: ")
MARKED_FINDING_SEVERITY = re.compile(rf"{SEVERITY_MARK}\s+\*\*({SEVERITY_WORDS})\*\*\s+\u00b7\s+D[1-9][0-9]{{0,3}}\b")
VERDICT_MARKER = re.compile(r"<!-- review-verdict: v2 (?P<state>[a-z]+) (?P<sha>[0-9a-f]{40}) -->")
VERDICT_MARKER_OPEN = re.compile(r"<\s*!\s*-\s*-\s*review-verdict")
DECISION_LABELS = {
    "SHIP": "SHIP",
    "SHIP_WITH_FIXES": "SHIP WITH FIXES",
    "DO_NOT_SHIP": "DO NOT SHIP",
    "REFUSED": "REFUSED",
}
API_RETRY_DELAYS = (2.0, 6.0)
UNCLASSIFIABLE_FINDING = "unclassifiable"
OVERRIDDEN_SEVERITIES = frozenset({"Critical", "High"})
CLASS_OVERRIDE = "override of a review High finding"
CLASS_DEFERRED = "deferred finding"
CLASS_NO_SIGNAL = "no review signal"
CONNECTOR_LOGINS = frozenset({"chatgpt-codex-connector", "chatgpt-codex-connector[bot]"})
CONNECTOR_CUTOFF = "2026-10-09T00:16:30Z"
THREAD_PAGE = 100
PULL_LIST_PAGE = 100
MAX_COMMITS_PER_RUN = 30
MAX_PULL_COMMITS = 250
PULL_EVENTS = frozenset({"pull_request", "pull_request_target"})
ARMING_EVENTS = frozenset({"auto_merge_enabled", "auto_squash_enabled", "auto_rebase_enabled", "added_to_merge_queue"})
TRUNK_WORKFLOW = "trunk.yml"
TRUNK_RUN_PAGES = 10
RED_CONCLUSIONS = frozenset({"failure", "timed_out"})
OWNER_INSTRUCTION = "Owner instruction"
OPEN_DEFECT_SECTIONS = frozenset(
    {
        "Still open",
        "Still open from earlier reviews",
        "Defects on diff lines",
        "Defects outside the diff",
        "Defects without a review thread",
        "Defects already open as review threads, not posted again",
    }
)
KNOWN_CLOSED_SECTIONS = frozenset(
    {"Result withheld: the run's artifacts failed validation", "Result withheld", "Reviewers not available"}
)
SECTION_HEADING = re.compile(r"^\*\*(.+?)\*\*$")
DEFECT_BULLET = re.compile(rf"^[-*]\s+(?:{SEVERITY_MARK}\s+)?\*\*({SEVERITY_WORDS})\*\*")
MARKED_DEFECT_BULLET = re.compile(
    rf"^[-*]\s+{SEVERITY_MARK}\s+\*\*({SEVERITY_WORDS})\*\*\s+\u00b7\s+D[1-9][0-9]{{0,3}}\b"
)
DEFECT_SUMMARY = re.compile(
    rf"<details>\s*<summary>\s*{SEVERITY_MARK}\s+<b>({SEVERITY_WORDS})</b>\s+\u00b7\s+D[1-9][0-9]{{0,3}}\b"
)
DECISION_LINE = re.compile(r"(?m)^Decision: \*\*(.+?)\*\*")
WITHDRAWN_HEADING = re.compile(r"^\s*(?:\*\*)?Withdrawn as never defects:(?:\*\*)?\s*(.*)$")
WITHDRAWN_INLINE = re.compile(r"withdrawn as never defects:\s*((?:\*\*D\d+\*\*(?:,\s*)?)+)", re.IGNORECASE)
WITHDRAWN_ITEM = re.compile(r"^\s*[-*]\s+(.+?)\s*$")
DETAILS_BLOCK = re.compile(r"<details>.*?</details>", re.DOTALL)
SEVERITY_ORDER = {"Critical": 0, "High": 1, "Medium": 2, "Low": 3}


class ReadError(RuntimeError):
    pass


@dataclass(frozen=True)
class Engine:
    review_check: ModuleType
    adjudication: ModuleType
    edits: ModuleType
    protocol: ModuleType
    bot_login: str
    attesters: frozenset[str]


_ENGINE: Engine | None = None
_BRANCH: str = BASE_BRANCH


def set_branch(branch: str) -> None:
    global _BRANCH
    if branch != BASE_BRANCH and RELEASE_LINE_PATTERN.fullmatch(branch) is None:
        raise ReadError(f"{branch!r} is not develop or a release/X.Y.x line; the digest audits only those branches")
    _BRANCH = branch


def state_label() -> str:
    return STATE_LABEL if _BRANCH == BASE_BRANCH else LINE_STATE_LABEL


def branch_header() -> str:
    return "" if _BRANCH == BASE_BRANCH else BRANCH_MARKER.format(branch=_BRANCH) + "\n"


def engine() -> Engine:
    if _ENGINE is None:
        raise ReadError("the verified Theseus install has not been loaded")
    return _ENGINE


def load_engine(root: Path, ref: str) -> Engine:
    scripts = str(root / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import theseus_cli

    try:
        site = theseus_cli.site_directory(root, ref).resolve()
    except theseus_cli.TheseusError as exc:
        raise ReadError(str(exc)) from exc
    if str(site) not in sys.path:
        sys.path.insert(0, str(site))
    sys.dont_write_bytecode = True
    try:
        package = importlib.import_module("theseus_reviewer")
        modules = {name: importlib.import_module(f"theseus_reviewer.{name}") for name in THESEUS_MODULES}
    except ImportError as exc:
        raise ReadError(f"the verified Theseus install at {site} cannot be imported: {exc}") from exc
    if not Path(package.__file__ or "").resolve().is_relative_to(site):
        raise ReadError(f"theseus_reviewer was imported from outside the verified install at {site}")
    policy_text = run(["git", "show", f"{ref}:{POLICY_PATH}"], cwd=root)
    try:
        binding = modules["policy"].parse_policy(modules["_vendor.yaml"].safe_load(policy_text)).binding()
    except (ValueError, KeyError, TypeError) as exc:
        raise ReadError(f"{POLICY_PATH} at {ref} is not a valid Theseus policy: {exc}") from exc
    return Engine(
        modules["review_check"],
        modules["adjudication"],
        modules["edits"],
        modules["protocol"],
        binding.bot_login,
        binding.attesters,
    )


@dataclass(frozen=True)
class Review:
    login: str
    commit_sha: str
    submitted_at: str
    state: str
    user_type: str = ""
    body: str = ""
    node_id: str = ""
    unverifiable: str = ""


@dataclass(frozen=True)
class Reaction:
    login: str
    content: str
    created_at: str


@dataclass(frozen=True)
class Comment:
    login: str
    body: str
    created_at: str
    user_type: str = ""
    updated_at: str | None = None


@dataclass(frozen=True)
class Thread:
    resolved: bool
    started_by: str
    first_comment_sha: str
    severity: str = ""
    unverifiable: str = ""
    defect: tuple[int, str] | None = None
    unclassifiable: bool = False


@dataclass(frozen=True)
class PullCommit:
    sha: str
    arrived_at: str
    is_refresh: bool
    committed_at: str = ""


@dataclass(frozen=True)
class PullEvidence:
    number: int
    author: str
    merged_at: str
    commits: tuple[PullCommit, ...]
    reviews: tuple[Review, ...] = ()
    reactions: tuple[Reaction, ...] = ()
    comments: tuple[Comment, ...] = ()
    threads: tuple[Thread, ...] = ()
    base_changed_at: str = ""
    armed_at: tuple[str, ...] = ()

    @property
    def unverifiable(self) -> tuple[str, ...]:
        return tuple(
            [
                f"review on `{review.commit_sha[:9]}`: {review.unverifiable}"
                for review in self.reviews
                if review.unverifiable
            ]
            + [f"review thread: {thread.unverifiable}" for thread in self.threads if thread.unverifiable]
        )

    @property
    def content_cutoff(self) -> str:
        content = [c for c in self.commits if not c.is_refresh]
        return content[-1].arrived_at if content else ""

    @property
    def content_shas(self) -> frozenset[str]:
        last = max((i for i, c in enumerate(self.commits) if not c.is_refresh), default=0)
        return frozenset(c.sha for c in self.commits[last:])


@dataclass(frozen=True)
class Entry:
    sha: str
    subject: str
    files: tuple[str, ...]
    pull: PullEvidence | None
    signals: tuple[str, ...]
    unreviewed_threads: int

    @property
    def needs_attention(self) -> bool:
        return self.pull is None or not self.signals or self.unreviewed_threads > 0

    @property
    def reason_classes(self) -> tuple[str, ...]:
        classes: list[str] = []
        if self.pull is not None:
            threads = flagged_threads(self.pull)
            if any(is_overridden_finding(thread) for thread in threads):
                classes.append(CLASS_OVERRIDE)
            if any(not is_overridden_finding(thread) for thread in threads):
                classes.append(CLASS_DEFERRED)
        if self.pull is None or not self.signals:
            classes.append(CLASS_NO_SIGNAL)
        return tuple(classes)

    @property
    def reasons(self) -> tuple[str, ...]:
        reasons: list[str] = []
        if self.pull is None:
            reasons.append("no merged pull request")
        elif not self.signals:
            reasons.append(REASON_NO_REVIEW)
        if self.unreviewed_threads:
            reasons.append(f"{self.unreviewed_threads} reviewer thread(s) resolved with no later commit")
        return tuple(reasons)


@dataclass(frozen=True)
class Closure:
    number: int
    sha: str
    summary: str
    comment: str


@dataclass(frozen=True)
class StandinOverride:
    number: int
    head: str
    attester: str
    instruction_gap_seconds: int | None
    severities: tuple[str, ...]
    merged_at: str


@dataclass(frozen=True)
class AdjudicationRecord:
    number: int
    head: str
    attester: str
    action: str
    defect_id: str
    instruction_gap_seconds: int | None
    merged_at: str
    note: str = ""


@dataclass(frozen=True)
class RedArming:
    number: int
    armed_at: str
    conclusion: str
    run_id: int | None
    run_head: str
    completed_at: str


@dataclass(frozen=True)
class UnknownArming:
    number: int
    armed_at: str
    reason: str


@dataclass(frozen=True)
class UnreadablePull:
    number: int | None
    sha: str
    reason: str


@dataclass(frozen=True)
class Withdrawal:
    number: int
    head: str
    items: tuple[str, ...]


def finding_severity(body: str) -> str:
    match = FINDING_SEVERITY.match(body) or MARKED_FINDING_SEVERITY.match(body)
    return match.group(1) if match else ""


def review_verdict_state(body: str | None, sha: str) -> str | None:
    text = body or ""
    markers = list(VERDICT_MARKER.finditer(text))
    if len(markers) > 1 or len(VERDICT_MARKER_OPEN.findall(text)) != len(markers):
        return "failure"
    claims = {
        (match.group("state"), match.group("sha")) for match in (REVIEW_VERDICT_LINE.match(text), *markers) if match
    }
    if not claims:
        return None
    if any(found != sha for _, found in claims):
        return "failure"
    states = {state for state, _ in claims}
    blocking = sorted(states - {"success"})
    return blocking[0] if blocking else "success"


def review_record(body: str | None) -> dict[str, Any] | None:
    try:
        return engine().protocol.decode_marker(body or "")
    except engine().protocol.MarkerError:
        return None


def _gate_reviews(
    evidence: PullEvidence, shas: frozenset[str] | set[str], *, include_unverifiable: bool = False
) -> list[Review]:
    return [
        review
        for review in evidence.reviews
        if review.login == f"{engine().bot_login}[bot]"
        and review.user_type == "Bot"
        and review.state not in ("PENDING", "DISMISSED")
        and (include_unverifiable or not review.unverifiable)
        and review.commit_sha in shas
        and evidence.base_changed_at < review.submitted_at <= evidence.merged_at
    ]


def _review_verdict(review: Review) -> str | None:
    return review_verdict_state(review.body, review.commit_sha)


def _review_success(evidence: PullEvidence) -> bool:
    latest = max(
        _gate_reviews(evidence, evidence.content_shas, include_unverifiable=True),
        key=lambda review: review.submitted_at,
        default=None,
    )
    return latest is not None and not latest.unverifiable and _review_verdict(latest) == "success"


def _standin_after(evidence: PullEvidence) -> str:
    if not evidence.commits:
        return ""
    head_reviews = _gate_reviews(evidence, {evidence.commits[-1].sha}, include_unverifiable=True)
    return (
        engine().review_check.standin_not_before(
            evidence.base_changed_at,
            (
                (review.submitted_at, "failure" if review.unverifiable else _review_verdict(review) or "failure")
                for review in head_reviews
            ),
        )
        or ""
    )


def standin_comment(evidence: PullEvidence) -> Comment | None:
    if not evidence.commits:
        return None
    head = evidence.commits[-1].sha
    after = _standin_after(evidence)
    for comment in evidence.comments:
        if (
            comment.login in engine().attesters
            and comment.user_type == "User"
            and comment.updated_at in (None, comment.created_at)
            and after < comment.created_at <= evidence.merged_at
            and head in engine().review_check._attested_shas({"body": comment.body})
        ):
            return comment
    return None


def _parse_moment(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def instruction_gap_seconds(evidence: PullEvidence, at: str) -> int | None:
    prior = [
        comment.created_at
        for comment in evidence.comments
        if OWNER_INSTRUCTION in comment.body
        and comment.login in engine().attesters
        and comment.user_type == "User"
        and comment.updated_at in (None, comment.created_at)
        and comment.created_at <= at
    ]
    if not prior:
        return None
    return max(0, int((_parse_moment(at) - _parse_moment(max(prior))).total_seconds()))


def format_gap(total_seconds: int) -> str:
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    parts = [f"{hours}h"] if hours else []
    parts += [f"{minutes}m"] if minutes else []
    parts += [f"{seconds}s"] if seconds or not parts else []
    return " ".join(parts)


def review_signals(evidence: PullEvidence) -> tuple[str, ...]:
    cutoff = evidence.content_cutoff

    def in_window(at: str) -> bool:
        return cutoff <= at <= evidence.merged_at

    signals: list[str] = []
    connector_era = evidence.merged_at < CONNECTOR_CUTOFF
    if connector_era and any(
        r.login in CONNECTOR_LOGINS
        and r.commit_sha in evidence.content_shas
        and r.state != "PENDING"
        and r.submitted_at <= evidence.merged_at
        for r in evidence.reviews
    ):
        signals.append("connector-review")
    if _review_success(evidence):
        signals.append("review")
    if connector_era and any(
        r.login in CONNECTOR_LOGINS and r.content == "+1" and in_window(r.created_at) for r in evidence.reactions
    ):
        signals.append("connector-approval")
    if standin_comment(evidence) is not None:
        signals.append("stand-in")
    return tuple(dict.fromkeys(signals))


def flagged_threads(evidence: PullEvidence) -> tuple[Thread, ...]:
    return tuple(
        thread
        for thread in evidence.threads
        if thread.resolved
        and thread.started_by != evidence.author
        and thread.first_comment_sha in evidence.content_shas
    )


def unreviewed_thread_count(evidence: PullEvidence) -> int:
    return len(flagged_threads(evidence))


def is_overridden_finding(thread: Thread) -> bool:
    return thread.started_by.removesuffix("[bot]") == engine().bot_login and (
        thread.severity in OVERRIDDEN_SEVERITIES or bool(thread.unverifiable) or thread.unclassifiable
    )


def still_open_severities(body: str) -> list[str]:
    found = [match.group(1) for match in DEFECT_SUMMARY.finditer(body or "")]
    text = DETAILS_BLOCK.sub("", body or "")
    in_open = False
    closed = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if WITHDRAWN_HEADING.match(line):
            in_open = False
            closed = True
            continue
        heading = SECTION_HEADING.match(line)
        if heading is not None:
            title = heading.group(1)
            if title in OPEN_DEFECT_SECTIONS:
                in_open = True
                closed = False
            elif title in KNOWN_CLOSED_SECTIONS:
                in_open = False
                closed = True
            continue
        marked = MARKED_DEFECT_BULLET.match(line)
        if marked is not None and not closed:
            found.append(marked.group(1))
            continue
        if in_open:
            match = DEFECT_BULLET.match(line)
            if match is not None:
                found.append(match.group(1))
    return found


def review_open_severities(body: str) -> list[str]:
    record = review_record(body)
    if record is not None:
        return [defect["severity"] for defect in record["open_defects"]]
    return still_open_severities(body)


def open_finding_severities(evidence: PullEvidence) -> tuple[str, ...]:
    shas = {commit.sha for commit in evidence.commits}
    found = {
        thread.severity or UNCLASSIFIABLE_FINDING
        for thread in evidence.threads
        if not thread.resolved
        and thread.started_by.removesuffix("[bot]") == engine().bot_login
        and (thread.severity or thread.unclassifiable)
        and thread.first_comment_sha in shas
    }
    for review in _gate_reviews(evidence, evidence.content_shas):
        found.update(review_open_severities(review.body))
    return tuple(sorted(found, key=lambda severity: SEVERITY_ORDER.get(severity, len(SEVERITY_ORDER))))


def blocking_verdict_decision(evidence: PullEvidence) -> str | None:
    ordered = sorted(_gate_reviews(evidence, evidence.content_shas), key=lambda review: review.submitted_at)
    blocking = [review for review in ordered if _review_verdict(review) != "success"]
    if not blocking:
        return None
    record = review_record(blocking[-1].body)
    if record is not None:
        return DECISION_LABELS[record["decision"]]
    match = DECISION_LINE.search(blocking[-1].body or "")
    if match:
        return match.group(1).strip()
    return _review_verdict(blocking[-1]) or "failure"


UNVERIFIABLE_FINDING = "unverifiable"


def unverifiable_review_evidence(evidence: PullEvidence) -> bool:
    return any(
        review.unverifiable for review in _gate_reviews(evidence, evidence.content_shas, include_unverifiable=True)
    ) or any(
        thread.unverifiable
        and not thread.resolved
        and thread.first_comment_sha in {commit.sha for commit in evidence.commits}
        for thread in evidence.threads
    )


def standin_overrides(pulls: Sequence[PullEvidence]) -> list[StandinOverride]:
    found: list[StandinOverride] = []
    for pull in pulls:
        comment = standin_comment(pull)
        if comment is None or "review" in review_signals(pull):
            continue
        severities = open_finding_severities(pull)
        if not severities:
            blocking = blocking_verdict_decision(pull)
            severities = (blocking,) if blocking is not None else ()
        if unverifiable_review_evidence(pull):
            severities = (*severities, UNVERIFIABLE_FINDING)
        if not severities:
            continue
        head = pull.commits[-1].sha if pull.commits else ""
        found.append(
            StandinOverride(
                pull.number,
                head,
                comment.login,
                instruction_gap_seconds(pull, comment.created_at),
                severities,
                pull.merged_at,
            )
        )
    return sorted(found, key=lambda override: (override.merged_at, override.number))


def withdrawn_in_body(body: str) -> list[str]:
    lines = (body or "").splitlines()
    found: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        heading = WITHDRAWN_HEADING.match(line)
        index += 1
        if heading is None:
            for inline in WITHDRAWN_INLINE.finditer(line):
                found.extend(re.findall(r"D\d+", inline.group(1)))
            continue
        rest = heading.group(1).strip()
        if rest:
            found.append(rest)
        while index < len(lines):
            item = WITHDRAWN_ITEM.match(lines[index])
            if item is not None:
                found.append(item.group(1))
                index += 1
            elif not lines[index].strip():
                index += 1
            else:
                break
    return found


def withdrawn_findings(pulls: Sequence[PullEvidence]) -> list[Withdrawal]:
    found: list[Withdrawal] = []
    for pull in pulls:
        items: list[str] = []
        for review in _gate_reviews(pull, pull.content_shas):
            items.extend(withdrawn_in_body(review.body))
        unique = tuple(dict.fromkeys(items))
        if unique:
            head = pull.commits[-1].sha if pull.commits else ""
            found.append(Withdrawal(pull.number, head, unique))
    return sorted(found, key=lambda withdrawal: withdrawal.number)


def _recorded_rulings(pull: PullEvidence) -> list[tuple[str, str, str]]:
    reviews = sorted(
        _gate_reviews(pull, {commit.sha for commit in pull.commits}, include_unverifiable=True),
        key=lambda review: review.submitted_at,
    )
    first: dict[tuple[str, str], str] = {}
    previous = ""
    for review in reviews:
        record = review_record(review.body)
        for item in (record or {}).get("adjudicated") or ():
            first.setdefault((item["action"], item["id"]), previous or review.submitted_at)
        previous = review.submitted_at
    return [(action, defect_id, bound) for (action, defect_id), bound in first.items()]


def adjudication_records(pulls: Sequence[PullEvidence]) -> list[AdjudicationRecord]:
    found: list[AdjudicationRecord] = []
    for pull in pulls:
        head = pull.commits[-1].sha if pull.commits else ""
        seen: set[tuple[str, str]] = set()
        for comment in pull.comments:
            ruling = engine().adjudication.parse(comment.body)
            if (
                ruling is not None
                and comment.login in engine().attesters
                and comment.user_type == "User"
                and comment.created_at <= pull.merged_at
            ):
                edited = comment.updated_at not in (None, comment.created_at)
                seen.add((ruling.action, ruling.defect_id))
                found.append(
                    AdjudicationRecord(
                        pull.number,
                        head,
                        comment.login,
                        ruling.action,
                        ruling.defect_id,
                        instruction_gap_seconds(pull, comment.created_at),
                        pull.merged_at,
                        "comment edited after posting" if edited else "",
                    )
                )
        for action, defect_id, posted_at in _recorded_rulings(pull):
            if (action, defect_id) not in seen:
                found.append(
                    AdjudicationRecord(
                        pull.number,
                        head,
                        "",
                        action,
                        defect_id,
                        instruction_gap_seconds(pull, posted_at),
                        pull.merged_at,
                        "recorded by the review; its comment is missing or was edited",
                    )
                )
    return sorted(found, key=lambda record: (record.merged_at, record.number, record.defect_id))


def classify(sha: str, subject: str, files: Sequence[str], pull: PullEvidence | None) -> Entry:
    return Entry(
        sha=sha,
        subject=subject,
        files=tuple(files),
        pull=pull,
        signals=review_signals(pull) if pull else (),
        unreviewed_threads=unreviewed_thread_count(pull) if pull else 0,
    )


def render(entries: Sequence[Entry], *, since: str, until: str) -> str:
    lines = [f"Soundness-path commits on {_BRANCH} from {since[:9]} to {until[:9]}: {len(entries)}.", ""]
    if not entries:
        return "\n".join(lines + ["None."])
    lines += ["| Commit | Pull request | Review signal | Attention |", "|---|---|---|---|"]
    for entry in entries:
        pull = f"#{entry.pull.number}" if entry.pull else "none"
        signal = ", ".join(entry.signals) or "none"
        attention = "; ".join(entry.reasons) or "-"
        lines.append(f"| `{entry.sha[:9]}` {entry.subject} | {pull} | {signal} | {attention} |")
    return "\n".join(lines)


def gap_issue_body(entry: Entry) -> str:
    pull = f"#{entry.pull.number}" if entry.pull else "no pull request"
    files = "\n".join(f"- `{path}`" for path in entry.files)
    return (
        f"<!-- soundness-gap:{entry.sha} -->\n"
        f"Commit `{entry.sha}` ({pull}) changed paths on the soundness list and merged to {_BRANCH}.\n\n"
        f"Why it is listed: {'; '.join(entry.reasons)}.\n\n"
        f"Reason class: {'; '.join(entry.reason_classes)}.\n\n"
        f"Soundness-path files:\n{files}\n\n"
        "Next step: open a follow-up pull request that changes at least one of the files above and whose description "
        "contains `Closes soundness gap <sha>` for this commit (full or at least "
        f"{MIN_GAP_ABBREVIATION} characters), has that text when it is reviewed, and merges with a benchbox-review SHIP on its merged head "
        "whose review states `Soundness gap <full sha>: addressed`. "
        "A later digest run closes this issue when it finds that pull request. It also closes an issue opened for a "
        "missing review signal once the digest finds one; an issue opened for a reviewer thread closes only through "
        "a follow-up pull request.\n"
        f"<!-- soundness-gap-branch: {_BRANCH} -->"
    )


def gap_branch(issue: Mapping[str, Any]) -> str:
    body = issue.get("body") or ""
    found = GAP_BRANCH_MARKER.search(body) or GAP_MERGED_TO.search(body)
    return found.group(1) if found else BASE_BRANCH


def run(args: Sequence[str], *, input_text: str | None = None, cwd: Path | None = None) -> str:
    try:
        result = subprocess.run(
            list(args), input=input_text, capture_output=True, text=True, encoding="utf-8", check=False, cwd=cwd
        )
    except OSError as exc:
        raise ReadError(f"{args[0]} could not run: {exc}") from exc
    if result.returncode != 0:
        raise ReadError(f"{' '.join(args[:4])} failed: {result.stderr.strip()[:300]}")
    return result.stdout


def gh_json(*args: str) -> Any:
    for delay in API_RETRY_DELAYS:
        try:
            return json.loads(run(["gh", *args]))
        except ReadError:
            time.sleep(delay)
    return json.loads(run(["gh", *args]))


def manifest_floor(ref: str) -> str:
    added = run(
        ["git", "log", "--first-parent", "--reverse", "--diff-filter=A", "--format=%H", ref, "--", MANIFEST_PATH]
    ).split()
    if not added:
        raise ReadError(f"{MANIFEST_PATH} has no history on {ref}")
    return added[0]


def require_manifest_at(since: str, ref: str) -> None:
    try:
        run(["git", "cat-file", "-e", f"{since}:{MANIFEST_PATH}"])
    except ReadError:
        raise ReadError(
            f"{since[:9]} predates {MANIFEST_PATH}; the earliest usable --since is {manifest_floor(ref)[:10]}"
        ) from None


def gh_pages(endpoint: str) -> list[Any]:
    pages = gh_json("api", "--paginate", "--slurp", endpoint)
    return [item for page in pages for item in (page if isinstance(page, list) else [page])]


def merged_commits(ref: str, since: str) -> list[str]:
    return run(["git", "log", "--first-parent", "--reverse", "--format=%H", f"{since}..{ref}"]).split()


def commit_files(sha: str, *, cwd: Path | None = None) -> list[str]:
    return run(["git", "diff", "--name-only", "--no-renames", f"{sha}~1", sha], cwd=cwd).splitlines()


def is_ancestor(commit: str, descendant: str, *, cwd: Path | None = None) -> bool:
    result = subprocess.run(
        ["git", "merge-base", "--is-ancestor", commit, descendant],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        cwd=cwd,
    )
    if result.returncode not in (0, 1):
        raise ReadError(f"git merge-base failed for {commit[:9]}: {result.stderr.strip()[:200]}")
    return result.returncode == 0


def merge_adds_content(sha: str, base: str, *, cwd: Path | None = None) -> bool:
    parents = run(["git", "rev-list", "--parents", "-n", "1", sha], cwd=cwd).split()[1:]
    if len(parents) != 2 or not any(is_ancestor(parent, base, cwd=cwd) for parent in parents):
        return True
    result = subprocess.run(
        ["git", "merge-tree", "--write-tree", *parents],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        cwd=cwd,
    )
    if result.returncode == 1:
        return True
    if result.returncode != 0:
        raise ReadError(f"git merge-tree failed for {sha[:9]}: {result.stderr.strip()[:200]}")
    return result.stdout.split()[0] != run(["git", "rev-parse", f"{sha}^{{tree}}"], cwd=cwd).strip()


def commit_subject(sha: str) -> str:
    return run(["git", "show", "-s", "--format=%s", sha]).strip()


def _more_severe(first: str | None, second: str | None) -> str:
    known = [value for value in (first, second) if value]
    return min(known, key=lambda value: SEVERITY_ORDER.get(value, -1)) if known else ""


def classify_threads(threads: Sequence[Thread], reviews: Sequence[Review]) -> tuple[Thread, ...]:
    recorded: dict[tuple[int, str], str] = {}
    for review in sorted(reviews, key=lambda item: item.submitted_at):
        if (
            review.login != f"{engine().bot_login}[bot]"
            or review.user_type != "Bot"
            or review.state in ("PENDING", "DISMISSED")
            or review.unverifiable
        ):
            continue
        record = review_record(review.body)
        for defect in (record or {}).get("open_defects") or ():
            key = (record["cycle"], defect["id"])
            recorded[key] = _more_severe(recorded.get(key), defect["severity"])
    classified: list[Thread] = []
    for thread in threads:
        if thread.started_by.removesuffix("[bot]") != engine().bot_login or thread.unverifiable:
            classified.append(thread)
            continue
        severity = _more_severe(recorded.get(thread.defect) if thread.defect is not None else None, thread.severity)
        classified.append(replace(thread, severity=severity, unclassifiable=not severity))
    return tuple(classified)


def _thread_unverifiable(comment: Mapping[str, Any]) -> str:
    try:
        edited = engine().edits.node_edited(comment)
    except engine().edits.EditStateError as exc:
        return f"a review finding's edit state could not be read ({exc})"
    return "a review finding was edited after posting" if edited else ""


def _graphql_review_edits(node_ids: Sequence[str]) -> dict[str, tuple[Any, bool]]:
    states: dict[str, tuple[Any, bool]] = {}
    for batch in engine().edits.batches(list(dict.fromkeys(node_ids))):
        args = ["api", "graphql", "-f", f"query={engine().edits.REVIEW_EDITS_QUERY}"]
        for node_id in batch:
            args += ["-f", f"ids[]={node_id}"]
        states.update(engine().edits.parse_review_edits(gh_json(*args), batch))
    return states


def _review_decision(review: Review) -> tuple[str | None, str | None, str | None]:
    record = review_record(review.body)
    header = _review_verdict(review)
    if record is None:
        return None, None, header
    return record["decision"], record.get("run_uuid"), header


def _submitted(review: Review) -> datetime | None:
    try:
        return datetime.fromisoformat(review.submitted_at.replace("Z", "+00:00"))
    except ValueError:
        return None


def _status_disagreement(review: Review, statuses: Sequence[Mapping[str, Any]]) -> str:
    decision, run_uuid, header = _review_decision(review)
    expected = engine().edits.expected_state(decision) if decision is not None else header
    if expected is None or (decision is not None and header not in (None, expected)):
        return "its decision cannot be read from the review"
    status = engine().edits.chosen_status(
        statuses,
        engine().review_check.REVIEW_CONTEXT,
        engine().bot_login,
        run_uuid,
        decision or "",
        _submitted(review),
    )
    if status is None:
        return "no review-verdict status from the App matches the review"
    if status.get("state") != expected:
        return f"its decision disagrees with the App's {status.get('state')} status"
    return ""


def verify_reviews(repo: str, reviews: Sequence[Review]) -> tuple[Review, ...]:
    candidates = [
        review
        for review in reviews
        if review.login == f"{engine().bot_login}[bot]"
        and review.user_type == "Bot"
        and review.state not in ("PENDING", "DISMISSED")
    ]
    if not candidates:
        return tuple(reviews)
    reasons: dict[int, str] = {}
    try:
        if not all(review.node_id for review in candidates):
            raise engine().edits.EditStateError("an review has no node id")
        states = _graphql_review_edits([review.node_id for review in candidates])
    except (engine().edits.EditStateError, ReadError, ValueError, OSError) as exc:
        return tuple(
            replace(review, unverifiable=f"its edit state could not be read ({exc})")
            if review in candidates
            else review
            for review in reviews
        )
    statuses: dict[str, Sequence[Mapping[str, Any]] | str] = {}
    for review in candidates:
        if engine().edits.is_edited(*states[review.node_id]):
            reasons[id(review)] = "it was edited after posting"
            continue
        if review.commit_sha not in statuses:
            try:
                statuses[review.commit_sha] = gh_pages(f"repos/{repo}/commits/{review.commit_sha}/statuses")
            except (ReadError, ValueError, OSError) as exc:
                statuses[review.commit_sha] = f"its head's statuses could not be read ({exc})"
        found = statuses[review.commit_sha]
        reasons[id(review)] = found if isinstance(found, str) else _status_disagreement(review, found)
    return tuple(replace(review, unverifiable=reasons.get(id(review), "")) for review in reviews)


THREAD_QUERY = """
query($o: String!, $n: String!, $p: Int!, $first: Int!, $after: String) {
  repository(owner: $o, name: $n) {
    pullRequest(number: $p) {
      reviewThreads(first: $first, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes {
          isResolved
          comments(first: 1) { nodes { author { login } originalCommit { oid } body lastEditedAt includesCreatedEdit } }
        }
      }
    }
  }
}
"""


def _thread_page(repo: str, number: int, cursor: str | None) -> Mapping[str, Any]:
    owner, name = repo.split("/", 1)
    args = ["api", "graphql", "-f", f"query={THREAD_QUERY}", "-f", f"o={owner}", "-f", f"n={name}"]
    args += ["-F", f"p={number}", "-F", f"first={THREAD_PAGE}"]
    if cursor is not None:
        args += ["-f", f"after={cursor}"]
    return gh_json(*args)["data"]["repository"]["pullRequest"]["reviewThreads"]


def _parse_thread(node: Mapping[str, Any]) -> Thread | None:
    if not node["comments"]["nodes"]:
        return None
    first = node["comments"]["nodes"][0]
    started_by = (first.get("author") or {}).get("login", "")
    is_reviewer = started_by.removesuffix("[bot]") == engine().bot_login
    unverifiable = _thread_unverifiable(first) if is_reviewer else ""
    return Thread(
        resolved=bool(node["isResolved"]),
        started_by=started_by,
        first_comment_sha=(first.get("originalCommit") or {}).get("oid", ""),
        severity="" if unverifiable else finding_severity(first.get("body") or ""),
        unverifiable=unverifiable,
        defect=engine().protocol.thread_finding(first.get("body") or "") if is_reviewer else None,
    )


def collect_threads(repo: str, number: int) -> tuple[Thread, ...]:
    parsed: list[Thread] = []
    cursor: str | None = None
    seen: set[str] = set()
    try:
        while True:
            page = _thread_page(repo, number, cursor)
            parsed += [thread for node in page["nodes"] if (thread := _parse_thread(node)) is not None]
            if not page["pageInfo"]["hasNextPage"]:
                return tuple(parsed)
            cursor = page["pageInfo"]["endCursor"]
            if not cursor or cursor in seen:
                raise ReadError(f"#{number} review threads did not advance past {len(parsed)}")
            seen.add(cursor)
    except (KeyError, IndexError, TypeError) as exc:
        raise ReadError(f"#{number} review threads came back malformed: {exc!r}") from exc


def merged_pull_number(repo: str, sha: str) -> int | None:
    candidates = [
        pr
        for pr in gh_pages(f"repos/{repo}/commits/{sha}/pulls")
        if pr.get("merge_commit_sha") == sha and pr.get("merged_at") and (pr.get("base") or {}).get("ref") == _BRANCH
    ]
    if len(candidates) > 1:
        raise ReadError(f"{sha[:9]} is the merge commit of {len(candidates)} pull requests")
    return int(candidates[0]["number"]) if candidates else None


def belongs_to_pull(run_: dict[str, Any], number: int, pull: dict[str, Any]) -> bool:
    if run_.get("event") not in PULL_EVENTS or run_["created_at"] < pull["created_at"]:
        return False
    listed = run_.get("pull_requests") or []
    if listed:
        return any(p.get("number") == number for p in listed)
    head_repo = (pull["head"].get("repo") or {}).get("full_name")
    run_repo = (run_.get("head_repository") or {}).get("full_name")
    return bool(head_repo) and run_repo == head_repo and run_.get("head_branch") == pull["head"]["ref"]


def server_arrival(repo: str, sha: str, number: int, pull: dict[str, Any]) -> str | None:
    runs = gh_json("api", f"repos/{repo}/actions/runs?head_sha={sha}&per_page=100")["workflow_runs"]
    times = [run_["created_at"] for run_ in runs if belongs_to_pull(run_, number, pull)]
    return min(times) if times else None


def git_pull_commits(number: int, head: str, base: str, *, cwd: Path | None = None) -> list[dict[str, Any]]:
    run(["git", "fetch", "--no-tags", "origin", f"refs/pull/{number}/head"], cwd=cwd)
    if run(["git", "rev-parse", "FETCH_HEAD"], cwd=cwd).strip() != head:
        raise ReadError(f"#{number} head moved while its commits were being read")
    listing = run(
        ["git", "log", "--reverse", "--topo-order", "--format=%H %cI %P", f"{base}..{head}"], cwd=cwd
    ).splitlines()
    commits: list[dict[str, Any]] = []
    for line in listing:
        sha, committed_at, *parents = line.split()
        commits.append(
            {"sha": sha, "commit": {"committer": {"date": committed_at}}, "parents": [{"sha": p} for p in parents]}
        )
    return commits


def collect_commits(
    repo: str, number: int, pull: dict[str, Any], base: str, *, cwd: Path | None = None
) -> tuple[PullCommit, ...]:
    head = pull["head"]["sha"]
    commits = gh_pages(f"repos/{repo}/pulls/{number}/commits")
    if len(commits) >= MAX_PULL_COMMITS:
        commits = git_pull_commits(number, head, base, cwd=cwd)
    if not commits or len(commits) != pull["commits"] or commits[-1]["sha"] != head:
        raise ReadError(f"#{number} commit list does not match the pull request: {len(commits)} of {pull['commits']}")
    if any(len(c["parents"]) > 1 for c in commits):
        run(["git", "fetch", "--no-tags", "origin", f"refs/pull/{number}/head"], cwd=cwd)
        if run(["git", "rev-parse", "FETCH_HEAD"], cwd=cwd).strip() != head:
            raise ReadError(f"#{number} head moved while its commits were being read")
    built = [
        PullCommit(
            c["sha"],
            c["commit"]["committer"]["date"],
            len(c["parents"]) > 1 and not merge_adds_content(c["sha"], base, cwd=cwd),
            c["commit"]["committer"]["date"],
        )
        for c in commits
    ]
    content = [i for i, c in enumerate(built) if not c.is_refresh]
    if content:
        index = content[-1]
        arrival = next(
            (t for c in built[index:] if (t := server_arrival(repo, c.sha, number, pull))),
            pull["merged_at"],
        )
        built[index] = replace(built[index], arrived_at=arrival)
    return tuple(built)


def collect_pull(repo: str, sha: str) -> PullEvidence | None:
    number = merged_pull_number(repo, sha)
    if number is None:
        return None
    pull = gh_json("api", f"repos/{repo}/pulls/{number}")
    commits = collect_commits(repo, number, pull, f"{sha}~1")
    timeline = gh_pages(f"repos/{repo}/issues/{number}/timeline")
    armed = sorted(
        event.get("created_at", "")
        for event in timeline
        if event.get("event") in ARMING_EVENTS and event.get("created_at")
    )
    reviews = verify_reviews(
        repo,
        tuple(
            Review(
                (r.get("user") or {}).get("login", ""),
                r.get("commit_id") or "",
                r.get("submitted_at") or "",
                r.get("state") or "",
                (r.get("user") or {}).get("type", ""),
                r.get("body") or "",
                r.get("node_id") or "",
            )
            for r in gh_pages(f"repos/{repo}/pulls/{number}/reviews")
        ),
    )
    return PullEvidence(
        number=number,
        author=pull["user"]["login"],
        merged_at=pull["merged_at"],
        commits=commits,
        reviews=reviews,
        reactions=tuple(
            Reaction((r.get("user") or {}).get("login", ""), r["content"], r["created_at"])
            for r in gh_pages(f"repos/{repo}/issues/{number}/reactions")
        ),
        comments=tuple(
            Comment(
                (c.get("user") or {}).get("login", ""),
                c.get("body") or "",
                c["created_at"],
                (c.get("user") or {}).get("type", ""),
                c.get("updated_at"),
            )
            for c in gh_pages(f"repos/{repo}/issues/{number}/comments")
        ),
        threads=classify_threads(collect_threads(repo, number), reviews),
        base_changed_at=engine().review_check.latest_base_change(timeline) or "",
        armed_at=tuple(armed),
    )


def soundness_files(sha: str, files: Sequence[str], *, cwd: Path | None = None) -> list[str]:
    if not files:
        return []
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for relative in (MANIFEST_PATH, PREDICATE_PATH):
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(run(["git", "show", f"{sha}~1:{relative}"], cwd=cwd), encoding="utf-8")
        manifest = root / MANIFEST_PATH
        output = run(
            [
                sys.executable,
                "-c",
                PREDICATE_DRIVER,
                str(root / "_project" / "scripts"),
                str(manifest),
            ],
            input_text=json.dumps(list(files)),
            cwd=cwd,
        )
    matched = set(json.loads(output))
    return [path for path in files if path in matched or path in GOVERNANCE_PATHS]


def collect_entry(repo: str, sha: str) -> Entry | None:
    files = soundness_files(sha, commit_files(sha))
    return classify(sha, commit_subject(sha), files, collect_pull(repo, sha)) if files else None


def collect_entries(repo: str, ref: str, since: str) -> list[Entry]:
    entries = (collect_entry(repo, sha) for sha in merged_commits(ref, since))
    return [entry for entry in entries if entry is not None]


def collect_window_pulls(repo: str, ref: str, since: str) -> tuple[list[PullEvidence], list[UnreadablePull]]:
    pulls: list[PullEvidence] = []
    unreadable: list[UnreadablePull] = []
    seen: set[int] = set()
    for sha in merged_commits(ref, since):
        number: int | None = None
        try:
            number = merged_pull_number(repo, sha)
            if number is None or number in seen:
                continue
            seen.add(number)
            pull = collect_pull(repo, sha)
            if pull is not None:
                pulls.append(pull)
        except (ReadError, KeyError, TypeError, ValueError) as exc:
            unreadable.append(UnreadablePull(number, sha, str(exc)))
    return pulls, unreadable


def fetch_trunk_runs(repo: str) -> list[dict[str, Any]]:
    runs: list[dict[str, Any]] = []
    for page in range(1, TRUNK_RUN_PAGES + 1):
        batch = gh_json(
            "api",
            f"repos/{repo}/actions/workflows/{TRUNK_WORKFLOW}/runs"
            f"?branch={quote(_BRANCH, safe='')}&event=push&status=completed&per_page=100&page={page}",
        )["workflow_runs"]
        runs.extend(batch)
        if len(batch) < 100:
            break
    return runs


def trunk_attempt(repo: str, run_id: int, attempt: int) -> dict[str, Any]:
    return gh_json("api", f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}")


def trunk_run_state(repo: str, run: Mapping[str, Any], armed_at: str) -> tuple[bool, str | None, str]:
    if run.get("status", "completed") != "completed":
        return (False, None, "")
    updated = run.get("updated_at") or ""
    if (run.get("run_attempt") or 1) <= 1 or updated <= armed_at:
        return (bool(updated) and updated <= armed_at, run.get("conclusion"), updated)
    attempt = run.get("run_attempt") or 1
    while attempt > 1:
        attempt -= 1
        record = trunk_attempt(repo, run.get("id"), attempt)
        stamp = record.get("updated_at") or ""
        if stamp and stamp <= armed_at:
            return (True, record.get("conclusion"), stamp)
    return (False, None, "")


def unknown_trunk_reason(trunk_runs: Sequence[Mapping[str, Any]], armed_at: str) -> str:
    if not any((run.get("created_at") or "") <= armed_at for run in trunk_runs):
        return f"no trunk.yml push run on {_BRANCH} existed yet"
    return f"no completed trunk.yml push run on {_BRANCH} finished before the arming"


def red_armings(
    repo: str, pulls: Sequence[PullEvidence], trunk_runs: Sequence[Mapping[str, Any]]
) -> tuple[list[RedArming], list[UnknownArming]]:
    red: list[RedArming] = []
    unknown: list[UnknownArming] = []
    for pull in pulls:
        for armed_at in pull.armed_at:
            try:
                states = []
                for run in trunk_runs:
                    if (run.get("created_at") or "") > armed_at:
                        continue
                    completed, conclusion, stamp = trunk_run_state(repo, run, armed_at)
                    if completed and stamp:
                        states.append((stamp, conclusion or "unknown", run))
            except (ReadError, KeyError, TypeError, ValueError) as exc:
                unknown.append(UnknownArming(pull.number, armed_at, f"trunk run state was unresolvable: {exc}"))
                continue
            if not states:
                unknown.append(UnknownArming(pull.number, armed_at, unknown_trunk_reason(trunk_runs, armed_at)))
                continue
            stamp, conclusion, run = max(states, key=lambda state: state[0])
            if conclusion in RED_CONCLUSIONS:
                red.append(
                    RedArming(pull.number, armed_at, conclusion, run.get("id"), (run.get("head_sha") or "")[:9], stamp)
                )
    red.sort(key=lambda arming: (arming.armed_at, arming.number))
    unknown.sort(key=lambda arming: (arming.armed_at, arming.number))
    return red, unknown


def render_standin_overrides(overrides: Sequence[StandinOverride]) -> str:
    lines = [
        "",
        "Stand-in overrides: merged PRs that passed review by stand-in while a review finding was open.",
    ]
    if not overrides:
        return "\n".join(lines + ["None."])
    lines += ["| Pull request | Head | Attester | Instruction gap | Open findings |", "|---|---|---|---|---|"]
    for override in overrides:
        gap = (
            format_gap(override.instruction_gap_seconds)
            if override.instruction_gap_seconds is not None
            else "no Owner instruction comment"
        )
        lines.append(
            f"| #{override.number} | `{override.head[:9]}` | {override.attester} | {gap} "
            f"| {', '.join(override.severities)} |"
        )
    return "\n".join(lines)


def render_red_armings(armings: Sequence[RedArming], unknowns: Sequence[UnknownArming] = ()) -> str:
    lines = [
        "",
        "Armed while Trunk was red: PRs with auto-merge enabled while the newest completed "
        f"trunk.yml push run on {_BRANCH} was red.",
    ]
    if not armings and not unknowns:
        return "\n".join(lines + ["None."])
    for arming in armings:
        lines.append(
            f"- #{arming.number} armed at {arming.armed_at}; the newest completed trunk.yml push run on {_BRANCH} "
            f"was {arming.conclusion} (run {arming.run_id}, `{arming.run_head}`, completed {arming.completed_at})."
        )
    for item in unknowns:
        lines.append(f"- #{item.number} armed at {item.armed_at}; trunk state unknown ({item.reason}).")
    return "\n".join(lines)


def render_withdrawals(withdrawals: Sequence[Withdrawal]) -> str:
    if not withdrawals:
        return ""
    lines = ["", "Review withdrawals: findings the review withdrew in its review of the merged head."]
    for withdrawal in withdrawals:
        lines.append(f"- #{withdrawal.number} (`{withdrawal.head[:9]}`):")
        lines.extend(f"  - {item}" for item in withdrawal.items)
    return "\n".join(lines)


def render_adjudications(records: Sequence[AdjudicationRecord]) -> str:
    if not records:
        return ""
    lines = [
        "",
        "Owner adjudications: review findings the owner ruled on by comment before merge.",
        "| Pull request | Head | Attester | Ruling | Instruction gap |",
        "|---|---|---|---|---|",
    ]
    for record in records:
        gap = (
            format_gap(record.instruction_gap_seconds)
            if record.instruction_gap_seconds is not None
            else "NO OWNER INSTRUCTION COMMENT"
        )
        lines.append(
            f"| #{record.number} | `{record.head[:9]}` | {record.attester or 'unknown'} "
            f"| {record.action} {record.defect_id}{f' ({record.note})' if record.note else ''} | {gap} |"
        )
    return "\n".join(lines)


def render_unreadable(unreadable: Sequence[UnreadablePull]) -> str:
    if not unreadable:
        return ""
    lines = [
        "",
        "Unreadable pull requests: merged PRs the digest could not read; their sections above may be incomplete.",
    ]
    for item in unreadable:
        which = f"#{item.number}" if item.number is not None else f"`{item.sha[:9]}`"
        lines.append(f"- {which}: unreadable ({item.reason}).")
    return "\n".join(lines)


def render_unverifiable(pulls: Sequence[PullEvidence]) -> str:
    items = [(pull.number, reason) for pull in pulls for reason in pull.unverifiable]
    if not items:
        return ""
    lines = [
        "",
        "Unverifiable review evidence: reviews and findings that were edited, unreadable or disagree with the "
        "App's status are not counted as review.",
    ]
    lines.extend(f"- #{number}: {reason}." for number, reason in items)
    return "\n".join(lines)


def render_unclassifiable(pulls: Sequence[PullEvidence]) -> str:
    items = [
        (pull.number, sum(thread.unclassifiable for thread in pull.threads))
        for pull in pulls
        if any(thread.unclassifiable for thread in pull.threads)
    ]
    if not items:
        return ""
    lines = [
        "",
        "Unclassifiable bot threads: review threads whose severity is in neither the review record nor the title "
        "line; resolved ones count as overrides.",
    ]
    lines.extend(f"- #{number}: {count} unclassifiable bot thread(s)." for number, count in items)
    return "\n".join(lines)


def find_state_issue(repo: str) -> dict[str, Any] | None:
    label = state_label()
    issues = gh_pages(f"repos/{repo}/issues?labels={label}&state=all&per_page=100")
    if _BRANCH != BASE_BRANCH:
        marker = BRANCH_MARKER.format(branch=_BRANCH)
        issues = [issue for issue in issues if (issue.get("body") or "").startswith(marker + "\n")]
    if len(issues) > 1:
        raise ReadError(f"{len(issues)} issues carry the {label} label for {_BRANCH}; keep exactly one")
    return issues[0] if issues else None


def read_checkpoint(repo: str) -> str | None:
    issue = find_state_issue(repo)
    if issue is None:
        return None
    match = CHECKPOINT_PATTERN.search(issue.get("body") or "")
    if match is None:
        raise ReadError(f"state issue #{issue['number']} has no checkpoint marker; restore it by hand")
    return match.group(1)


def write_checkpoint(repo: str, sha: str, report: str) -> None:
    body = f"{branch_header()}<!-- soundness-digest-checkpoint: {sha} -->\n\n{report}\n"
    issue = find_state_issue(repo)
    if issue is None:
        label = state_label()
        run(["gh", "label", "create", label, "--repo", repo, "--force", "--color", "0e8a16"])
        title = "Soundness merge digest" if _BRANCH == BASE_BRANCH else f"Soundness merge digest: {_BRANCH}"
        run(
            [
                "gh",
                "issue",
                "create",
                "--repo",
                repo,
                "--title",
                title,
                "--label",
                label,
                "--body",
                body,
            ]
        )
    else:
        run(["gh", "issue", "edit", str(issue["number"]), "--repo", repo, "--body", body])


def line_origin(repo: str, until: str) -> str:
    base = run(["git", "merge-base", f"origin/{BASE_BRANCH}", until]).strip()
    first_parent = run(["git", "rev-list", "--first-parent", "--reverse", f"{base}..{until}"]).split()
    if first_parent and merged_pull_number(repo, first_parent[0]) is None:
        return first_parent[0]
    return base


def verify_new_line(until: str) -> None:
    path = REPO_ROOT / "scripts" / "release_artifact_consumer.py"
    spec = importlib.util.spec_from_file_location("_digest_release_consumer", path)
    if spec is None or spec.loader is None:
        raise ReadError(f"{path} cannot be loaded")
    consumer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(consumer)
    try:
        consumer.verify_line(REPO_ROOT, _BRANCH, until, consumer.github_json_list)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        raise ReadError(f"{_BRANCH} failed line verification before its first audit: {exc}") from exc


def list_gap_issues(repo: str) -> list[dict[str, Any]]:
    return gh_pages(f"repos/{repo}/issues?labels={GAP_LABEL}&state=all&per_page=100")


def open_gap_issues(repo: str, entries: Sequence[Entry]) -> list[str]:
    run(["gh", "label", "create", GAP_LABEL, "--repo", repo, "--force", "--color", "b60205"])
    existing = list_gap_issues(repo)
    known = "\n".join(issue.get("body") or "" for issue in existing)
    opened: list[str] = []
    for entry in entries:
        if entry.needs_attention and f"<!-- soundness-gap:{entry.sha} -->" not in known:
            title = f"Soundness-path commit {entry.sha[:9]} needs an external review: {entry.subject}"[:200]
            run(
                [
                    "gh",
                    "issue",
                    "create",
                    "--repo",
                    repo,
                    "--title",
                    title,
                    "--label",
                    GAP_LABEL,
                    "--body",
                    gap_issue_body(entry),
                ]
            )
            opened.append(entry.sha)
    return opened


def resolved_closure(number: int, entry: Entry) -> Closure:
    assert entry.pull is not None
    comment = (
        f"<!-- soundness-gap-closed:{entry.sha} -->\n"
        f"Closing: the issue was opened because `{entry.sha}` (#{entry.pull.number}) had no review signal, and the "
        f"digest now finds one.\n\n"
        f"Review signal: {', '.join(entry.signals)}."
    )
    return Closure(number, entry.sha, f"review signal found ({', '.join(entry.signals)})", comment)


def names_gap_commit(body: str | None, sha: str) -> bool:
    return any(sha.startswith(token.lower()) for token in GAP_NAMING.findall(body or ""))


PULL_BODY_QUERY = """
query($o: String!, $n: String!, $p: Int!, $first: Int!, $after: String) {
  repository(owner: $o, name: $n) {
    pullRequest(number: $p) {
      body
      includesCreatedEdit
      userContentEdits(first: $first, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes { editedAt diff }
      }
    }
  }
}
"""


def _body_page(repo: str, number: int, cursor: str | None) -> Mapping[str, Any]:
    owner, name = repo.split("/", 1)
    args = ["api", "graphql", "-f", f"query={PULL_BODY_QUERY}", "-f", f"o={owner}", "-f", f"n={name}"]
    args += ["-F", f"p={number}", "-F", f"first={THREAD_PAGE}"]
    if cursor is not None:
        args += ["-f", f"after={cursor}"]
    return gh_json(*args)["data"]["repository"]["pullRequest"]


def pull_body_revisions(repo: str, number: int, moment: str) -> list[str]:
    edits: list[tuple[datetime, str | None]] = []
    cursor: str | None = None
    seen: set[str] = set()
    try:
        while True:
            pull = _body_page(repo, number, cursor)
            page = pull["userContentEdits"]
            edits += [(_parse_moment(node["editedAt"]), node["diff"]) for node in page["nodes"]]
            if not page["pageInfo"]["hasNextPage"]:
                break
            cursor = page["pageInfo"]["endCursor"]
            if not cursor or cursor in seen:
                raise ReadError(f"#{number} description history did not advance past {len(edits)} edits")
            seen.add(cursor)
        if not edits:
            return [pull["body"] or ""]
        if not pull["includesCreatedEdit"]:
            raise ReadError(f"#{number} original description is not in its edit history")
        edits.sort(key=lambda edit: edit[0], reverse=True)
        start = next((i for i, edit in enumerate(edits) if edit[0] <= _parse_moment(moment)), len(edits) - 1)
        revisions = [edit[1] for edit in edits[start:]]
        if any(text is None for text in revisions):
            raise ReadError(f"#{number} description at the review was removed from its edit history")
        return list(reversed(revisions))
    except (KeyError, TypeError, ValueError) as exc:
        raise ReadError(f"#{number} description history came back malformed: {exc!r}") from exc


def pull_body_at(repo: str, number: int, moment: str) -> str:
    return pull_body_revisions(repo, number, moment)[-1]


def body_names_gap_as_reviewed(repo: str, number: int, sha: str, review: Review) -> bool:
    revisions = pull_body_revisions(repo, number, review.submitted_at)
    return not any(GAP_CONFIRMATION_TEXT.search(text) for text in revisions) and names_gap_commit(revisions[-1], sha)


TITLE_QUERY = """
query($o: String!, $n: String!, $p: Int!, $first: Int!, $after: String) {
  repository(owner: $o, name: $n) {
    pullRequest(number: $p) {
      timelineItems(itemTypes: [RENAMED_TITLE_EVENT], first: $first, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes { ... on RenamedTitleEvent { createdAt previousTitle currentTitle } }
      }
    }
  }
}
"""


def _title_page(repo: str, number: int, cursor: str | None) -> Mapping[str, Any]:
    owner, name = repo.split("/", 1)
    args = ["api", "graphql", "-f", f"query={TITLE_QUERY}", "-f", f"o={owner}", "-f", f"n={name}"]
    args += ["-F", f"p={number}", "-F", f"first={THREAD_PAGE}"]
    if cursor is not None:
        args += ["-f", f"after={cursor}"]
    return gh_json(*args)["data"]["repository"]["pullRequest"]["timelineItems"]


def pull_titles_through(repo: str, number: int, moment: str) -> list[str]:
    titles: list[str] = []
    cursor: str | None = None
    seen: set[str] = set()
    cutoff = _parse_moment(moment)
    try:
        while True:
            page = _title_page(repo, number, cursor)
            for node in page["nodes"]:
                titles.append(node["previousTitle"] or "")
                if _parse_moment(node["createdAt"]) <= cutoff:
                    titles.append(node["currentTitle"] or "")
            if not page["pageInfo"]["hasNextPage"]:
                return titles
            cursor = page["pageInfo"]["endCursor"]
            if not cursor or cursor in seen:
                raise ReadError(f"#{number} title history did not advance past {len(titles)} titles")
            seen.add(cursor)
    except (KeyError, TypeError, ValueError) as exc:
        raise ReadError(f"#{number} title history came back malformed: {exc!r}") from exc


def titles_never_confirmed(repo: str, number: int, review: Review) -> bool:
    return not any(
        GAP_CONFIRMATION_TEXT.search(title) for title in pull_titles_through(repo, number, review.submitted_at)
    )


def follow_up_review_holds(repo: str, pull: Mapping[str, Any], sha: str, review: Review) -> bool:
    return titles_never_confirmed(repo, pull["number"], review) and body_names_gap_as_reviewed(
        repo, pull["number"], sha, review
    )


def pull_commit_messages(repo: str, number: int) -> list[str]:
    commits = gh_pages(f"repos/{repo}/pulls/{number}/commits?per_page=100")
    if len(commits) >= MAX_PULL_COMMITS:
        raise ReadError(f"#{number} has {len(commits)} or more commits; its messages cannot be read in full")
    return [(item.get("commit") or {}).get("message") or "" for item in commits]


def first_parent_commits(until: str) -> frozenset[str]:
    return frozenset(run(["git", "rev-list", "--first-parent", until]).split())


def commit_date(sha: str) -> str:
    return run(["git", "show", "-s", "--format=%cI", sha]).strip()


def gap_files(sha: str) -> frozenset[str]:
    return frozenset(soundness_files(sha, commit_files(sha)))


def merged_pulls_since(repo: str, floor: str) -> list[dict[str, Any]]:
    cutoff = _parse_moment(floor)
    merged: list[dict[str, Any]] = []
    page = 0
    while True:
        page += 1
        batch = gh_json(
            "api",
            f"repos/{repo}/pulls?state=closed&base={quote(_BRANCH, safe='')}"
            f"&sort=updated&direction=desc&per_page={PULL_LIST_PAGE}&page={page}",
        )
        merged += [pull for pull in batch if pull.get("merged_at")]
        if len(batch) < PULL_LIST_PAGE or _parse_moment(batch[-1]["updated_at"]) < cutoff:
            return merged


def pull_file_names(repo: str, number: int) -> frozenset[str]:
    names: set[str] = set()
    for item in gh_pages(f"repos/{repo}/pulls/{number}/files"):
        names.add(item["filename"])
        if item.get("previous_filename"):
            names.add(item["previous_filename"])
    return frozenset(names)


def head_ship_review(evidence: PullEvidence) -> Review | None:
    if not evidence.commits:
        return None
    reviews = _gate_reviews(evidence, {evidence.commits[-1].sha}, include_unverifiable=True)
    latest = max(reviews, key=lambda review: review.submitted_at, default=None)
    if latest is None or latest.unverifiable or _review_verdict(latest) != "success":
        return None
    return latest


def _closes_fence(line: str, fence: str) -> bool:
    closing = FENCE_CLOSE.fullmatch(line)
    return closing is not None and closing.group(1)[0] == fence[0] and len(closing.group(1)) >= len(fence)


def _pre_state(line: str, in_pre: bool) -> bool | None:
    opened = len(PRE_OPEN.findall(line))
    closed = len(PRE_CLOSE.findall(line))
    if not in_pre and not opened:
        return None
    if in_pre and opened and closed:
        raise _StopScan
    if opened and not in_pre and PRE_LINE.match(line) is None:
        raise _StopScan
    return (in_pre and not closed) or opened > closed


class _StopScan(Exception):
    pass


def _scan_line(line: str, fence: str | None, in_pre: bool) -> tuple[str | None, bool, bool]:
    if fence is not None:
        return (None if _closes_fence(line, fence) else fence), in_pre, False
    pre = _pre_state(line, in_pre)
    if pre is not None:
        return None, pre, False
    if FENCE_LIKE.match(line) is not None:
        opening = FENCE_OPEN.match(line)
        if opening is None or (opening.group(1)[0] == "`" and "`" in line[opening.end() :]):
            raise _StopScan
        return opening.group(1), False, False
    return None, False, True


def confirmed_shas(text: str) -> list[str]:
    shas: list[str] = []
    fence: str | None = None
    in_pre = False
    try:
        lines = text.split("\n")
        for index, line in enumerate(lines):
            fence, in_pre, plain = _scan_line(line, fence, in_pre)
            found = GAP_CONFIRMATION_LINE.fullmatch(line) if plain else None
            alone = (index == 0 or not lines[index - 1].strip()) and (
                index == len(lines) - 1 or not lines[index + 1].strip()
            )
            if found is not None and alone:
                shas.append(found.group(1).lower())
    except _StopScan:
        pass
    return shas


def confirms_gap(review: Review, sha: str) -> bool:
    return sha in confirmed_shas(review.body)


def follow_up_closure(number: int, sha: str, evidence: PullEvidence, review: Review, touched: Sequence[str]) -> Closure:
    run_uuid = _review_decision(review)[1] or "not recorded"
    head = evidence.commits[-1].sha
    files = "\n".join(f"- `{path}`" for path in touched)
    comment = (
        f"<!-- soundness-gap-closed:{sha} -->\n"
        f"Closing: #{evidence.number} merged to {_BRANCH}, names `{sha}`, changes its soundness-path files, "
        f"and has a benchbox-review SHIP on its merged head that confirms the gap.\n\n"
        f"Pull request: #{evidence.number}\n"
        f"Head: `{head}`\n"
        f"Verdict run: {run_uuid}\n\n"
        f"Soundness-path files it changes:\n{files}"
    )
    return Closure(number, sha, f"follow-up #{evidence.number} merged with a review SHIP on {head[:9]}", comment)


def follow_up_closure_for(
    repo: str, number: int, sha: str, pulls: Sequence[Mapping[str, Any]], started: str, wanted: frozenset[str]
) -> Closure | None:
    begun = _parse_moment(started)
    for pull in pulls:
        if (
            pull.get("merge_commit_sha") in (None, sha)
            or _parse_moment(pull["merged_at"]) < begun
            or not names_gap_commit(pull.get("body"), sha)
            or any(GAP_CONFIRMATION_TEXT.search(pull.get(key) or "") for key in ("body", "title"))
        ):
            continue
        try:
            touched = sorted(wanted & pull_file_names(repo, pull["number"]))
            if not touched or any(
                GAP_CONFIRMATION_TEXT.search(message) for message in pull_commit_messages(repo, pull["number"])
            ):
                continue
            evidence = collect_pull(repo, pull["merge_commit_sha"])
            review = head_ship_review(evidence) if evidence is not None else None
            if review is None or not confirms_gap(review, sha) or not follow_up_review_holds(repo, pull, sha, review):
                continue
        except (ReadError, KeyError, TypeError, ValueError) as exc:
            print(f"gap #{number}: follow-up #{pull['number']} was unreadable: {exc}", file=sys.stderr)
            continue
        return follow_up_closure(number, sha, evidence, review, touched)
    return None


def render_closures(closures: Sequence[Closure]) -> str:
    lines = ["", "Gap issues to close:"]
    lines += [f"- #{closure.number} (`{closure.sha[:9]}`): {closure.summary}" for closure in closures] or ["None."]
    return "\n".join(lines)


def opened_for_missing_signal(issue: dict[str, Any]) -> bool:
    match = GAP_REASON.search(issue.get("body") or "")
    return match is not None and match.group(1) == REASON_NO_REVIEW


def follow_up_targets(waiting: Sequence[tuple[int, str]], until: str) -> list[tuple[int, str, str, frozenset[str]]]:
    on_branch = first_parent_commits(until)
    targets: list[tuple[int, str, str, frozenset[str]]] = []
    for number, sha in waiting:
        if sha not in on_branch:
            continue
        try:
            targets.append((number, sha, commit_date(sha), gap_files(sha)))
        except (ReadError, ValueError, OSError) as exc:
            print(f"gap #{number}: commit {sha[:9]} could not be read: {exc}", file=sys.stderr)
    return targets


def gap_closures(repo: str, entries: Sequence[Entry], until: str) -> list[Closure]:
    evaluated = {entry.sha: entry for entry in entries}
    closures: list[Closure] = []
    waiting: list[tuple[int, str]] = []
    for issue in list_gap_issues(repo):
        marker = GAP_MARKER.search(issue.get("body") or "")
        if issue.get("state") != "open" or marker is None or gap_branch(issue) != _BRANCH:
            continue
        sha = marker.group(1)
        entry = (evaluated.get(sha) or collect_entry(repo, sha)) if opened_for_missing_signal(issue) else None
        if entry is not None and entry.pull is not None and entry.signals:
            closures.append(resolved_closure(issue["number"], entry))
        else:
            waiting.append((issue["number"], sha))
    targets = follow_up_targets(waiting, until) if waiting else []
    if targets:
        pulls = merged_pulls_since(repo, min((started for _, _, started, _ in targets), key=_parse_moment))
        for number, sha, started, wanted in targets:
            closure = follow_up_closure_for(repo, number, sha, pulls, started, wanted)
            if closure is not None:
                closures.append(closure)
    return closures


def close_gap_issues(repo: str, closures: Sequence[Closure]) -> None:
    for closure in closures:
        run(
            [
                "gh",
                "issue",
                "close",
                str(closure.number),
                "--repo",
                repo,
                "--reason",
                "completed",
                "--comment",
                closure.comment,
            ]
        )


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="List soundness-path commits that reached develop and the review each had"
    )
    parser.add_argument("--repo", default=DEFAULT_REPO)
    parser.add_argument("--branch", default=BASE_BRANCH, help="develop or a release/X.Y.x line")
    parser.add_argument("--ref", help="defaults to origin/<branch>")
    parser.add_argument("--since", help="start after this commit; defaults to the stored checkpoint")
    parser.add_argument("--apply", action="store_true", help="open gap issues and advance the checkpoint")
    parser.add_argument(
        "--bootstrap", action="store_true", help="with --apply, record the current head as the first checkpoint"
    )
    args = parser.parse_args(argv)
    if args.ref is None:
        args.ref = f"origin/{args.branch}"
    return args


def bounded_window(since: str, until: str, ref: str) -> tuple[str, int]:
    history = run(["git", "rev-list", "--first-parent", until]).split()
    if since not in history:
        raise ReadError(f"checkpoint {since[:9]} is not on the first-parent history of {ref}")
    require_manifest_at(since, ref)
    remaining = max(history.index(since) - MAX_COMMITS_PER_RUN, 0)
    return history[remaining], remaining


def backlog_status(remaining: int) -> int:
    if remaining <= MAX_COMMITS_PER_RUN:
        return 0
    print(
        f"soundness-merge-digest: {remaining} commits on {_BRANCH} still wait, more than one run reads; "
        "the checkpoint advanced, so run the digest again",
        file=sys.stderr,
    )
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    global _ENGINE
    args = _parse_args(argv)
    try:
        set_branch(args.branch)
        until = run(["git", "rev-parse", args.ref]).strip()
        if args.bootstrap:
            if not args.apply:
                print("--bootstrap needs --apply.", file=sys.stderr)
                return 2
            if read_checkpoint(args.repo) is not None:
                print("A checkpoint is already stored; --bootstrap would skip the commits after it.", file=sys.stderr)
                return 2
            write_checkpoint(args.repo, until, "Checkpoint recorded; the next run reports commits after it.")
            print(f"Recorded checkpoint {until[:9]}.")
            return 0
        _ENGINE = load_engine(REPO_ROOT, args.ref if _BRANCH == BASE_BRANCH else f"origin/{BASE_BRANCH}")
        since = args.since or read_checkpoint(args.repo)
        if since is None and _BRANCH != BASE_BRANCH:
            verify_new_line(until)
            since = line_origin(args.repo, until)
        if since is None:
            print("No checkpoint stored; pass --since, or run once with --apply --bootstrap.", file=sys.stderr)
            return 2
        since = run(["git", "rev-parse", "--verify", f"{since}^{{commit}}"]).strip()
        until, remaining = bounded_window(since, until, args.ref)
        entries = collect_entries(args.repo, until, since)
        try:
            pulls, unreadable = collect_window_pulls(args.repo, until, since)
        except (ReadError, KeyError, TypeError, ValueError) as exc:
            pulls, unreadable = [], []
            window_failed = f"\nThe window's pull requests were unreadable: {exc}."
        else:
            window_failed = ""
        clean: list[bool] = []
        if window_failed:
            supplement = window_failed
            supplement += (
                "\nStand-in overrides are unavailable for this window: the window's pull requests were unreadable."
            )
            supplement += (
                "\nRed-trunk armings are unavailable for this window: the window's pull requests were unreadable."
            )
            supplement += (
                "\nReview withdrawals are unavailable for this window: the window's pull requests were unreadable."
            )
            supplement += (
                "\nOwner adjudications are unavailable for this window: the window's pull requests were unreadable."
            )
        else:
            supplement = render_unreadable(unreadable) + render_unverifiable(pulls) + render_unclassifiable(pulls)
            try:
                found = standin_overrides(pulls)
                supplement += render_standin_overrides(found)
                clean.append(not found)
            except (ReadError, KeyError, TypeError, ValueError) as exc:
                supplement += f"\nStand-in overrides are unavailable for this window: {exc}."
            try:
                red, unknowable = red_armings(args.repo, pulls, fetch_trunk_runs(args.repo))
                supplement += render_red_armings(red, unknowable)
                clean.append(not red and not unknowable)
            except (ReadError, KeyError, TypeError, ValueError) as exc:
                supplement += f"\nRed-trunk armings are unavailable for this window: {exc}."
            try:
                marked = withdrawn_findings(pulls)
                supplement += render_withdrawals(marked)
                clean.append(not marked)
            except (ReadError, KeyError, TypeError, ValueError) as exc:
                supplement += f"\nReview withdrawals are unavailable for this window: {exc}."
            try:
                supplement += render_adjudications(adjudication_records(pulls))
            except (ReadError, KeyError, TypeError, ValueError) as exc:
                supplement += f"\nOwner adjudications are unavailable for this window: {exc}."
            if unreadable and any(clean):
                supplement += (
                    f"\nCoverage: {len(unreadable)} merged PR(s) were unreadable; "
                    "'None.' above covers only the PRs the digest could read."
                )
        report = render(entries, since=since, until=until) + supplement
        if remaining:
            report += f"\n{remaining} later commit(s) wait for the next run."
        print(report)
        closures = gap_closures(args.repo, entries, until)
        print(render_closures(closures))
        if args.apply:
            opened = open_gap_issues(args.repo, entries)
            close_gap_issues(args.repo, closures)
            write_checkpoint(args.repo, until, report)
            print(f"\nOpened {len(opened)} issue(s), closed {len(closures)}; checkpoint is {until[:9]}.")
            return backlog_status(remaining)
    except (ReadError, KeyError, TypeError, ValueError) as exc:
        print(f"soundness-merge-digest: {exc!s}; the checkpoint was not advanced", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
