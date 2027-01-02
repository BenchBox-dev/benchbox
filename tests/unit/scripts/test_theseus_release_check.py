from __future__ import annotations

import io
import json
import urllib.error
import urllib.parse
from email.message import Message
from pathlib import Path
from typing import Any

import pytest
import theseus_release_check as check

pytestmark = [pytest.mark.unit, pytest.mark.fast]

LOCK = {"repository": "owner/engine", "source_commit": "a" * 40}
PR_HEAD = "b" * 40


def runs(*pairs: tuple[str, str | None], start: int = 1) -> dict[str, Any]:
    return {
        "check_runs": [
            {"id": start + i, "name": n, "status": "completed" if c else "in_progress", "conclusion": c}
            for i, (n, c) in enumerate(pairs)
        ]
    }


GREEN = runs(*((name, "success") for name in check.REQUIRED_CHECKS))
EMPTY: dict[str, Any] = {"check_runs": []}


def named(payload: dict[str, Any], path: str) -> dict[str, Any]:
    names = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query).get("check_name")
    if not names:
        return {"check_runs": payload["check_runs"][:100]}
    return {"check_runs": [run for run in payload["check_runs"] if run["name"] == names[0]]}


def api(routes: dict[str, Any]):
    seen: list[str] = []

    def fetch(path: str) -> Any:
        seen.append(path)
        payload = routes[path.split("?")[0]]
        return named(payload, path) if "/check-runs" in path else payload

    fetch.seen = seen
    return fetch


TREE = "c" * 40


def routes(
    *, status="behind", direct=GREEN, pulls=(), pr_runs=EMPTY, locked_tree=TREE, head_tree=TREE
) -> dict[str, Any]:
    repo = "/repos/owner/engine"
    return {
        f"{repo}/compare/main...{'a' * 40}": {"status": status},
        f"{repo}/commits/{'a' * 40}/check-runs": direct,
        f"{repo}/commits/{'a' * 40}/pulls": list(pulls),
        f"{repo}/commits/{PR_HEAD}/check-runs": pr_runs,
        f"{repo}/git/commits/{'a' * 40}": {"tree": {"sha": locked_tree}},
        f"{repo}/git/commits/{PR_HEAD}": {"tree": {"sha": head_tree}},
    }


def pull(merged_at="2026-01-01T00:00:00Z", base="main") -> dict[str, Any]:
    return {"number": 7, "merged_at": merged_at, "base": {"ref": base}, "head": {"sha": PR_HEAD}}


@pytest.mark.parametrize("status", ["identical", "behind"])
def test_a_main_ancestor_with_green_checks_on_the_commit_passes(status: str) -> None:
    assert check.verify(LOCK, api(routes(status=status))) == []


@pytest.mark.parametrize("status", ["ahead", "diverged"])
def test_a_commit_not_on_main_fails_before_any_check_is_read(status: str) -> None:
    fetch = api(routes(status=status))

    problems = check.verify(LOCK, fetch)

    assert len(problems) == 1 and "not reachable" in problems[0]
    assert len(fetch.seen) == 1


def test_a_failed_required_check_on_the_commit_fails_without_the_pull_fallback() -> None:
    bad = runs(
        ("test (py3.11)", "success"), ("test (py3.13)", "failure"), ("build and installed-wheel smoke", "success")
    )
    fetch = api(routes(direct=bad, pulls=[pull()], pr_runs=GREEN))

    problems = check.verify(LOCK, fetch)

    assert problems == [f"test (py3.13): concluded 'failure' on {'a' * 40}"]
    assert not any("pulls" in path for path in fetch.seen)


def test_a_rerun_that_succeeded_supersedes_an_earlier_failure() -> None:
    reran = runs(
        ("test (py3.11)", "failure"),
        ("test (py3.13)", "success"),
        ("build and installed-wheel smoke", "success"),
        ("test (py3.11)", "success"),
    )

    assert check.verify(LOCK, api(routes(direct=reran))) == []


def test_unrelated_check_runs_on_the_commit_leave_the_pull_head_fallback_open() -> None:
    other = runs(("lint", "success"))

    problems = check.verify(LOCK, api(routes(direct=other, pulls=[pull()], pr_runs=GREEN)))

    assert problems == []


