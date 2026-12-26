from __future__ import annotations

import functools
import json
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "scripts"))
import pr_arm
import pr_stale_base

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO = "BenchBox-dev/BenchBox"
HEAD = "a" * 40
SINCE = "2026-11-11T10:00:00Z"
SHA_NEW = "1" * 40
SHA_OLD = "2" * 40


class FakeGh:
    def __init__(
        self,
        *,
        since: str | None = SINCE,
        commits: list[str] | None = None,
        pr_files: list[str] | None = None,
        commit_files: dict[str, list[str]] | None = None,
        renames: dict[str, str] | None = None,
        fail: str | None = None,
        reopen_codes: list[int] | None = None,
    ) -> None:
        self.since = since
        self.commits = commits if commits is not None else [SHA_NEW]
        self.pr_files = pr_files or []
        self.commit_files = commit_files or {}
        self.renames = renames or {}
        self.fail = fail
        self.reopen_codes = reopen_codes or [0]
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str]) -> tuple[int, str]:
        self.calls.append(cmd)
        last = cmd[-1]
        if cmd[:3] == ["gh", "pr", "close"]:
            return 0, ""
        if cmd[:3] == ["gh", "pr", "reopen"]:
            return (self.reopen_codes.pop(0), "") if len(self.reopen_codes) > 1 else (self.reopen_codes[0], "boom")
        if self.fail and self.fail in last:
            return 1, "gh: HTTP 502"
        if "/actions/workflows/ci.yml/runs" in last:
            return 0, "" if self.since is None else f"91\tcompleted\tsuccess\t{self.since}\n"
        if "/issues/7/events" in last or "/actions/runs/91/jobs?" in last:
            return 0, ""
        if "/commits?sha=develop" in last:
            assert f"since={self.since}" in last
            return 0, "\n".join(self.commits)
        if last.endswith("/pulls/7/files"):
            return 0, self.listing(cmd, self.pr_files)
        if "/commits/" in last:
            return 0, self.listing(cmd, self.commit_files[last.rsplit("/", 1)[1]])
        raise AssertionError(f"unexpected command {cmd}")

    def listing(self, cmd: list[str], files: list[str]) -> str:
        reads_old_names = any("previous_filename" in part for part in cmd)
        return "\n".join([*files, *(self.renames[name] for name in files if reads_old_names and name in self.renames)])

    def refreshed(self) -> list[list[str]]:
        return [call for call in self.calls if call[:3] in (["gh", "pr", "close"], ["gh", "pr", "reopen"])]


def _refusals(gh: FakeGh) -> list[str]:
    return pr_stale_base.stale_base_refusals(gh, REPO, 7, HEAD, "develop")


def test_a_pr_without_a_ci_run_is_refused_without_refreshing_ci() -> None:
    gh = FakeGh(since=None)
    reasons = _refusals(gh)
    assert "cannot be established" in reasons[0]
    assert gh.refreshed() == []


def test_no_develop_commits_after_the_tested_base_allows_arming() -> None:
    gh = FakeGh(commits=[])
    assert _refusals(gh) == []
    assert gh.refreshed() == []


@pytest.mark.parametrize("linked", ["benchbox/helper.py", "tests/conftest.py", "pytest.ini"])
def test_a_develop_change_linked_only_by_import_or_test_config_allows_arming(linked: str) -> None:
    gh = FakeGh(pr_files=["tests/test_a.py"], commit_files={SHA_NEW: [linked]})
    assert _refusals(gh) == []
    assert gh.refreshed() == []


def test_a_develop_change_to_a_file_the_pr_changes_refuses_and_starts_fresh_ci() -> None:
    gh = FakeGh(pr_files=["benchbox/core.py"], commit_files={SHA_NEW: ["benchbox/core.py", "examples/x.md"]})
    reasons = _refusals(gh)
    assert len(reasons) == 1
    assert "benchbox/core.py" in reasons[0]
    assert "waiting for full CI run" in reasons[0]
    assert gh.refreshed() == [
        ["gh", "pr", "close", "7", "--repo", REPO],
        ["gh", "pr", "reopen", "7", "--repo", REPO],
    ]


