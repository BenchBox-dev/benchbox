from __future__ import annotations

import functools
import importlib.util
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "scripts"))
import pr_arm

pytestmark = [pytest.mark.unit, pytest.mark.medium]

REPO = "BenchBox-dev/BenchBox"
HEAD = "a" * 40
MERGE = "b" * 40
BASE = "c" * 40
SHARED = "benchbox/core.py"
UNRELATED = "examples/x.md"
MINUTE = 60


def _stamp(second: float) -> str:
    return f"2026-11-11T{10 + int(second) // 3600:02}:{int(second) // 60 % 60:02}:{int(second) % 60:02}Z"


@dataclass
class Run:
    run_id: int
    created: float = 0
    conclusion: str = ""
    core: str = ""
    tooling: str | None = None
    merges: tuple[str, ...] = (MERGE,)
    pull: int = 7
    listed: bool = True

    def required(self) -> list[tuple[str, str, str]]:
        states = {"core": self.core, "tooling": self.core if self.tooling is None else self.tooling}
        return [
            (name, state, "") if state in ("queued", "in_progress") else (name, "completed", state)
            for name, state in states.items()
            if state
        ]

    def row(self) -> str:
        status = "completed" if self.conclusion else "in_progress"
        merges = " ".join(f"refs/pull/{self.pull}/merge={sha}" for sha in self.merges)
        return f"{self.run_id}\t{status}\t{self.conclusion}\t{_stamp(self.created)}\t{merges}"


class LiveGh:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = 0.0
        self.head = HEAD
        self.tip = BASE
        self.runs = [Run(91, core="success")]
        self.rows: list[str] | None = None
        self.reopened: list[float] = []
        self.merged: list[float] = []
        self.on_sleep = lambda: None
        self.closed: list[str] = []
        monkeypatch.setattr(pr_arm.pr_landing, "live_run", self)
        monkeypatch.setattr(pr_arm, "trunk_gate_refusal", lambda *_a, **_k: None)
        checks = {name: lambda *_a: [] for name in ("unpublished", "threads", "gate", "batch")}
        monkeypatch.setattr(pr_arm, "arm", functools.partial(pr_arm.arm, **checks))
        monkeypatch.setattr(
            pr_arm, "arm_waiting", functools.partial(pr_arm.arm_waiting, clock=lambda: self.now, sleep=self.sleep)
        )

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        self.on_sleep()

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
                    "head_sha": self.head,
                    "check_suite": {"id": run_id},
                }
            )
            for run_id, created, name, status, conclusion in found
        )

    def pull_request(self, cmd: list[str]) -> tuple[int, str]:
        if cmd[2] == "view":
            view = {"number": 7, "state": "OPEN", "isDraft": False, "labels": [], "reviewDecision": ""}
            view |= {"headRefOid": self.head, "baseRefName": "develop", "mergeable": "MERGEABLE"}
            return 0, json.dumps(view | {"mergeStateStatus": "CLEAN"})
        if cmd[2] == "merge":
            self.merged.append(self.now)
        else:
            self.closed.append(cmd[2])
        return 0, ""

    def git(self, cmd: list[str]) -> tuple[int, str]:
        answers = {
            "rev-parse": self.head,
            "rev-list": f"{MERGE} {BASE} {self.head}",
            "merge-base": BASE,
            "diff-tree": SHARED,
            "cat-file": "",
            "log": "",
        }
        return 0, answers[cmd[1]]

    def __call__(self, cmd: list[str]) -> tuple[int, str]:
        last = cmd[-1]
        if cmd[0] == "git":
            return self.git(cmd)
        if cmd[:2] == ["gh", "pr"]:
            return self.pull_request(cmd)
        if cmd[:3] == ["gh", "run", "download"]:
            Path(cmd[cmd.index("-D") + 1], "fast-duration-verdict.json").write_text(
                '{"verdict": "pass"}', encoding="utf-8"
            )
            return 0, ""
        if "/actions/runs/" in last:
            run = next(run for run in self.runs if run.run_id == int(last.rsplit("/", 1)[1]))
            return 0, "completed" if run.conclusion else "in_progress"
        answers = {
            "/git/ref/heads/develop": lambda: self.tip,
            "/rules/branches/": lambda: "core\ntooling\nhold\nverify\nreview-gate",
            "/check-runs?": self.checks,
            "/statuses?": lambda: "review-gate\tsuccess\tbenchbox-review[bot]\tBot\t",
            "/actions/runs?head_sha=": lambda: "500\n501",
            "/actions/artifacts?": lambda: "\n".join(
                f"{run.run_id} {self.head}" for run in reversed(self.runs) if run.core == "success"
            ),
            "/actions/workflows/ci.yml/runs": lambda: "\n".join(
                self.rows or [run.row() for run in self.runs if run.listed]
            ),
            "/issues/7/events": lambda: "\n".join(map(_stamp, self.reopened)),
            "/pulls/7/files": lambda: SHARED,
        }
        return 0, next(answer for part, answer in answers.items() if part in last)()