def test_a_merged_pull_request_head_supplies_the_checks_when_the_commit_has_none() -> None:
    assert check.verify(LOCK, api(routes(direct=EMPTY, pulls=[pull()], pr_runs=GREEN))) == []


def test_pull_head_checks_that_failed_are_reported_with_the_pull_number() -> None:
    bad = runs(*((name, "cancelled") for name in check.REQUIRED_CHECKS))

    problems = check.verify(LOCK, api(routes(direct=EMPTY, pulls=[pull()], pr_runs=bad)))

    assert any(item.startswith("pull 7: test (py3.11): concluded 'cancelled'") for item in problems)


@pytest.mark.parametrize("pr", [pull(merged_at=None), pull(base="release")])
def test_unmerged_or_off_main_pull_requests_are_ignored(pr: dict[str, Any]) -> None:
    problems = check.verify(LOCK, api(routes(direct=EMPTY, pulls=[pr], pr_runs=GREEN)))

    assert problems
    assert all(not item.startswith("pull") for item in problems)


def test_no_evidence_anywhere_fails() -> None:
    assert check.verify(LOCK, api(routes(direct=EMPTY))) != []


def test_main_exit_codes_follow_the_decision(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github" / "theseus-lock.json").write_text(json.dumps(LOCK), encoding="utf-8")

    assert check.main(["x", str(tmp_path)], api(routes())) == 0
    assert check.main(["x", str(tmp_path)], api(routes(status="ahead"))) == 1
    assert "not reachable" in capsys.readouterr().err


def test_an_api_failure_is_a_refusal_not_a_crash(tmp_path: Path) -> None:
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github" / "theseus-lock.json").write_text(json.dumps(LOCK), encoding="utf-8")

    def down(path: str) -> Any:
        raise check.ReleaseCheckError("offline")

    assert check.main(["x", str(tmp_path)], down) == 1


def _http_error(code: int, headers: dict[str, str] | None = None) -> urllib.error.HTTPError:
    message = Message()
    for name, value in (headers or {}).items():
        message[name] = value
    return urllib.error.HTTPError("https://api.github.com/x", code, "error", message, None)


class _Response(io.BytesIO):
    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def test_a_transient_server_error_is_retried_with_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    outcomes: list[Any] = [_http_error(500), _http_error(502), _Response(b'{"ok": true}')]
    sleeps: list[float] = []

    def opener(request: Any, timeout: float) -> Any:
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    assert check._fetch("/x", sleep=sleeps.append, opener=opener) == {"ok": True}
    assert sleeps == [check.BACKOFF_SECONDS, check.BACKOFF_SECONDS * 2]


def test_a_client_error_is_not_retried_and_persistent_server_errors_give_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    calls: list[int] = []

    def not_found(request: Any, timeout: float) -> Any:
        calls.append(1)
        raise _http_error(404)

    with pytest.raises(check.ReleaseCheckError, match="404"):
        check._fetch("/x", sleep=lambda _: None, opener=not_found)
    assert len(calls) == 1

    def down(request: Any, timeout: float) -> Any:
        calls.append(1)
        raise _http_error(503)

    with pytest.raises(check.ReleaseCheckError, match="503"):
        check._fetch("/x", sleep=lambda _: None, opener=down)
    assert len(calls) == 1 + check.ATTEMPTS


def test_the_backoff_is_capped_and_spans_about_a_minute(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    sleeps: list[float] = []

    def down(request: Any, timeout: float) -> Any:
        raise _http_error(500)

    with pytest.raises(check.ReleaseCheckError, match="500"):
        check._fetch("/x", sleep=sleeps.append, opener=down)
    assert len(sleeps) == check.ATTEMPTS - 1
    assert max(sleeps) == check.BACKOFF_CAP_SECONDS
    assert 45 <= sum(sleeps) <= 120


def _authorizations(outcomes: list[Any]) -> tuple[list[Any], Any]:
    seen: list[Any] = []

    def opener(request: Any, timeout: float) -> Any:
        seen.append(request.get_header("Authorization"))
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return seen, opener


def test_a_server_error_with_a_token_is_retried_once_unauthenticated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "secret")
    seen, opener = _authorizations([_http_error(500), _Response(b'{"ok": true}')])
    sleeps: list[float] = []
    assert check._fetch("/x", sleep=sleeps.append, opener=opener) == {"ok": True}
    assert seen == ["Bearer secret", None]
    assert sleeps == []


def test_the_unauthenticated_retry_happens_once_per_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "secret")
    seen, opener = _authorizations([_http_error(500)] * (check.ATTEMPTS + 1))
    with pytest.raises(check.ReleaseCheckError, match="500"):
        check._fetch("/x", sleep=lambda _: None, opener=opener)
    assert seen.count(None) == 1
    assert len(seen) == check.ATTEMPTS + 1