def test_an_overlap_in_an_older_develop_commit_is_found() -> None:
    gh = FakeGh(
        commits=[SHA_NEW, SHA_OLD],
        pr_files=["benchbox/core.py"],
        commit_files={SHA_NEW: ["examples/x.md"], SHA_OLD: ["benchbox/core.py"]},
    )
    assert "benchbox/core.py" in _refusals(gh)[0]


@pytest.mark.parametrize(
    ("pr_file", "develop_file"), [("benchbox/new.py", "benchbox/old.py"), ("benchbox/old.py", "benchbox/new.py")]
)
def test_a_rename_on_either_side_counts_as_changing_the_old_file(pr_file: str, develop_file: str) -> None:
    gh = FakeGh(
        pr_files=[pr_file],
        commit_files={SHA_NEW: [develop_file]},
        renames={"benchbox/new.py": "benchbox/old.py"},
    )
    assert "benchbox/old.py" in _refusals(gh)[0]


def test_too_many_develop_commits_refuse_as_unbounded() -> None:
    gh = FakeGh(commits=[f"{n:040d}" for n in range(pr_stale_base.DEVELOP_COMMIT_LIMIT)])
    reasons = _refusals(gh)
    assert "too many to compare" in reasons[0]
    assert len(gh.refreshed()) == 2


def test_a_reopen_that_keeps_failing_is_reported_with_the_manual_step() -> None:
    gh = FakeGh(pr_files=["benchbox/core.py"], commit_files={SHA_NEW: ["benchbox/core.py"]}, reopen_codes=[1])
    reasons = _refusals(gh)
    assert "gh pr reopen 7" in reasons[0]


@pytest.mark.parametrize("fail", ["/actions/workflows/", "/commits?sha=", "/pulls/7/files", f"/commits/{SHA_NEW}"])
def test_an_unreadable_listing_fails_closed(fail: str) -> None:
    gh = FakeGh(pr_files=["benchbox/core.py"], commit_files={SHA_NEW: ["benchbox/core.py"]}, fail=fail)
    with pytest.raises(Exception, match="cannot .*HTTP 502") as raised:
        _refusals(gh)
    assert type(raised.value).__name__ == "LandingError"
    assert gh.refreshed() == []


WORKFLOW = """
jobs:
  paths: {}
  code-test:
    name: code-test (shard ${{ matrix.shard }})
    needs: paths
  core:
    needs: [code-test]
  tooling:
    needs: paths
  uat:
    name: UAT slice (advisory)
    needs: paths
"""
SHARED = "benchbox/core.py"
UNRELATED = "examples/x.md"
MINUTE = 60


def _stamp(second: float) -> str:
    return f"2026-11-11T{10 + int(second) // 3600:02}:{int(second) // 60 % 60:02}:{int(second) % 60:02}Z"


@dataclass
class Run:
    run_id: int
    created: float
    conclusion: str = ""
    core: str = ""
    listed: bool = True
    jobs: str = "in_progress\t\tUAT slice (advisory)"
    tooling: str | None = None

    def required(self) -> list[tuple[str, str, str]]:
        states = {"core": self.core, "tooling": self.core if self.tooling is None else self.tooling}
        return [
            (name, state, "") if state in ("queued", "in_progress") else (name, "completed", state)
            for name, state in states.items()
            if state
        ]

    def finish(self, conclusion: str) -> None:
        self.conclusion = self.core = conclusion

    def row(self) -> str:
        status = "completed" if self.conclusion else "in_progress"
        return f"{self.run_id}\t{status}\t{self.conclusion}\t{_stamp(self.created)}"