class RepositoryGh(LiveGh):
    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        super().__init__(monkeypatch)
        self.origin = tmp_path / "origin"
        self.clone = tmp_path / "clone"
        self.fetch_works = True
        self.origin.mkdir()
        self.at_origin("init", "--quiet", "--initial-branch=develop")
        self.at_origin("commit", "--quiet", "--allow-empty", "--message", "root")
        self.first = self.commit("develop", {SHARED: "a\n" * 9, "benchbox/old.py": "b\n" * 9, UNRELATED: "c\n"})
        self.at_origin("branch", "feature")
        self.runs[0].conclusion = "success"

    def at_origin(self, *args: str) -> str:
        return self.shell(self.origin, *args)

    def shell(self, cwd: Path, *args: str) -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
        done = subprocess.run(["git", *identity, *args], cwd=cwd, check=True, encoding="utf-8", capture_output=True)
        return done.stdout.strip()

    def commit(self, branch: str, files: dict[str, str | None]) -> str:
        self.at_origin("checkout", "--quiet", branch)
        for name, content in files.items():
            path = self.origin / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if content is None:
                path.unlink()
            else:
                path.write_text(content, encoding="utf-8")
        self.at_origin("add", "--all")
        self.at_origin("commit", "--quiet", "--message", "change")
        return self.at_origin("rev-parse", "HEAD")

    def tested(self, base: str) -> str:
        self.at_origin("checkout", "--quiet", "--detach", base)
        self.at_origin("merge", "--quiet", "--no-ff", "--message", "merge", "feature")
        return self.at_origin("rev-parse", "HEAD")

    def push(self, base: str, *clone_options: str) -> None:
        self.head = self.at_origin("rev-parse", "feature")
        self.runs[-1].merges = (self.tested(base),)
        self.tip = self.at_origin("rev-parse", "develop")
        self.at_origin("checkout", "--quiet", "develop")
        source = [*clone_options, "--branch", "feature", self.origin.as_uri(), str(self.clone)]
        self.shell(self.origin.parent, "clone", "--quiet", *source)

    def git(self, cmd: list[str]) -> tuple[int, str]:
        if "fetch" in cmd and not self.fetch_works:
            return 0, ""
        done = subprocess.run(cmd, cwd=self.clone, encoding="utf-8", capture_output=True, check=False)
        return done.returncode, done.stdout + done.stderr


@pytest.fixture
def live(monkeypatch: pytest.MonkeyPatch) -> LiveGh:
    return LiveGh(monkeypatch)


