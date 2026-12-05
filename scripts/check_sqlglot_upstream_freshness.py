from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from packaging.version import Version

CLI_DESCRIPTION = (
    "Release gate: the bundled SQLGlot runtime must be built on the newest upstream release.\n"
    "\n"
    "Reads the upstream commit recorded in benchbox/_vendor/sqlglot.json, lists the final\n"
    "release tags of the upstream repository, and fails when a newer tag exists for longer\n"
    "than the grace period: 72 hours from the commit date of the oldest tag newer than the\n"
    "base. Within the grace period it passes with a warning that names when the period ends.\n"
    "A newer tag is also accepted when scripts/sqlglot_refresh_waiver.json carries an\n"
    "unexpired, reasoned waiver for exactly the newest tag. An unreachable upstream, or a\n"
    "commit date that cannot be read, also fails the gate.\n"
    "\n"
    "A release/X.Y.x maintenance line (--line) is exempt: it keeps the wheel of its release\n"
    "tag and takes a newer one only through its own adoption pull request.\n"
)

UPSTREAM_REPOSITORY = "https://github.com/tobymao/sqlglot"
DEVELOPMENT_LINE = "develop"
MAINTENANCE_LINE = re.compile(r"release/[0-9]+\.[0-9]+\.x")
PIN_PATH = Path("benchbox/_vendor/sqlglot.json")
WAIVER_PATH = Path("scripts/sqlglot_refresh_waiver.json")
MAX_WAIVER_DAYS = 31
GRACE_PERIOD = timedelta(hours=72)
REPO_ROOT = Path(__file__).resolve().parents[1]
_TAG = re.compile(r"v(\d+)\.(\d+)\.(\d+)")
_SHA = re.compile(r"[0-9a-f]{40}")

TagLister = Callable[[], Mapping[str, str]]
CommitDateLookup = Callable[[str], datetime]
Outcome = tuple[list[str], str | None]


def list_upstream_tags() -> dict[str, str]:
    result = subprocess.run(
        ["git", "ls-remote", "--tags", UPSTREAM_REPOSITORY, "refs/tags/v*"],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    if result.returncode != 0:
        raise RuntimeError(f"cannot list upstream tags: {result.stderr.strip() or result.returncode}")
    tags: dict[str, str] = {}
    for line in result.stdout.splitlines():
        sha, _, ref = line.partition("\t")
        name = ref.removeprefix("refs/tags/")
        peeled = name.endswith("^{}")
        name = name.removesuffix("^{}")
        if _TAG.fullmatch(name) and _SHA.fullmatch(sha) and (peeled or name not in tags):
            tags[name] = sha
    return tags


def upstream_commit_date(tag: str) -> datetime:
    with tempfile.TemporaryDirectory() as directory:
        git = ["git", f"--git-dir={directory}"]
        for argv in (
            [*git, "init", "--bare", "--quiet"],
            [*git, "fetch", "--quiet", "--no-tags", "--depth=1", UPSTREAM_REPOSITORY, f"refs/tags/{tag}"],
            [*git, "log", "-1", "--format=%cI", "FETCH_HEAD"],
        ):
            result = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=120)
            if result.returncode != 0:
                raise RuntimeError(
                    f"cannot read the commit date of upstream {tag}: {result.stderr.strip() or result.returncode}"
                )
    try:
        return datetime.fromisoformat(result.stdout.strip())
    except ValueError as error:
        raise RuntimeError(f"cannot read the commit date of upstream {tag}: {error}") from error