def test_a_client_error_with_a_token_is_neither_retried_nor_tried_unauthenticated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "secret")
    seen, opener = _authorizations([_http_error(403)])
    with pytest.raises(check.ReleaseCheckError, match="403"):
        check._fetch("/x", sleep=lambda _: None, opener=opener)
    assert seen == ["Bearer secret"]


EPOCH = 1_800_000_000


def _exhausted(resets_in: float) -> urllib.error.HTTPError:
    return _http_error(403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(EPOCH + resets_in))})


def _limited_fetch(outcomes: list[Any], *, budget: float = 600.0) -> tuple[list[Any], Clock, Any]:
    seen, opener = _authorizations(outcomes)
    clock = Clock()

    def fetch() -> Any:
        return check._fetch(
            "/x",
            sleep=clock.sleep,
            opener=opener,
            clock=clock,
            now=lambda: EPOCH + clock.now - 1000.0,
            deadline=1000.0 + budget,
        )

    return seen, clock, fetch


def test_a_rate_limited_403_is_answered_by_the_anonymous_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "secret")
    seen, clock, fetch = _limited_fetch([_exhausted(120), _Response(b'{"ok": true}')])

    assert fetch() == {"ok": True}
    assert seen == ["Bearer secret", None]
    assert clock.sleeps == []


@pytest.mark.parametrize("anonymous", [_exhausted(3000), _http_error(403), _http_error(500)])
def test_a_rate_limited_403_waits_for_its_own_reset_when_the_anonymous_request_fails(
    monkeypatch: pytest.MonkeyPatch, anonymous: urllib.error.HTTPError
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "secret")
    seen, clock, fetch = _limited_fetch([_exhausted(120), anonymous, _Response(b'{"ok": true}')])

    assert fetch() == {"ok": True}
    assert seen == ["Bearer secret", None, "Bearer secret"]
    assert clock.sleeps == [120 + check.RESET_SLACK_SECONDS]


@pytest.mark.parametrize("code", [403, 429])
def test_a_retry_after_header_sets_the_wait(monkeypatch: pytest.MonkeyPatch, code: int) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    _, clock, fetch = _limited_fetch([_http_error(code, {"Retry-After": "60"}), _Response(b'{"ok": true}')])

    assert fetch() == {"ok": True}
    assert clock.sleeps == [60 + check.RESET_SLACK_SECONDS]


def test_a_403_with_allowance_left_fails_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "secret")
    seen, clock, fetch = _limited_fetch([_http_error(403, {"X-RateLimit-Remaining": "12"})])

    with pytest.raises(check.ReleaseCheckError, match="403"):
        fetch()
    assert seen == ["Bearer secret"]
    assert clock.sleeps == []


def test_a_rate_limit_that_resets_after_the_step_ends_fails_naming_the_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "secret")
    seen, clock, fetch = _limited_fetch([_exhausted(900), _exhausted(900)])

    with pytest.raises(check.ReleaseCheckError, match="rate limit.*resets at 2027-01-15 08:15:00 UTC"):
        fetch()
    assert seen == ["Bearer secret", None]
    assert clock.sleeps == []


def test_a_rate_limit_that_never_lifts_gives_up_without_an_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    seen, clock, fetch = _limited_fetch([_exhausted(0) for _ in range(check.ATTEMPTS)])

    with pytest.raises(check.ReleaseCheckError, match="rate limit"):
        fetch()
    assert len(seen) == check.ATTEMPTS
    assert sum(clock.sleeps) < 600


