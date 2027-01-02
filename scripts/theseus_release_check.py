#!/usr/bin/env python3
from __future__ import annotations

import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any

LOCK_PATH = Path(".github") / "theseus-lock.json"
API = "https://api.github.com"
MAIN = "main"
REQUIRED_CHECKS = ("test (py3.11)", "test (py3.13)", "build and installed-wheel smoke")
REACHABLE = frozenset({"identical", "behind"})
ATTEMPTS = 6
BACKOFF_SECONDS = 2.0
BACKOFF_CAP_SECONDS = 30.0
PENDING_WAIT_SECONDS = 15 * 60.0
PENDING_POLL_SECONDS = 30.0
REQUEST_BUDGET_SECONDS = 19 * 60.0
RESET_SLACK_SECONDS = 5.0

Fetch = Callable[[str], Any]
Sleep = Callable[[float], None]
Clock = Callable[[], float]


class ReleaseCheckError(Exception):
    pass


def _transient(exc: Exception) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= 500 or exc.code == 429
    return isinstance(exc, (urllib.error.URLError, TimeoutError))


def _server_error(exc: Exception) -> bool:
    return isinstance(exc, urllib.error.HTTPError) and exc.code >= 500


def _rate_limit_reset(exc: Exception, now: float) -> float | None:
    if not isinstance(exc, urllib.error.HTTPError) or exc.code not in (403, 429):
        return None
    retry_after = exc.headers.get("Retry-After")
    if retry_after is not None:
        return now + int(retry_after) if retry_after.isdigit() else math.inf
    if exc.headers.get("x-ratelimit-remaining") != "0":
        return None
    reset = exc.headers.get("x-ratelimit-reset", "")
    return float(reset) if reset.isdigit() else math.inf


def _rate_limit_failure(path: str, exc: Exception, reset: float) -> str:
    when = (
        "an unstated time"
        if math.isinf(reset)
        else f"{datetime.fromtimestamp(reset, timezone.utc):%Y-%m-%d %H:%M:%S} UTC"
    )
    return f"GitHub API rate limit reached for {path} ({exc}); it resets at {when}, and this step cannot wait for it"


def _read(open_url: Callable[..., Any], request: urllib.request.Request) -> Any:
    with open_url(request, timeout=30) as response:
        return json.load(response)


def _fetch(
    path: str,
    *,
    sleep: Sleep = time.sleep,
    opener: Callable[..., Any] | None = None,
    clock: Clock = time.monotonic,
    now: Clock = time.time,
    deadline: float | None = None,
) -> Any:
    if deadline is None:
        deadline = clock() + REQUEST_BUDGET_SECONDS
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "benchbox-theseus-release-check"}
    token = os.environ.get("GITHUB_TOKEN")
    authenticated = urllib.request.Request(
        f"{API}{path}", headers={**headers, "Authorization": f"Bearer {token}"} if token else headers
    )
    anonymous = urllib.request.Request(f"{API}{path}", headers=headers)
    open_url = opener or urllib.request.urlopen
    anonymous_tried = not token
    for attempt in range(1, ATTEMPTS + 1):
        try:
            try:
                return _read(open_url, authenticated)
            except urllib.error.HTTPError as exc:
                limited = _rate_limit_reset(exc, now()) is not None
                if anonymous_tried or not (limited or _server_error(exc)):
                    raise
                anonymous_tried = True
                try:
                    return _read(open_url, anonymous)
                except (urllib.error.URLError, TimeoutError) as fallback:
                    if limited or _rate_limit_reset(fallback, now()) is not None:
                        raise exc from fallback
                    raise
        except (urllib.error.URLError, TimeoutError) as exc:
            reset = _rate_limit_reset(exc, now())
            if reset is None:
                if attempt == ATTEMPTS or not _transient(exc):
                    raise ReleaseCheckError(f"GitHub API request {path} failed: {exc}") from exc
                delay = min(BACKOFF_SECONDS * 2 ** (attempt - 1), BACKOFF_CAP_SECONDS)
            else:
                delay = max(reset - now(), 0.0) + RESET_SLACK_SECONDS
                if attempt == ATTEMPTS or clock() + delay > deadline:
                    raise ReleaseCheckError(_rate_limit_failure(path, exc, reset)) from exc
            sleep(delay)
        except json.JSONDecodeError as exc:
            raise ReleaseCheckError(f"GitHub API request {path} failed: {exc}") from exc
    raise ReleaseCheckError(f"GitHub API request {path} failed")