def _utc(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _version(tag: str) -> Version:
    return Version(tag.removeprefix("v"))


def load_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise TypeError(f"{path} must contain a JSON object")
    return value


def validate_waivers(waivers: Any, today: date) -> tuple[dict[str, dict[str, Any]], list[str]]:
    if not isinstance(waivers, list):
        return {}, ["waiver file: 'waivers' must be a list"]
    accepted: dict[str, dict[str, Any]] = {}
    problems: list[str] = []
    for entry in waivers:
        try:
            tag, reason = entry["tag"], entry["reason"]
            approved, expires = date.fromisoformat(entry["approved"]), date.fromisoformat(entry["expires"])
        except (KeyError, TypeError, ValueError):
            problems.append(f"waiver file: malformed entry {entry!r}")
            continue
        if not (isinstance(tag, str) and _TAG.fullmatch(tag) and isinstance(reason, str) and reason.strip()):
            problems.append(f"waiver file: entry for {tag!r} needs a final release tag and a reason")
        elif approved > today:
            problems.append(f"waiver for {tag}: approval date {approved} is in the future")
        elif expires - approved > timedelta(days=MAX_WAIVER_DAYS) or expires < approved:
            problems.append(f"waiver for {tag}: must expire within {MAX_WAIVER_DAYS} days of approval")
        elif expires >= today:
            accepted[tag] = entry
    return accepted, problems


def evaluate(
    pin: Mapping[str, Any], tags: Mapping[str, str], waivers: Any, now: datetime, committed: CommitDateLookup
) -> Outcome:
    upstream_sha = pin.get("upstream_sha")
    if not isinstance(upstream_sha, str) or not _SHA.fullmatch(upstream_sha):
        return ["bundled SQLGlot pin has no valid upstream_sha"], None
    pinned = [tag for tag, sha in tags.items() if sha == upstream_sha]
    if not pinned:
        return [f"bundled SQLGlot upstream commit {upstream_sha} is not a final upstream release tag"], None
    base = max(pinned, key=_version)
    newer = sorted((tag for tag in tags if _version(tag) > _version(base)), key=_version)
    if not newer:
        return [], None
    oldest, latest = newer[0], newer[-1]
    accepted, problems = validate_waivers(waivers, now.astimezone(UTC).date())
    if latest in accepted:
        return problems, None
    try:
        committed_at = min(committed(oldest), now)
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        return [*problems, f"{error}; the grace period for {oldest} cannot be measured, so the gate fails"], None
    grace_ends = committed_at + GRACE_PERIOD
    if now < grace_ends:
        warning = (
            f"bundled SQLGlot is based on upstream {base} but {oldest} was committed {_utc(committed_at)}; "
            f"the grace period ends {_utc(grace_ends)}, after which release-check fails until the new wheel "
            f"is adopted or a reviewed waiver for {latest} is recorded in {WAIVER_PATH}"
        )
        return problems, warning
    message = (
        f"bundled SQLGlot is based on upstream {base} but {latest} is released; refresh the fork "
        f"(see downstream/MAINTAINING.md in {pin.get('repository')}) and adopt the new wheel, "
        f"or record a reviewed waiver for {latest} in {WAIVER_PATH}; the grace period for {oldest} "
        f"(committed {_utc(committed_at)}) ended {_utc(grace_ends)}"
    )
    return [*problems, message], None


def line_exempt(line: str | None) -> bool:
    return line is not None and MAINTENANCE_LINE.fullmatch(line) is not None


def check(
    root: Path,
    lister: TagLister | None = None,
    committed: CommitDateLookup | None = None,
    now: datetime | None = None,
    line: str | None = None,
) -> Outcome:
    if line is not None and line != DEVELOPMENT_LINE and not line_exempt(line):
        return [f"{line!r} is neither {DEVELOPMENT_LINE!r} nor a release/X.Y.x maintenance line"], None
    if line_exempt(line):
        return [], None
    pin = load_json(root / PIN_PATH)
    waivers = load_json(root / WAIVER_PATH).get("waivers")
    try:
        tags = (lister or list_upstream_tags)()
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        return [str(error)], None
    return evaluate(pin, tags, waivers, now or datetime.now(UTC), committed or upstream_commit_date)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=CLI_DESCRIPTION, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=REPO_ROOT)
    parser.add_argument("--line", help="Protected line of the checkout: develop or a release/X.Y.x maintenance line")
    arguments = parser.parse_args(argv)
    problems, warning = check(arguments.root, line=arguments.line)
    if problems:
        print("sqlglot upstream freshness FAILED:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    if line_exempt(arguments.line):
        print(f"sqlglot upstream freshness SKIPPED: {arguments.line} keeps the wheel of its release tag")
        return 0
    if warning:
        if os.environ.get("GITHUB_ACTIONS") == "true":
            print(f"::warning title=SQLGlot upstream freshness grace period::{warning}", file=sys.stderr)
        else:
            print(f"sqlglot upstream freshness WARNING (grace period): {warning}", file=sys.stderr)
        return 0
    print("sqlglot upstream freshness OK: bundled runtime is on the newest upstream release or an approved waiver")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