def test_the_waits_of_separate_requests_share_one_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github" / "theseus-lock.json").write_text(json.dumps(LOCK), encoding="utf-8")
    clock = Clock()
    limited = _http_error(403, {"Retry-After": "700"})
    _, opener = _authorizations([limited, _Response(b'{"status": "behind"}'), limited])
    monkeypatch.setattr(check.urllib.request, "urlopen", opener)

    assert check.main(["x", str(tmp_path)], sleep=clock.sleep, clock=clock) == 1
    assert clock.sleeps == [pytest.approx(700 + check.RESET_SLACK_SECONDS, abs=5)]
    assert "rate limit" in capsys.readouterr().err


def test_every_required_check_failed_on_the_commit_refuses_despite_a_green_pull_head() -> None:
    bad = runs(*((name, "failure") for name in check.REQUIRED_CHECKS))

    problems = check.verify(LOCK, api(routes(direct=bad, pulls=[pull()], pr_runs=GREEN)))

    assert len(problems) == len(check.REQUIRED_CHECKS)
    assert all("concluded 'failure'" in item for item in problems)


def test_a_mixed_result_on_the_commit_refuses_despite_a_green_pull_head() -> None:
    mixed = runs(("test (py3.11)", "success"), ("test (py3.13)", "failure"))

    problems = check.verify(LOCK, api(routes(direct=mixed, pulls=[pull()], pr_runs=GREEN)))

    assert any("test (py3.13)" in item for item in problems)
    assert any("build and installed-wheel smoke: no check run" in item for item in problems)


def test_no_runs_on_the_commit_and_no_merged_pull_refuses() -> None:
    assert check.verify(LOCK, api(routes(direct=EMPTY, pulls=[pull(merged_at=None)], pr_runs=GREEN))) != []
    assert check.verify(LOCK, api(routes(direct=EMPTY, pulls=[], pr_runs=GREEN))) != []


def test_a_pull_head_with_a_different_tree_than_the_locked_commit_is_refused_despite_green_checks() -> None:
    fetch = api(routes(direct=EMPTY, pulls=[pull()], pr_runs=GREEN, head_tree="d" * 40))

    problems = check.verify(LOCK, fetch)

    assert any(item.startswith("pull 7: head") and "not the locked commit's tree" in item for item in problems)
    assert not any("check-runs" in path and PR_HEAD in path for path in fetch.seen)


def test_a_locked_commit_with_no_readable_tree_refuses_the_pull_fallback() -> None:
    fetch = api(routes(direct=EMPTY, pulls=[pull()], pr_runs=GREEN, locked_tree="", head_tree=""))

    assert check.verify(LOCK, fetch) != []


def test_required_checks_past_the_first_hundred_check_runs_are_found() -> None:
    noise = runs(*(("review-gate", "success") for _ in range(100)))["check_runs"]
    crowded = {"check_runs": noise + runs(*((n, "success") for n in check.REQUIRED_CHECKS), start=101)["check_runs"]}

    assert check.verify(LOCK, api(routes(direct=crowded))) == []


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def sequenced(first: dict[str, Any], *later: dict[str, Any]) -> Any:
    payloads = [first, *later]
    rounds: dict[str, int] = {}
    base = api(routes())

    def fetch(path: str) -> Any:
        if "/check-runs" in path:
            name = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)["check_name"][0]
            index = rounds.get(name, 0)
            rounds[name] = index + 1
            return named(payloads[min(index, len(payloads) - 1)], path)
        return base(path)

    fetch.rounds = rounds
    return fetch


PENDING = runs(("test (py3.11)", "success"), ("test (py3.13)", None), ("build and installed-wheel smoke", "success"))