def _latest_required(fetch: Fetch, repo: str, sha: str) -> dict[str, Mapping[str, Any]]:
    latest: dict[str, Mapping[str, Any]] = {}
    for name in REQUIRED_CHECKS:
        query = urllib.parse.urlencode({"check_name": name, "per_page": 100})
        for run in fetch(f"/repos/{repo}/commits/{sha}/check-runs?{query}").get("check_runs", []):
            if run.get("name") == name and run.get("id", 0) >= latest.get(name, {}).get("id", -1):
                latest[name] = run
    return latest


def _pending(latest: Mapping[str, Mapping[str, Any]]) -> list[str]:
    return [name for name in REQUIRED_CHECKS if name in latest and latest[name].get("status") != "completed"]


def _judge(
    fetch: Fetch, repo: str, sha: str, sleep: Sleep = time.sleep, clock: Clock = time.monotonic, deadline: float = 0.0
) -> tuple[list[str], bool]:
    latest = _latest_required(fetch, repo, sha)
    while _pending(latest) and clock() < deadline:
        sleep(min(PENDING_POLL_SECONDS, max(deadline - clock(), 0.0)))
        latest = _latest_required(fetch, repo, sha)
    problems = []
    for name in REQUIRED_CHECKS:
        run = latest.get(name)
        if run is None:
            problems.append(f"{name}: no check run on {sha}")
        elif run.get("status") != "completed":
            problems.append(
                f"{name}: still {run.get('status')!r} on {sha} after waiting {PENDING_WAIT_SECONDS:.0f}s for it to complete"
            )
        elif run.get("conclusion") != "success":
            problems.append(f"{name}: concluded {run.get('conclusion')!r} on {sha}")
    return problems, bool(latest)


def _tree(fetch: Fetch, repo: str, sha: str) -> str | None:
    return (fetch(f"/repos/{repo}/git/commits/{sha}").get("tree") or {}).get("sha")


def verify(
    lock: Mapping[str, Any], fetch: Fetch, sleep: Sleep = time.sleep, clock: Clock = time.monotonic
) -> list[str]:
    deadline = clock() + PENDING_WAIT_SECONDS
    repo = lock["repository"]
    sha = lock["source_commit"]
    status = fetch(f"/repos/{repo}/compare/{MAIN}...{sha}").get("status")
    if status not in REACHABLE:
        return [f"{sha} is not reachable from {repo} {MAIN} (compare status {status!r})"]
    direct, present = _judge(fetch, repo, sha, sleep, clock, deadline)
    if present or not direct:
        return direct
    evidence = list(direct)
    for pull in fetch(f"/repos/{repo}/commits/{sha}/pulls?per_page=100"):
        if not pull.get("merged_at") or pull.get("base", {}).get("ref") != MAIN:
            continue
        head = pull["head"]["sha"]
        locked_tree = _tree(fetch, repo, sha)
        head_tree = _tree(fetch, repo, head)
        if not locked_tree or locked_tree != head_tree:
            evidence.append(
                f"pull {pull.get('number')}: head {head} has tree {head_tree!r}, not the locked commit's tree {locked_tree!r}"
            )
            continue
        problems, _ = _judge(fetch, repo, head, sleep, clock, deadline)
        if not problems:
            return []
        evidence.extend(f"pull {pull.get('number')}: {item}" for item in problems)
    return evidence


def _release_tree(root: Path) -> bool:
    if (root / ".github" / "theseus-lock.json").exists() or (root / ".github" / "review.yml").exists():
        return False
    print("release tree: no Theseus lock; skipping", file=sys.stderr)
    return True


def main(
    argv: list[str],
    fetch: Fetch | None = None,
    sleep: Sleep = time.sleep,
    clock: Clock = time.monotonic,
    opener: Callable[..., Any] | None = None,
) -> int:
    fetch = fetch or partial(_fetch, sleep=sleep, opener=opener, clock=clock, deadline=clock() + REQUEST_BUDGET_SECONDS)
    root = Path(argv[1]) if len(argv) > 1 else Path.cwd()
    if _release_tree(root):
        return 0
    try:
        lock = json.loads((root / LOCK_PATH).read_text(encoding="utf-8"))
        problems = verify(lock, fetch, sleep, clock)
    except (OSError, ValueError, KeyError, ReleaseCheckError) as exc:
        lock = {}
        problems = [str(exc)]
    if problems:
        print(f"theseus release check failed for {lock.get('source_commit', 'the lock')}:", file=sys.stderr)
        for item in problems:
            print(f"  {item}", file=sys.stderr)
        return 1
    print(f"theseus {lock['source_commit']} is on {lock['repository']} {MAIN} and passed {', '.join(REQUIRED_CHECKS)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