@pytest.fixture
def repository(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> RepositoryGh:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    return RepositoryGh(monkeypatch, tmp_path)


def _pr_arm(wait: int | None = None) -> int:
    return pr_arm.main(["--pr", "7", "--repo", REPO, *(["--wait-minutes", str(wait)] if wait else [])], env={})


def _refusal(gh: LiveGh, capsys: pytest.CaptureFixture[str], code: int = 2) -> str:
    assert _pr_arm() == code
    assert gh.merged == gh.closed == []
    outcome = capsys.readouterr().out.splitlines()[-1]
    assert outcome.startswith("pr-arm: outcome: refused:")
    return outcome


def test_a_run_that_started_after_an_overlapping_commit_but_tested_an_older_base_is_refused(
    repository: RepositoryGh, capsys: pytest.CaptureFixture[str]
) -> None:
    repository.commit("feature", {SHARED: "pr\n" + "a\n" * 9})
    missing = repository.commit("develop", {SHARED: "a\n" * 9 + "develop\n", UNRELATED: "d\n"})
    repository.runs[0].created = 23 * MINUTE
    repository.push(repository.first)
    outcome = _refusal(repository, capsys)
    assert f"{missing[:10]} ({SHARED})" in outcome
    assert repository.runs[0].merges[0][:10] in outcome
    steps = [outcome.index(step) for step in ("make pr-refresh", "make pr-preflight", "make pr-open")]
    assert steps == sorted(steps)


def test_an_overlapping_commit_that_the_run_tested_arms(repository: RepositoryGh) -> None:
    repository.commit("feature", {SHARED: "pr\n" + "a\n" * 9})
    repository.push(repository.commit("develop", {SHARED: "a\n" * 9 + "develop\n"}))
    assert _pr_arm() == 0
    assert repository.merged == [0]


def test_untested_commits_without_a_shared_file_arm(repository: RepositoryGh) -> None:
    repository.commit("feature", {SHARED: "pr\n"})
    repository.commit("develop", {UNRELATED: "d\n"})
    repository.push(repository.first)
    assert _pr_arm() == 0
    assert repository.merged == [0]


def test_a_branch_that_merged_develop_arms_although_the_run_used_an_older_base(repository: RepositoryGh) -> None:
    repository.commit("develop", {SHARED: "a\n" * 9 + "develop\n"})
    repository.commit("feature", {SHARED: "pr\n" + "a\n" * 9})
    repository.at_origin("merge", "--quiet", "--message", "merge develop", "develop")
    repository.push(repository.first)
    assert _pr_arm() == 0
    assert repository.merged == [0]


def test_a_change_and_its_revert_on_develop_are_both_named(
    repository: RepositoryGh, capsys: pytest.CaptureFixture[str]
) -> None:
    repository.commit("feature", {SHARED: "pr\n" + "a\n" * 9})
    changed = repository.commit("develop", {SHARED: "develop\n"})
    reverted = repository.commit("develop", {SHARED: "a\n" * 9})
    repository.push(repository.first)
    outcome = _refusal(repository, capsys)
    assert changed[:10] in outcome
    assert reverted[:10] in outcome


@pytest.mark.parametrize(
    ("pr_files", "develop_files", "named"),
    [
        ({SHARED: None, "moved.py": "a\n" * 9}, {SHARED: "develop\n"}, SHARED),
        ({SHARED: "pr\n"}, {SHARED: None, "moved.py": "a\n" * 9}, SHARED),
        ({"moved.py": "pr\n"}, {SHARED: None, "moved.py": "a\n" * 9}, "moved.py"),
        ({SHARED: None, "moved.py": "a\n" * 9}, {"moved.py": "develop\n"}, "moved.py"),
    ],
    ids=["pr-renames-away", "develop-renames-away", "develop-renames-onto", "pr-renames-onto"],
)
def test_a_rename_on_either_side_counts_under_both_names(
    repository: RepositoryGh,
    pr_files: dict[str, str | None],
    develop_files: dict[str, str | None],
    named: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repository.commit("feature", pr_files)
    missing = repository.commit("develop", develop_files)
    repository.push(repository.first)
    assert f"{missing[:10]} ({named})" in _refusal(repository, capsys)


def test_a_shared_change_behind_more_than_a_hundred_commits_is_found(
    repository: RepositoryGh, capsys: pytest.CaptureFixture[str]
) -> None:
    repository.commit("feature", {SHARED: "pr\n"})
    missing = repository.commit("develop", {SHARED: "develop\n"})
    stream = "".join(
        f"commit refs/heads/develop\ncommitter t <t@example.com> {n} +0000\ndata 1\nx\n"
        + (f"from {missing}\n" if n == 1 else "")
        + f"M 100644 inline {UNRELATED}\ndata {len(str(n))}\n{n}\n"
        for n in range(1, 121)
    )
    repository.at_origin("checkout", "--quiet", "--detach")
    subprocess.run(["git", "fast-import", "--quiet"], cwd=repository.origin, input=stream, encoding="utf-8", check=True)
    repository.push(repository.first)
    outcome = _refusal(repository, capsys)
    assert f"{missing[:10]} ({SHARED})" in outcome


def test_an_overlap_waits_for_the_running_ci_and_then_refuses(
    repository: RepositoryGh, capsys: pytest.CaptureFixture[str]
) -> None:
    repository.commit("feature", {SHARED: "pr\n"})
    missing = repository.commit("develop", {SHARED: "develop\n"})
    repository.push(repository.first)
    repository.runs[0].conclusion = ""
    assert _pr_arm() == 2
    assert "outcome: waiting:" in capsys.readouterr().out
    repository.on_sleep = lambda: setattr(repository.runs[0], "conclusion", "success")
    assert _pr_arm(30) == 2
    assert repository.merged == []
    outcome = capsys.readouterr().out.splitlines()[-1]
    assert outcome.startswith("pr-arm: outcome: refused:")
    assert missing[:10] in outcome


@pytest.mark.parametrize("merges", [(), (MERGE, "d" * 40), ("null",)], ids=["missing", "two", "unusable"])
def test_a_run_that_names_no_single_tested_merge_is_refused(
    live: LiveGh, merges: tuple[str, ...], capsys: pytest.CaptureFixture[str]
) -> None:
    live.runs[0].merges = merges
    outcome = _refusal(live, capsys, 1)
    assert "the commit it tested cannot be established" in outcome
    assert (", ".join(merges) or "none") in outcome


def test_a_run_of_another_pull_request_on_the_same_head_is_refused(
    live: LiveGh, capsys: pytest.CaptureFixture[str]
) -> None:
    live.runs[0].pull = 8
    assert "0 usable merge commits of PR #7" in _refusal(live, capsys, 1)


def test_a_tested_commit_that_does_not_merge_the_head_is_refused(
    repository: RepositoryGh, capsys: pytest.CaptureFixture[str]
) -> None:
    repository.commit("feature", {SHARED: "pr\n"})
    repository.push(repository.first)
    older_merge = repository.runs[0].merges
    repository.head = repository.commit("feature", {SHARED: "pr again\n"})
    repository.shell(repository.clone, "pull", "--quiet")
    for merges in (older_merge, (repository.first,)):
        repository.runs[0].merges = merges
        assert f"{merges[0]} is not a merge of develop with {repository.head}" in _refusal(repository, capsys, 1)


@pytest.mark.parametrize("fetch_works", [True, False])
def test_a_tested_commit_that_cannot_be_fetched_is_refused(
    repository: RepositoryGh, fetch_works: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    repository.commit("feature", {SHARED: "pr\n"})
    repository.push(repository.first)
    repository.fetch_works = fetch_works
    if fetch_works:
        repository.runs[0].merges = ("e" * 40,)
    outcome = _refusal(repository, capsys, 1)
    assert repository.runs[0].merges[0] in outcome
    assert ("cannot fetch" if fetch_works else "local Git lacks") in outcome


def test_a_history_that_does_not_reach_the_tested_base_is_refused(
    repository: RepositoryGh, capsys: pytest.CaptureFixture[str]
) -> None:
    repository.commit("feature", {SHARED: "pr\n"})
    repository.at_origin("checkout", "--quiet", "--orphan", "rewritten")
    repository.at_origin("commit", "--quiet", "--message", "rewritten")
    repository.at_origin("branch", "--force", "develop", "rewritten")
    repository.push(repository.first)
    assert "cannot trace develop" in _refusal(repository, capsys, 1)


def test_a_depth_one_clone_is_refused_with_the_command_that_completes_it(
    repository: RepositoryGh, capsys: pytest.CaptureFixture[str]
) -> None:
    repository.commit("feature", {SHARED: "pr\n"})
    repository.commit("develop", {UNRELATED: "d\n"})
    repository.push(repository.first, "--depth=1")
    assert _refusal(repository, capsys, 1).endswith("run git fetch --unshallow origin")
    assert repository.shell(repository.clone, "rev-parse", "--is-shallow-repository") == "true"
    repository.shell(repository.clone, "fetch", "--quiet", "--unshallow", "origin")
    assert _pr_arm() == 0
    assert repository.merged == [0]


def test_a_shallow_clone_that_hides_untested_history_is_refused(
    repository: RepositoryGh, capsys: pytest.CaptureFixture[str]
) -> None:
    repository.commit("feature", {SHARED: "pr\n"})
    repository.at_origin("branch", "side", repository.first)
    repository.commit("side", {SHARED: "side\n"})
    cut = repository.commit("side", {SHARED: "a\n" * 9})
    repository.commit("side", {UNRELATED: "side\n"})
    repository.at_origin("checkout", "--quiet", "develop")
    repository.at_origin("merge", "--quiet", "--no-ff", "--message", "merge side", "side")
    repository.push(repository.first, "--depth=2", "--no-single-branch")
    assert f"no history before develop commit {cut}" in _refusal(repository, capsys, 1)


@pytest.mark.parametrize("reopened", [[], [-MINUTE]])
def test_the_only_run_on_a_head_arms_while_its_other_checks_are_pending(live: LiveGh, reopened: list[float]) -> None:
    live.runs[0].tooling = ""
    live.reopened = reopened
    assert _pr_arm() == 0
    assert live.merged == [0]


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
    assert live.closed == []


def test_a_wait_arms_once_the_newest_run_passes_its_required_checks(live: LiveGh) -> None:
    live.runs = [Run(91, 0, "success", "success"), Run(92, MINUTE)]
    live.on_sleep = lambda: setattr(live.runs[1], "core", "success") if live.now >= 9 * MINUTE else None
    assert _pr_arm(30) == 0
    assert live.merged == [9 * MINUTE]


def test_a_cancelled_check_of_an_unlisted_run_is_refused(live: LiveGh, capsys: pytest.CaptureFixture[str]) -> None:
    live.runs = [Run(91, 0, "cancelled", "cancelled", listed=False), Run(92, MINUTE)]
    assert "core" in _refusal(live, capsys)


def test_a_reopened_pull_request_waits_until_its_new_run_is_listed(
    live: LiveGh, capsys: pytest.CaptureFixture[str]
) -> None:
    live.runs[0].conclusion = "success"
    live.reopened = [MINUTE]
    assert _pr_arm() == 2
    assert live.merged == []
    assert "outcome: waiting: PR #7 is not armed yet: waiting for full CI run to appear" in capsys.readouterr().out


@pytest.mark.parametrize(
    "row",
    [
        f"92\tcompleted\t\t{_stamp(MINUTE)}\t",
        "92\tin_progress\t\t\t",
        f"92\t\t\t{_stamp(MINUTE)}\t",
        f"92\tcompleted\tsuccess\t{_stamp(MINUTE)}",
        "null",
    ],
)
def test_an_incomplete_ci_run_record_is_refused(live: LiveGh, row: str, capsys: pytest.CaptureFixture[str]) -> None:
    live.rows = [live.runs[0].row(), row]
    assert "incomplete CI run" in _refusal(live, capsys, 1)


def test_a_head_without_a_ci_run_is_refused(live: LiveGh, capsys: pytest.CaptureFixture[str]) -> None:
    live.runs[0].listed = False
    assert "no CI run is recorded" in _refusal(live, capsys)


def _enqueue(gh: LiveGh, monkeypatch: pytest.MonkeyPatch) -> dict:
    monkeypatch.setattr(pr_arm.theseus_cli, "gate_refusals", lambda *_a: [])
    monkeypatch.setattr(pr_arm.pr_combined_tree, "combined_tree_refusals", lambda *_a: [])
    return pr_arm.pr_landing.enqueue_pr(gh, REPO, 7, gh.head, gh.head)


def test_enqueue_refuses_an_overlapping_develop_commit_the_run_did_not_test(
    repository: RepositoryGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository.commit("feature", {SHARED: "pr\n" + "a\n" * 9})
    missing = repository.commit("develop", {SHARED: "a\n" * 9 + "develop\n"})
    repository.push(repository.first)
    with pytest.raises(pr_arm.pr_landing.LandingError, match=missing[:10]):
        _enqueue(repository, monkeypatch)
    assert repository.merged == []


def test_enqueue_arms_an_overlapping_develop_commit_that_the_run_tested(
    repository: RepositoryGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository.commit("feature", {SHARED: "pr\n" + "a\n" * 9})
    repository.push(repository.commit("develop", {SHARED: "a\n" * 9 + "develop\n"}))
    assert _enqueue(repository, monkeypatch)["enqueued"] is True
    assert repository.merged == [0]


def _second_pr_landing(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location("pr_landing_second_copy", ROOT / "scripts" / "pr_landing.py")
    assert spec is not None and spec.loader is not None
    second = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, second)
    spec.loader.exec_module(second)
    return second


def test_arm_refuses_when_the_guard_holds_another_copy_of_pr_landing(
    live: LiveGh, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(pr_arm.pr_stale_base, "pr_landing", _second_pr_landing(monkeypatch))
    live.runs[0].merges = ()
    assert "the commit it tested cannot be established" in _refusal(live, capsys, 1)


def test_enqueue_refuses_when_the_guard_holds_another_copy_of_pr_landing(
    live: LiveGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pr_arm.pr_stale_base, "pr_landing", _second_pr_landing(monkeypatch))
    live.runs[0].merges = ()
    with pytest.raises(pr_arm.pr_landing.LandingError, match="the commit it tested cannot be established"):
        _enqueue(live, monkeypatch)
    assert live.merged == []


@pytest.mark.parametrize(
    ("newest", "reopened"),
    [
        (Run(92, MINUTE, "", "in_progress"), []),
        (Run(92, MINUTE, "success", "", tooling="success"), []),
        (Run(92, MINUTE, "failure", "failure"), []),
        (Run(92, MINUTE, "success", "success"), [2 * MINUTE]),
    ],
    ids=["pending", "missing", "failed", "reopened-run-not-listed"],
)
def test_enqueue_refuses_a_refreshed_head_without_a_passing_newest_run(
    live: LiveGh, monkeypatch: pytest.MonkeyPatch, newest: Run, reopened: list[float]
) -> None:
    live.runs = [Run(91, 0, "success", "success"), newest]
    live.reopened = reopened
    with pytest.raises(pr_arm.pr_landing.LandingError, match="CI run"):
        _enqueue(live, monkeypatch)
    assert live.merged == []