def test_a_check_in_progress_that_then_succeeds_passes_after_waiting() -> None:
    clock = Clock()
    fetch = sequenced(PENDING, PENDING, GREEN)

    assert check.verify(LOCK, fetch, clock.sleep, clock) == []
    assert set(fetch.rounds.values()) == {3}
    assert clock.sleeps == [check.PENDING_POLL_SECONDS] * 2


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "skipped"])
def test_a_check_that_concludes_unsuccessfully_after_waiting_fails_naming_the_conclusion(conclusion: str) -> None:
    clock = Clock()
    ended = runs(
        ("test (py3.11)", "success"), ("test (py3.13)", conclusion), ("build and installed-wheel smoke", "success")
    )

    problems = check.verify(LOCK, sequenced(PENDING, ended), clock.sleep, clock)

    assert problems == [f"test (py3.13): concluded {conclusion!r} on {'a' * 40}"]


def test_a_missing_required_run_fails_without_waiting() -> None:
    clock = Clock()
    partial = runs(("test (py3.11)", "success"), ("test (py3.13)", "success"))

    problems = check.verify(LOCK, sequenced(partial), clock.sleep, clock)

    assert problems == [f"build and installed-wheel smoke: no check run on {'a' * 40}"]
    assert clock.sleeps == []


def test_a_run_that_never_completes_fails_after_the_bound_naming_the_pending_checks() -> None:
    clock = Clock()
    stuck = runs(("test (py3.11)", None), ("test (py3.13)", "success"), ("build and installed-wheel smoke", None))

    problems = check.verify(LOCK, sequenced(stuck), clock.sleep, clock)

    assert len(problems) == 2
    assert problems[0].startswith("test (py3.11): still 'in_progress'")
    assert problems[1].startswith("build and installed-wheel smoke: still 'in_progress'")
    assert sum(clock.sleeps) == check.PENDING_WAIT_SECONDS
    assert clock.now == 1000.0 + check.PENDING_WAIT_SECONDS


def test_the_wait_is_shared_across_the_commit_and_the_pull_head() -> None:
    clock = Clock()
    stuck = runs(("test (py3.11)", None))
    base = api(routes(direct=stuck, pulls=[pull()], pr_runs=stuck))

    check.verify(LOCK, base, clock.sleep, clock)

    assert sum(clock.sleeps) == check.PENDING_WAIT_SECONDS


def test_every_workflow_step_running_the_check_outlasts_the_wait_within_its_job() -> None:
    import re

    root = Path(__file__).resolve().parents[3] / ".github" / "workflows"
    wait_minutes = check.PENDING_WAIT_SECONDS / 60
    found = 0
    for workflow in sorted(root.glob("*.yml")):
        text = workflow.read_text(encoding="utf-8")
        for job in re.split(r"(?m)^  (?=[A-Za-z0-9_-]+:\s*$)", text)[1:]:
            if "scripts/theseus_release_check.py" not in job:
                continue
            found += 1
            job_timeout = int(re.search(r"(?m)^    timeout-minutes: (\d+)", job).group(1))
            step = job[job.index("scripts/theseus_release_check.py") :]
            step_timeout = int(re.search(r"(?m)^        timeout-minutes: (\d+)", step).group(1))
            assert step_timeout > wait_minutes, workflow.name
            assert job_timeout > step_timeout, workflow.name
    assert found == 4


def test_the_longer_job_timeout_is_not_a_longer_test_budget() -> None:
    import re

    root = Path(__file__).resolve().parents[3] / ".github" / "workflows"
    test_steps = {
        "ci.yml": ("Run medium tests for changed paths", "Run medium speed tier"),
        "trunk.yml": ("Run medium speed tier",),
        "trunk-coverage.yml": ("Run medium speed tier",),
        "nightly-v2.yml": ("Run core integration tests", "Run table-format integration tests"),
    }
    for name, steps in test_steps.items():
        text = (root / name).read_text(encoding="utf-8")
        job = next(
            j for j in re.split(r"(?m)^  (?=[A-Za-z0-9_-]+:\s*$)", text) if "scripts/theseus_release_check.py" in j
        )
        job_timeout = int(re.search(r"(?m)^    timeout-minutes: (\d+)", job).group(1))
        wait_minutes = int(check.PENDING_WAIT_SECONDS // 60)
        for step in steps:
            body = job[job.index(f"      - name: {step}\n") :].split("\n      - name:", 2)[0]
            assert (
                int(re.search(r"(?m)^        timeout-minutes: (\d+)", body).group(1)) <= job_timeout - wait_minutes - 5
            ), (
                name,
                step,
            )
