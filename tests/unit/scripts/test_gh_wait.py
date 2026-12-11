from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]

SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"
sys.path.insert(0, str(SCRIPTS))
SPEC = importlib.util.spec_from_file_location("gh_wait_under_test", SCRIPTS / "gh_wait.py")
assert SPEC is not None and SPEC.loader is not None
gw = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = gw
SPEC.loader.exec_module(gw)

SHA = "c" * 40
MERGE = "d" * 40


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class Github:
    def __init__(self, *replies: tuple[int, str]) -> None:
        self.replies = list(replies)
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str]) -> tuple[int, str]:
        self.calls.append(cmd)
        if cmd[:3] == ["gh", "api", "rate_limit"]:
            return 1, "no"
        return self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]


def _ok(body: object, etag: str = '"e"') -> tuple[int, str]:
    return 0, f"HTTP/2.0 200 OK\r\nEtag: {etag}\r\n\r\n{json.dumps(body)}"


def _not_modified() -> tuple[int, str]:
    return 1, 'HTTP/2.0 304 Not Modified\r\nEtag: "e"\r\n\r\n'


def _pr(state: str, merged: bool = False) -> tuple[int, str]:
    return _ok({"state": state, "merged": merged, "merge_commit_sha": MERGE if merged else None})


def _runs(*runs: dict) -> tuple[int, str]:
    return _ok({"workflow_runs": list(runs)})


def _run(github: Github, argv: list[str], clock: Clock, capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    code = gw.main(argv, env={}, run=github, sleep=clock.sleep, clock=clock.clock)
    return code, capsys.readouterr().out.strip().splitlines()[-1]


def test_waits_for_a_merge_and_reports_the_merge_commit(capsys: pytest.CaptureFixture[str]) -> None:
    clock = Clock()
    github = Github(_pr("open"), _not_modified(), _pr("closed", merged=True))

    code, last = _run(github, ["--pr", "12", "--for", "merged", "--wait-minutes", "30"], clock, capsys)

    assert (code, last) == (0, f"gh-wait: state=merged target=pr:12 sha={MERGE} conclusion=merged")
    assert clock.sleeps == [gw.pr_arm.WAIT_INTERVAL_SECONDS] * 2
    assert github.calls[1][:3] == ["gh", "api", "-i"] and "-H" in github.calls[1]


def test_a_pr_closed_without_merging_never_satisfies_for_merged(capsys: pytest.CaptureFixture[str]) -> None:
    code, last = _run(Github(_pr("closed")), ["--pr", "12", "--for", "merged"], Clock(), capsys)

    assert (code, last) == (1, "gh-wait: state=closed target=pr:12 sha= conclusion=unmerged")


def test_for_closed_accepts_either_ending(capsys: pytest.CaptureFixture[str]) -> None:
    code, last = _run(Github(_pr("closed")), ["--pr", "12", "--for", "closed"], Clock(), capsys)
    assert (code, last) == (0, "gh-wait: state=closed target=pr:12 sha= conclusion=unmerged")

    code, last = _run(Github(_pr("closed", merged=True)), ["--pr", "12", "--for", "closed"], Clock(), capsys)
    assert (code, last) == (0, f"gh-wait: state=merged target=pr:12 sha={MERGE} conclusion=merged")


def test_waits_for_a_trunk_run_to_be_listed_and_to_complete(capsys: pytest.CaptureFixture[str]) -> None:
    older = {"id": 1, "created_at": "2026-12-01T00:00:00Z", "status": "completed", "conclusion": "failure"}
    newer = {"id": 2, "created_at": "2026-12-01T01:00:00Z", "status": "completed", "conclusion": "success"}
    github = Github(_runs(), _runs({**newer, "status": "in_progress", "conclusion": None}), _runs(older, newer))

    code, last = _run(github, ["--trunk-sha", SHA, "--for", "completed"], Clock(), capsys)

    assert (code, last) == (0, f"gh-wait: state=completed target=trunk:{SHA} sha={SHA} conclusion=success")
    assert f"head_sha={SHA}" in github.calls[0][-1] and "trunk.yml" in github.calls[0][-1]


def test_wait_bound_ends_as_timeout_with_exit_2(capsys: pytest.CaptureFixture[str]) -> None:
    clock = Clock()

    code, last = _run(Github(_pr("open")), ["--pr", "12", "--for", "merged", "--wait-minutes", "7"], clock, capsys)

    assert (code, last) == (2, "gh-wait: state=timeout target=pr:12 sha= conclusion=open")
    assert sum(clock.sleeps) == pytest.approx(7 * 60)


def test_a_last_interval_shorter_than_the_poll_interval_sleeps_instead_of_spinning(
    capsys: pytest.CaptureFixture[str],
) -> None:
    clock = Clock()
    github = Github(_pr("open"))
    ticking = clock.clock

    def clock_that_moves() -> float:
        clock.now += 0.001
        return ticking()

    code = gw.main(
        ["--pr", "12", "--for", "merged", "--wait-minutes", "7"],
        env={},
        run=github,
        sleep=clock.sleep,
        clock=clock_that_moves,
    )

    assert code == 2
    assert len(github.calls) <= 4
    capsys.readouterr()


def test_rate_limit_and_server_errors_back_off_then_succeed(capsys: pytest.CaptureFixture[str]) -> None:
    clock = Clock()
    github = Github(
        (1, "gh: API rate limit exceeded (HTTP 403)"),
        (1, "gh: HTTP 503 Service Unavailable"),
        _pr("closed", merged=True),
    )

    code, last = _run(github, ["--pr", "12", "--for", "merged"], clock, capsys)

    assert code == 0 and last.startswith("gh-wait: state=merged")
    assert clock.sleeps == [gw.gh_transient.SECONDARY_LIMIT_SECONDS, gw.gh_transient.BACKOFF_SECONDS[1]]


def test_a_rate_limit_that_outlasts_the_wait_ends_as_transient(capsys: pytest.CaptureFixture[str]) -> None:
    clock = Clock()
    github = Github((1, "gh: API rate limit exceeded (HTTP 403)\nRetry-After: 9999"))

    code, last = _run(github, ["--pr", "12", "--for", "merged", "--wait-minutes", "1"], clock, capsys)

    assert code == 4
    assert last.startswith("gh-wait: state=transient target=pr:12 ")
    assert sum(clock.sleeps) <= 60.0


def test_a_permanent_failure_is_an_error_not_a_retry(capsys: pytest.CaptureFixture[str]) -> None:
    github = Github((1, "gh: Not Found (HTTP 404)"))

    code, last = _run(github, ["--pr", "999", "--for", "merged"], Clock(), capsys)

    assert code == 1 and last.startswith("gh-wait: state=error target=pr:999 ")
    assert len(github.calls) == 1


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--pr", "12"],
        ["--pr", "12", "--for", "completed"],
        ["--pr", "x", "--for", "merged"],
        ["--trunk-sha", "abc", "--for", "completed"],
        ["--trunk-sha", SHA, "--for", "merged"],
        ["--pr", "12", "--trunk-sha", SHA, "--for", "merged"],
        ["--pr", "12", "--for", "bogus"],
        ["--pr", "12", "--for", "merged", "--repo", "o/r/../../x"],
        ["--pr", "12", "--for", "merged", "--wait-minutes", "0"],
        ["--pr", "12", "--for", "merged", "--wait-minutes", "121"],
    ],
)
def test_bad_arguments_end_with_an_error_line(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    github = Github(_pr("open"))

    code, last = _run(github, argv, Clock(), capsys)

    assert code == 1 and last.startswith("gh-wait: state=error target=none ")
    assert github.calls == []