class LiveGh:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = 0.0
        self.runs = [Run(91, 0)]
        self.develop: list[tuple[float, str]] = []
        self.reopened: list[float] = []
        self.merged: list[float] = []
        self.plan: list[tuple[float, object]] = []
        self.starts_runs = True
        self.rows: list[str] | None = None
        self.workflow: str | None = WORKFLOW
        self.views = 0
        monkeypatch.setattr(pr_arm.pr_landing, "live_run", self)
        monkeypatch.setattr(pr_arm, "trunk_gate_refusal", lambda *_a, **_k: None)
        monkeypatch.setattr(
            pr_arm,
            "arm",
            functools.partial(
                pr_arm.arm,
                unpublished=lambda _checkout: [],
                threads=lambda *_a: [],
                gate=lambda *_a: [],
                batch=lambda *_a: [],
            ),
        )
        monkeypatch.setattr(
            pr_arm, "arm_waiting", functools.partial(pr_arm.arm_waiting, clock=lambda: self.now, sleep=self.sleep)
        )

    def at(self, minute: float, action) -> None:
        self.plan.append((minute * MINUTE, action))

    def develop_changes(self, minute: float, path: str) -> None:
        self.at(minute, lambda: self.develop.append((self.now, path)))

    def newest_finishes(self, minute: float, conclusion: str) -> None:
        self.at(minute, lambda: self.runs[-1].finish(conclusion))

    def sleep(self, seconds: float) -> None:
        end = self.now + seconds
        for due, action in sorted((item for item in self.plan if item[0] <= end), key=lambda item: item[0]):
            self.now = due
            action()
        self.plan = [item for item in self.plan if item[0] > end]
        self.now = end

    def reopen(self) -> None:
        self.reopened.append(self.now)
        if not self.starts_runs:
            return
        for run in self.runs:
            if not run.conclusion:
                run.finish("cancelled")
        self.runs.append(Run(self.runs[-1].run_id + 1, self.now + 2))

    def checks(self) -> str:
        found = [(run.run_id, run.created, *check) for run in self.runs for check in run.required()]
        found += [(500, 0, "hold", "completed", "success"), (501, 0, "verify", "completed", "skipped")]
        return "\n".join(
            json.dumps(
                {
                    "id": run_id,
                    "name": name,
                    "status": status,
                    "conclusion": conclusion or None,
                    "started_at": _stamp(created),
                    "details_url": f"https://github.com/{REPO}/actions/runs/{run_id}/job/1",
                    "head_sha": HEAD,
                    "check_suite": {"id": run_id},
                }
            )
            for run_id, created, name, status, conclusion in found
        )

    def pull_request(self, action: str) -> tuple[int, str]:
        if action == "view":
            self.views += 1
            view = {"number": 7, "state": "OPEN", "isDraft": False, "labels": [], "reviewDecision": ""}
            view |= {"headRefOid": HEAD, "baseRefName": "develop", "mergeable": "MERGEABLE"}
            return 0, json.dumps(view | {"mergeStateStatus": "CLEAN"})
        if action == "reopen":
            self.reopen()
        elif action == "merge":
            self.merged.append(self.now)
        else:
            assert action == "close"
        return 0, ""

    def __call__(self, cmd: list[str]) -> tuple[int, str]:
        last = cmd[-1]
        if cmd == ["git", "rev-parse", "HEAD"]:
            return 0, HEAD
        if cmd == ["git", "show", f"{HEAD}:.github/workflows/ci.yml"]:
            return (128, "fatal: bad revision") if self.workflow is None else (0, self.workflow)
        if cmd[:2] == ["gh", "pr"]:
            return self.pull_request(cmd[2])
        if cmd[:3] == ["gh", "run", "download"]:
            Path(cmd[cmd.index("-D") + 1], "fast-duration-verdict.json").write_text(
                '{"verdict": "pass"}', encoding="utf-8"
            )
            return 0, ""
        if "/rules/branches/" in last:
            return 0, "core\ntooling\nhold\nverify\nreview-gate"
        if "/check-runs?" in last:
            return 0, self.checks()
        if "/statuses?" in last:
            return 0, "review-gate\tsuccess\tbenchbox-review[bot]\tBot\t"
        if "/actions/runs?head_sha=" in last:
            return 0, "500\n501"
        if "/actions/artifacts?" in last:
            return 0, "\n".join(f"{run.run_id} {HEAD}" for run in reversed(self.runs) if run.core == "success")
        if "/actions/runs/" in last:
            run = next(run for run in self.runs if run.run_id == int(last.split("/actions/runs/")[1].split("/")[0]))
            if "/jobs?" in last:
                required = [f"{status}\t{conclusion}\t{name}" for name, status, conclusion in run.required()]
                return 0, "\n".join([run.jobs, *required])
            return 0, "completed" if run.conclusion else "in_progress"
        if "/actions/workflows/ci.yml/runs" in last:
            if ".workflow_runs[].status" in cmd:
                return 0, "\n".join(run.row().split("\t")[1] for run in self.runs)
            return 0, "\n".join(self.rows or [run.row() for run in self.runs if run.listed])
        if "/issues/7/events" in last:
            return 0, "\n".join(map(_stamp, self.reopened))
        if "/commits?sha=develop" in last:
            since = last.split("since=")[1].split("&")[0]
            return 0, "\n".join(f"{n:040x}" for n, (when, _) in enumerate(self.develop) if _stamp(when) >= since)
        if last.endswith("/pulls/7/files"):
            return 0, SHARED
        if "/commits/" in last:
            return 0, self.develop[int(last.rsplit("/", 1)[1], 16)][1]
        raise AssertionError(f"unexpected command {cmd}")


