from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts import ci_review_first, pr_landing
from scripts.ci_unit_result import evaluate

pytestmark = [pytest.mark.unit, pytest.mark.fast]

CI_WORKFLOW = Path(__file__).resolve().parents[3] / ".github" / "workflows" / "ci.yml"
HEAD = "a" * 40
LONG_JOBS = {
    "medium-test",
    "trunk-lane-plain",
    "trunk-lane-coverage",
    "correctness-gate",
    "windows-tests",
    "tpcdi-digest-evidence",
    "native-datagen-parity",
    "tpcdi-proof",
    "tpcdi-engine-list",
    "tpcdi-pyspark-readers",
    "native-datagen-pin-parity",
    "generator-volume",
    "pr-uat-slice",
}
BLOCKED = ("failure", "Blocked · open review findings · fix them")
NOT_REVIEWED = ("failure", "Waiting · not reviewed yet · see the review-verdict status")
PENDING = ("pending", "Waiting for review-verdict")
PASSED = ("success", "Pass · review-verdict: SHIP")
UNREADABLE = None


class FakeGitHub:
    def __init__(self, *states: tuple[str, str] | None, login: str = "benchbox-review[bot]") -> None:
        self.states = list(states)
        self.login = login
        self.reads = 0
        self.now = 0.0

    def run(self, command: list[str]) -> tuple[int, str]:
        assert f"/commits/{HEAD}/statuses" in command[-1]
        state = self.states[min(self.reads, len(self.states) - 1)]
        self.reads += 1
        if state is None:
            return 1, "HTTP 502"
        return 0, "\t".join(["review-gate", state[0], self.login, "Bot", state[1]]) + "\n"

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def clock(self) -> float:
        return self.now


def _env(**changes: str) -> dict[str, str]:
    return {
        "REVIEW_FIRST": "",
        "IS_DRAFT": "false",
        "GITHUB_REPOSITORY": "BenchBox-dev/BenchBox",
        "HEAD_REPOSITORY": "BenchBox-dev/BenchBox",
        "HEAD_SHA": HEAD,
        "BASE_REF": "develop",
        "GITHUB_RUN_ID": "7",
        "LONG_JOBS_NEEDED": "false true false",
    } | changes


def _main(github: FakeGitHub, **changes: str) -> int:
    return ci_review_first.main(_env(**changes), github.run, github.sleep, github.clock)


@pytest.mark.parametrize("before", [[], [PENDING, PENDING], [NOT_REVIEWED], [UNREADABLE]])
def test_long_jobs_start_once_the_review_passes(before: list[tuple[str, str] | None]) -> None:
    github = FakeGitHub(*before, PASSED)

    assert _main(github) == 0
    assert github.reads == len(before) + 1


def test_a_blocked_review_stops_the_long_jobs(capsys: pytest.CaptureFixture[str]) -> None:
    github = FakeGitHub(PENDING, BLOCKED)

    assert _main(github) == 1
    assert "gh run rerun 7 --failed --repo BenchBox-dev/BenchBox" in capsys.readouterr().out


@pytest.mark.parametrize("state", [PENDING, NOT_REVIEWED, UNREADABLE])
def test_silence_starts_the_long_jobs_at_the_limit(state: tuple[str, str] | None) -> None:
    github = FakeGitHub(state)

    assert _main(github) == 0
    assert github.now == ci_review_first.LIMIT_SECONDS


def test_a_status_from_another_account_is_not_a_verdict() -> None:
    github = FakeGitHub(PASSED, login="someone[bot]")

    assert _main(github) == 0
    assert github.now == ci_review_first.LIMIT_SECONDS


@pytest.mark.parametrize(
    "changes",
    [
        {"REVIEW_FIRST": "off"},
        {"IS_DRAFT": "true"},
        {"HEAD_REPOSITORY": "contributor/BenchBox"},
        {"HEAD_REPOSITORY": ""},
        {"BASE_REF": "feat/parent"},
        {"LONG_JOBS_NEEDED": "false false"},
    ],
)
def test_nothing_waits_when_the_review_order_does_not_apply(changes: dict[str, str]) -> None:
    github = FakeGitHub(BLOCKED)

    assert _main(github, **changes) == 0
    assert github.reads == 0


@pytest.mark.parametrize("base", ["develop", "release/0.6.x"])
def test_gated_bases_wait(base: str) -> None:
    assert _main(FakeGitHub(BLOCKED), BASE_REF=base) == 1


def _jobs() -> dict[str, Any]:
    return yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))["jobs"]


def _path_outputs(text: str) -> set[str]:
    return set(re.findall(r"needs\.ci-paths\.outputs\.([a-z0-9-]+)", text))


def test_every_long_job_waits_for_the_review() -> None:
    jobs = _jobs()

    assert {name for name, job in jobs.items() if "review-first" in job.get("needs", [])} == LONG_JOBS
    assert "tpcdi-engine-list" in jobs["tpcdi-engine"]["needs"]
    for name in LONG_JOBS:
        condition = jobs[name]["if"]
        if re.search(r"always\(\)|cancelled\(\)|failure\(\)", condition):
            assert "needs.review-first.result == 'success'" in condition, name


def test_the_wait_covers_every_condition_that_starts_a_long_job() -> None:
    jobs = _jobs()
    step = next(step for step in jobs["review-first"]["steps"] if "LONG_JOBS_NEEDED" in step.get("env", {}))

    needed = set().union(*(_path_outputs(jobs[name]["if"]) for name in LONG_JOBS))

    assert _path_outputs(step["env"]["LONG_JOBS_NEEDED"]) == needed
    assert "if" not in jobs["review-first"]


def test_core_fails_when_a_blocked_review_skipped_an_expected_job() -> None:
    needs = {"ci-paths": {"result": "success"}, "correctness-gate": {"result": "skipped"}}

    problems, _ = evaluate(needs, {"correctness-gate": True}, ["ci-paths"])

    assert problems


def test_live_review_gate_reports_no_status_as_empty() -> None:
    assert pr_landing.live_review_gate(lambda _command: (0, ""), "o/r", HEAD) == ("", "")