@pytest.fixture
def live(monkeypatch: pytest.MonkeyPatch) -> LiveGh:
    return LiveGh(monkeypatch)


def _pr_arm(wait: int | None = None) -> int:
    return pr_arm.main(["--pr", "7", "--repo", REPO, *(["--wait-minutes", str(wait)] if wait else [])], env={})


def test_a_shared_change_while_the_first_run_is_going_starts_one_refresh_at_once(
    live: LiveGh, capsys: pytest.CaptureFixture[str]
) -> None:
    live.now = 5 * MINUTE
    live.develop = [(4 * MINUTE, SHARED)]
    assert _pr_arm() == 2
    assert live.reopened == [5 * MINUTE]
    assert "outcome: waiting:" in capsys.readouterr().out


def test_a_wait_starts_the_refresh_during_the_first_run_and_arms_once_it_passes(live: LiveGh) -> None:
    live.develop_changes(4, SHARED)
    live.newest_finishes(40, "success")
    assert _pr_arm(60) == 0
    assert live.reopened == [6 * MINUTE]
    assert [run.conclusion for run in live.runs] == ["cancelled", "success"]
    assert live.merged == [42 * MINUTE]


@pytest.mark.parametrize(("second", "refreshes"), [(SHARED, 2), (UNRELATED, 1)])
def test_develop_moving_twice_runs_one_refresh_at_a_time(live: LiveGh, second: str, refreshes: int) -> None:
    live.develop_changes(4, SHARED)
    live.develop_changes(10, second)
    live.newest_finishes(31, "success")
    live.newest_finishes(61, "success")
    assert _pr_arm(90) == 0
    assert live.reopened == [6 * MINUTE, 33 * MINUTE][:refreshes]
    assert [run.conclusion for run in live.runs] == ["cancelled", "success", "success"][: refreshes + 1]
    assert live.merged == [[33 * MINUTE], [63 * MINUTE]][refreshes - 1]


def test_a_second_shared_change_never_cancels_the_refresh_that_is_running(live: LiveGh) -> None:
    live.runs[0].finish("success")
    live.develop = [(MINUTE, SHARED)]
    live.now = 2 * MINUTE
    live.develop_changes(3, SHARED)
    live.newest_finishes(31, "success")
    live.newest_finishes(61, "success")
    assert _pr_arm(90) == 0
    assert live.reopened == [2 * MINUTE, 32 * MINUTE]
    assert [run.conclusion for run in live.runs] == ["success", "success", "success"]
    assert live.merged == [62 * MINUTE]


STATES = ["", "queued", "in_progress", "success", "failure", "cancelled", "skipped", "neutral", "timed_out"]


@pytest.mark.parametrize("older", ["success", "failure", "cancelled"])
@pytest.mark.parametrize("ended", [False, True], ids=["unfinished", "ended"])
@pytest.mark.parametrize("state", STATES, ids=[state or "absent" for state in STATES])
@pytest.mark.parametrize("context", ["core", "tooling"])
def test_only_success_of_every_required_check_in_the_newest_run_arms(
    live: LiveGh, context: str, state: str, ended: bool, older: str, capsys: pytest.CaptureFixture[str]
) -> None:
    newest = Run(92, MINUTE, "failure" if ended else "", "success", tooling="success")
    setattr(newest, context, state)
    live.runs = [Run(91, 0, older, older), newest]
    live.now = 2 * MINUTE
    code = _pr_arm()
    expected = "armed" if state == "success" else "refused" if ended else "waiting"
    assert f"outcome: {expected}:" in capsys.readouterr().out
    assert (code, live.merged) == ((0, [2 * MINUTE]) if expected == "armed" else (2, []))
    assert live.reopened == []


def test_checks_cancelled_by_a_replacement_run_are_waited_for(live: LiveGh, capsys: pytest.CaptureFixture[str]) -> None:
    live.runs = [Run(91, 0, "cancelled", "cancelled"), Run(92, 60)]
    assert _pr_arm() == 2
    out = capsys.readouterr().out
    assert "outcome: waiting:" in out
    assert "waiting for required checks of CI run 92" in out


@pytest.mark.parametrize(
    "runs",
    [
        [Run(91, 0, "success", "success"), Run(92, 60, "failure", "failure")],
        [Run(91, 0, "cancelled", "cancelled"), Run(92, 60, "failure", "failure")],
        [Run(91, 0, "cancelled", "cancelled"), Run(92, 60, "cancelled", "cancelled")],
        [Run(91, 0, "cancelled", "cancelled")],
        [Run(91, 0, "cancelled", "cancelled", listed=False), Run(92, 60)],
    ],
)
def test_a_failure_or_a_cancellation_without_an_unfinished_replacement_refuses(
    live: LiveGh, runs: list[Run], capsys: pytest.CaptureFixture[str]
) -> None:
    live.runs = runs
    assert _pr_arm(30) == 2
    assert live.now == 0
    assert live.merged == []
    assert "outcome: refused:" in capsys.readouterr().out


def test_a_failing_combined_tree_blocks_arming_after_the_first_run_passed(
    live: LiveGh, capsys: pytest.CaptureFixture[str]
) -> None:
    live.runs[0].finish("success")
    live.develop = [(MINUTE, SHARED)]
    live.now = 2 * MINUTE
    assert _pr_arm() == 2
    assert live.reopened == [2 * MINUTE]
    live.runs[-1].finish("failure")
    assert _pr_arm(30) == 2
    assert live.merged == []
    assert len(live.reopened) == 1
    assert "completed with conclusion 'failure'" in capsys.readouterr().out


@pytest.mark.parametrize("listed", [True, False])
def test_older_successes_never_arm_while_the_refresh_run_is_pending(
    live: LiveGh, listed: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    live.runs[0].finish("success")
    live.reopened = [MINUTE]
    if listed:
        live.runs.append(Run(92, MINUTE + 2))
    live.now = 2 * MINUTE
    assert _pr_arm() == 2
    assert live.merged == []
    assert live.reopened == [MINUTE]
    out = capsys.readouterr().out
    assert "outcome: waiting:" in out
    assert ("waiting for required checks of CI run 92: core" if listed else "waiting for full CI run to appear") in out


@pytest.mark.parametrize("first_run", ["success", ""])
def test_a_running_advisory_job_does_not_hold_the_arm_once_required_checks_pass(live: LiveGh, first_run: str) -> None:
    if first_run:
        live.runs[0].finish(first_run)
    live.develop = [(MINUTE, SHARED)]
    live.now = 2 * MINUTE
    live.at(19, lambda: setattr(live.runs[-1], "core", "success"))
    assert _pr_arm(60) == 0
    assert live.reopened == [2 * MINUTE]
    assert live.merged == [20 * MINUTE]
    assert live.runs[-1].conclusion == ""
    assert live.views == 3


@pytest.mark.parametrize("state", ["success", ""])
def test_the_ci_definition_never_decides_arming(live: LiveGh, state: str) -> None:
    live.runs = [Run(91, 0, "success", "success"), Run(92, MINUTE, "", "success", tooling=state)]
    live.workflow = None
    assert _pr_arm() == (0 if state else 2)
    assert live.merged == ([0] if state else [])


def test_a_missing_yaml_package_makes_every_failed_job_stop_the_refresh(
    live: LiveGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "yaml", None)
    live.runs[0].jobs = "completed\tfailure\tUAT slice (advisory)"
    live.develop = [(MINUTE, SHARED)]
    live.now = 2 * MINUTE
    assert _pr_arm() == 2
    assert live.reopened == live.merged == []


@pytest.mark.parametrize(("conclusion", "code", "merged"), [("success", 0, [20 * MINUTE]), ("failure", 2, [])])
def test_the_refresh_run_alone_decides_after_a_fully_green_first_run(
    live: LiveGh, conclusion: str, code: int, merged: list[float]
) -> None:
    live.runs[0].finish("success")
    live.develop = [(MINUTE, SHARED)]
    live.now = 2 * MINUTE
    live.newest_finishes(19, conclusion)
    assert _pr_arm(60) == code
    assert live.reopened == [2 * MINUTE]
    assert live.merged == merged


@pytest.mark.parametrize("earlier_reopen", [[], [-5 * MINUTE]])
def test_an_ordinary_first_run_arms_while_other_checks_are_pending(live: LiveGh, earlier_reopen: list[float]) -> None:
    live.runs[0].core = "success"
    live.reopened = earlier_reopen
    assert _pr_arm() == 0
    assert live.merged == [0]


@pytest.mark.parametrize("finished", [True, False])
def test_a_failed_advisory_job_does_not_stop_the_refresh(live: LiveGh, finished: bool) -> None:
    live.runs[0].jobs = "completed\tfailure\tUAT slice (advisory)"
    if finished:
        live.runs[0].core = "success"
        live.runs[0].conclusion = "failure"
    live.develop = [(MINUTE, SHARED)]
    live.now = 2 * MINUTE
    assert _pr_arm() == 2
    assert live.reopened == [2 * MINUTE]
    assert live.merged == []


@pytest.mark.parametrize(
    ("name", "workflow"),
    [
        ("code-test (shard 1)", WORKFLOW),
        ("paths", WORKFLOW),
        ("a job the definition does not name", WORKFLOW),
        ("UAT slice (advisory)", WORKFLOW.replace("  tooling:\n", "  tools:\n")),
        ("UAT slice (advisory)", None),
        ("UAT slice (advisory)", "jobs: ["),
    ],
)
def test_no_refresh_starts_once_a_job_that_core_may_need_has_failed(
    live: LiveGh, name: str, workflow: str | None, capsys: pytest.CaptureFixture[str]
) -> None:
    live.workflow = workflow
    live.runs[0].jobs = f"completed\tsuccess\tlint\ncompleted\tfailure\t{name}\nin_progress\t\ttooling"
    live.develop = [(MINUTE, SHARED)]
    live.now = 2 * MINUTE
    assert _pr_arm() == 2
    out = capsys.readouterr().out
    assert "outcome: waiting:" in out
    assert name in out
    live.newest_finishes(20, "success")
    assert _pr_arm(30) == 2
    assert live.reopened == live.merged == []
    out = capsys.readouterr().out
    assert "outcome: refused:" in out
    assert "make pr-refresh" in out


@pytest.mark.parametrize("jobs", ["completed\t\tlint", "\t\tlint", "in_progress"])
def test_an_incomplete_job_record_refuses_without_refreshing(
    live: LiveGh, jobs: str, capsys: pytest.CaptureFixture[str]
) -> None:
    live.runs[0].jobs = jobs
    live.develop = [(MINUTE, SHARED)]
    live.now = 2 * MINUTE
    assert _pr_arm() == 1
    assert live.reopened == live.merged == []
    assert "incomplete job" in capsys.readouterr().out


def test_an_unrelated_develop_change_starts_nothing(live: LiveGh) -> None:
    live.develop_changes(4, UNRELATED)
    live.newest_finishes(20, "success")
    assert _pr_arm(30) == 0
    assert live.reopened == []


def test_a_required_check_that_already_failed_is_not_replaced_by_a_refresh(live: LiveGh) -> None:
    live.runs[0].core = "failure"
    live.develop_changes(4, SHARED)
    live.newest_finishes(20, "failure")
    assert _pr_arm(30) == 2
    assert live.reopened == []
    assert live.merged == []


def test_a_second_run_that_no_reopen_started_does_not_delay_the_refresh(live: LiveGh) -> None:
    live.runs = [Run(91, 0, "cancelled", "cancelled"), Run(92, 60)]
    live.develop = [(2 * MINUTE, SHARED)]
    live.now = 3 * MINUTE
    assert _pr_arm() == 2
    assert live.reopened == [3 * MINUTE]


@pytest.mark.parametrize(
    "row", ["92\tcompleted\t\t2026-11-11T10:01:00Z", "92\tin_progress\t\t", "92\t\t\t2026-11-11T10:01:00Z", "null"]
)
def test_an_incomplete_ci_run_record_refuses_without_refreshing(
    live: LiveGh, row: str, capsys: pytest.CaptureFixture[str]
) -> None:
    live.runs[0].finish("success")
    live.develop = [(MINUTE, SHARED)]
    live.rows = [live.runs[0].row(), row]
    assert _pr_arm() == 1
    assert live.reopened == live.merged == []
    assert "incomplete CI run" in capsys.readouterr().out


def test_a_refresh_whose_run_is_not_listed_yet_is_waited_for(live: LiveGh, capsys: pytest.CaptureFixture[str]) -> None:
    live.runs[0].finish("success")
    live.develop = [(MINUTE, SHARED)]
    live.starts_runs = False
    assert _pr_arm() == 2
    live.now = 2 * MINUTE
    live.reopened = [live.now]
    assert _pr_arm() == 2
    assert live.reopened == [2 * MINUTE]
    assert live.merged == []
    assert "waiting for full CI run to appear" in capsys.readouterr().out


def test_two_calls_started_together_start_one_refresh(live: LiveGh) -> None:
    pytest.importorskip("fcntl")
    live.develop = [(MINUTE, SHARED)]
    live.now = 2 * MINUTE
    live.starts_runs = False
    both_read = threading.Barrier(2, timeout=10)
    reasons: list[str] = []

    def together(cmd: list[str]) -> tuple[int, str]:
        result = live(cmd)
        if cmd[-1].endswith("/pulls/7/files"):
            both_read.wait()
        return result

    def call() -> None:
        reasons.extend(pr_stale_base.stale_base_refusals(pr_arm.AttemptReads(together), REPO, 7, HEAD, "develop"))

    callers = [threading.Thread(target=call) for _ in range(2)]
    for caller in callers:
        caller.start()
    for caller in callers:
        caller.join(timeout=20)
    assert len(live.reopened) == 1
    assert len(reasons) == 2
    assert all("waiting for full CI run" in reason for reason in reasons)
