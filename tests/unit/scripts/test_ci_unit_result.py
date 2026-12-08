from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import ci_unit_result
from scripts.ci_unit_result import (
    SUPERSEDED_EXIT_CODE,
    cancellation_causes,
    classify_cancelled_job,
    evaluate,
    main,
    parse_expectation,
    split_checks,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]

HERMETIC_ENV = {
    key: value
    for key, value in os.environ.items()
    if key
    not in {"GITHUB_TOKEN", "GH_TOKEN", "GITHUB_REPOSITORY", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_API_URL"}
}

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "ci_unit_result.py"


def needs(**results: str) -> dict[str, dict[str, str]]:
    return {name: {"result": result} for name, result in results.items()}


def test_untouched_unit_passes_when_all_jobs_skipped() -> None:
    assert evaluate(needs(lint="skipped", test="skipped"), {"lint": False, "test": False}, []) == ([], [])


def test_required_job_must_succeed() -> None:
    problems, cancelled = evaluate(needs(lint="success", test="success"), {"lint": True, "test": True}, [])
    assert (problems, cancelled) == ([], [])


def test_required_job_skipped_is_a_failure() -> None:
    problems, _ = evaluate(needs(lint="skipped"), {"lint": True}, [])
    assert problems == ["lint=skipped (required for this change; expected success)"]


def test_unexpected_success_when_not_required_is_allowed() -> None:
    assert evaluate(needs(lint="success"), {"lint": False}, []) == ([], [])


def test_failure_always_fails() -> None:
    problems, _ = evaluate(needs(lint="failure"), {"lint": False}, [])
    assert problems != []


def test_cancelled_upstream_is_never_a_failure() -> None:
    assert evaluate(needs(lint="cancelled", other="success"), {"other": True}, []) == (
        [],
        ["lint=cancelled"],
    )


def test_cancelled_required_job_is_superseded_not_failed() -> None:
    assert evaluate(needs(lint="cancelled"), {"lint": True}, []) == ([], ["lint=cancelled"])


def test_cancelled_always_job_is_superseded_not_failed() -> None:
    assert evaluate(needs(classify="cancelled"), {}, ["classify"]) == ([], ["classify=cancelled"])


def test_failure_beats_cancellation() -> None:
    problems, cancelled = evaluate(needs(lint="failure", test="cancelled"), {"lint": True, "test": True}, [])
    assert problems != []
    assert cancelled == ["test=cancelled"]


def test_missing_expected_job_is_reported() -> None:
    problems, _ = evaluate(needs(lint="success"), {"lint": True, "gone": True}, [])
    assert any(p.startswith("gone: not in needs") for p in problems)


def test_always_jobs_must_succeed_even_when_skipped() -> None:
    problems, _ = evaluate(needs(classify="skipped"), {}, ["classify"])
    assert problems == ["classify=skipped (must succeed on every run)"]
    assert evaluate(needs(classify="success"), {}, ["classify"]) == ([], [])
    problems, _ = evaluate({}, {}, ["classify"])
    assert problems == ["classify=missing (must succeed on every run)"]


def test_problem_list_is_deduplicated() -> None:
    problems, _ = evaluate(needs(lint="failure"), {"lint": True}, [])
    assert len(problems) == len(set(problems))


def checks(result: str, **outputs: str) -> dict[str, dict]:
    return {"classify": {"result": "success"}, "short": {"result": result, "outputs": outputs}}


def test_one_failed_check_fails_only_the_unit_that_names_it() -> None:
    job = checks("failure", spelling="success", corpus="failure")
    assert evaluate(split_checks(job, ["short.spelling"]), {"short.spelling": True}, ["classify"]) == ([], [])
    problems, _ = evaluate(split_checks(job, ["short.corpus"]), {"short.corpus": True}, ["classify"])
    assert problems[0] == "short.corpus=failure"


def test_a_skipped_check_counts_as_skipped_not_passed() -> None:
    job = checks("success", spelling="skipped")
    assert evaluate(split_checks(job, ["short.spelling"]), {"short.spelling": False}, []) == ([], [])
    problems, _ = evaluate(split_checks(job, ["short.spelling"]), {"short.spelling": True}, [])
    assert problems == ["short.spelling=skipped (required for this change; expected success)"]
    problems, _ = evaluate(split_checks(job, ["short.spelling"]), {}, ["short.spelling"])
    assert problems == ["short.spelling=skipped (must succeed on every run)"]


@pytest.mark.parametrize("outputs", [{}, {"spelling": ""}, {"spelling": "passed"}])
def test_a_check_without_a_known_result_never_passes(outputs: dict[str, str]) -> None:
    resolved = split_checks(checks("success", **outputs), ["short.spelling"])
    assert evaluate(resolved, {"short.spelling": False}, [])[0]
    assert evaluate(resolved, {}, ["short.spelling"])[0]


def test_a_cancelled_or_absent_multi_check_job_reaches_its_checks() -> None:
    cancelled = split_checks(checks("cancelled", spelling="success"), ["short.spelling"])
    assert evaluate(cancelled, {"short.spelling": True}, []) == ([], ["short.spelling=cancelled"])
    absent = split_checks(needs(classify="success"), ["short.spelling"])
    assert evaluate(absent, {"short.spelling": True}, [])[0] == [
        "short.spelling: not in needs (job missing from the result job's needs list)"
    ]


def test_parse_expectation() -> None:
    assert parse_expectation("lint=true") == ("lint", True)
    assert parse_expectation("lint=False") == ("lint", False)
    with pytest.raises(Exception):
        parse_expectation("lint=maybe")


def run(needs_json: object, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--unit", "core", "--needs", json.dumps(needs_json), *args],
        capture_output=True,
        text=True,
        check=False,
        env=HERMETIC_ENV,
    )


def test_cli_exit_codes() -> None:
    ok = run(
        needs(classify="success", lint="success", test="skipped"),
        "--always",
        "classify",
        "--expect",
        "lint=true",
        "--expect",
        "test=false",
    )
    assert ok.returncode == 0, ok.stdout
    bad = run(needs(classify="success", lint="skipped"), "--always", "classify", "--expect", "lint=true")
    assert bad.returncode == 1
    assert "lint=skipped" in bad.stdout
    assert run("not-an-object").returncode == 1


def test_cli_superseded_exit_code_for_cancelled_upstreams() -> None:
    assert SUPERSEDED_EXIT_CODE not in (0, 1)
    superseded = run(
        needs(classify="success", lint="cancelled"),
        "--always",
        "classify",
        "--expect",
        "lint=true",
    )
    assert superseded.returncode == SUPERSEDED_EXIT_CODE, superseded.stdout
    assert "CANCELLED" in superseded.stdout
    assert "lint=cancelled" in superseded.stdout
    mixed = run(
        needs(classify="success", lint="failure", test="cancelled"),
        "--always",
        "classify",
        "--expect",
        "lint=true",
        "--expect",
        "test=true",
    )
    assert mixed.returncode == 1
    assert "FAILED" in mixed.stdout
    assert (
        subprocess.run(
            [sys.executable, str(SCRIPT), "--unit", "core", "--needs", "{"],
            capture_output=True,
            text=True,
            env=HERMETIC_ENV,
        ).returncode
        == 1
    )


def _job(**fields: object) -> dict[str, object]:
    return {"id": 1, "name": "TPC-H binary framing (macos-latest)", "conclusion": "cancelled", **fields}


NEVER_ACQUIRED = _job(
    runner_id=0,
    runner_name="",
    steps=[],
    annotation_messages=["The job was not acquired by Runner of type hosted even after multiple attempts"],
)
HUNG_IN_STEP = _job(
    runner_name="GitHub Actions 7",
    steps=[
        {"name": "Install dependencies", "status": "completed", "conclusion": "success", "started_at": "t1"},
        {
            "name": "Verify bundled dbgen binaries emit clean framing",
            "status": "in_progress",
            "conclusion": None,
            "started_at": "t2",
        },
    ],
    annotation_messages=["The job has exceeded the maximum execution time of 15m0s"],
)
LIMIT_LAST_STARTED = _job(
    runner_name="r",
    steps=[
        {"name": "Install dependencies", "status": "completed", "conclusion": "success", "started_at": "t1"},
        {"name": "Run tests", "status": "completed", "conclusion": "cancelled", "started_at": "t2"},
        {"name": "Post", "status": "pending", "conclusion": None, "started_at": None},
    ],
    annotation_messages=["The job has exceeded the maximum execution time of 10m0s"],
)
SUPERSEDED_QUEUED = _job(runner_name="", steps=[], annotation_messages=[])
SUPERSEDED_RUNNING = _job(
    runner_name="r",
    steps=[{"name": "Install dependencies", "status": "completed", "conclusion": "cancelled", "started_at": "t1"}],
    annotation_messages=["Canceling since a higher priority waiting request for CI exists"],
)


def test_never_acquired_runner_is_labelled_with_rerun_advice() -> None:
    kind, detail = classify_cancelled_job(NEVER_ACQUIRED)
    assert kind == "runner-never-acquired"
    assert "no runner was acquired" in detail
    assert "rerun" in detail


def test_job_that_hit_its_limit_names_the_limit_and_step() -> None:
    kind, detail = classify_cancelled_job(HUNG_IN_STEP)
    assert kind == "exceeded-limit"
    assert "15-minute job limit" in detail
    assert "Verify bundled dbgen binaries emit clean framing" in detail


def test_limit_uses_the_jobs_own_limit_and_last_started_step() -> None:
    kind, detail = classify_cancelled_job(LIMIT_LAST_STARTED)
    assert kind == "exceeded-limit"
    assert "10-minute job limit" in detail
    assert "'Run tests'" in detail


def test_other_cancellations_stay_superseded() -> None:
    assert classify_cancelled_job(SUPERSEDED_QUEUED)[0] == "superseded"
    assert classify_cancelled_job(SUPERSEDED_RUNNING)[0] == "superseded"
    assert classify_cancelled_job(_job())[0] == "superseded"


def test_causes_ignore_jobs_that_were_not_cancelled() -> None:
    assert cancellation_causes([{"name": "x", "conclusion": "success"}], ["x"]) == []
    assert cancellation_causes(None, ["x"]) == []


def test_fetch_attaches_annotation_messages_and_tolerates_a_failed_annotation_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import urllib.error

    def fake_get(url: str, token: str) -> object:
        if "/actions/runs/" in url:
            return {
                "jobs": [
                    {"id": 7, "name": "a", "conclusion": "cancelled", "run_attempt": 2},
                    {"id": 8, "name": "b", "conclusion": "cancelled", "run_attempt": 2},
                    {"id": 9, "name": "c", "conclusion": "success", "run_attempt": 2},
                ]
            }
        if url.endswith("/check-runs/7/annotations?per_page=100"):
            return [
                {"message": "The job has exceeded the maximum execution time of 15m0s", "annotation_level": "failure"}
            ]
        raise urllib.error.URLError("boom")

    monkeypatch.setattr(ci_unit_result, "_api_get", fake_get)
    jobs = ci_unit_result.fetch_run_jobs("https://api.github.com", "o/r", "1", "t", attempt=2)
    assert jobs[0]["annotation_messages"] == ["The job has exceeded the maximum execution time of 15m0s"]
    assert "annotation_messages" not in jobs[1]
    assert "annotation_messages" not in jobs[2]
    assert [kind for kind, _ in cancellation_causes(jobs, ["a", "b"])] == ["exceeded-limit", "superseded"]


@pytest.mark.parametrize(
    ("job", "expected"),
    [(NEVER_ACQUIRED, "no runner was acquired"), (HUNG_IN_STEP, "exceeded the 15-minute job limit")],
)
def test_timed_out_job_fails_the_unit_and_names_the_cause(
    job: dict[str, object], expected: str, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = main(
        [
            "--unit",
            "core",
            "--needs",
            json.dumps(needs(framing="cancelled")),
            "--always",
            "framing",
            "--job-name",
            "framing=TPC-H binary framing",
        ],
        jobs_source=lambda: [job],
    )
    out = capsys.readouterr().out
    assert rc == 1
    assert "FAILED" in out
    assert expected in out
    assert "superseded" not in out.replace("not superseded", "")


def test_superseded_cancellation_still_concludes_cancelled(capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(
        [
            "--unit",
            "core",
            "--needs",
            json.dumps(needs(framing="cancelled")),
            "--always",
            "framing",
            "--job-name",
            "framing=TPC-H binary framing",
        ],
        jobs_source=lambda: [SUPERSEDED_RUNNING],
    )
    assert rc == SUPERSEDED_EXIT_CODE
    assert "CANCELLED" in capsys.readouterr().out


def test_cancellation_without_job_data_stays_superseded() -> None:
    rc = main(
        [
            "--unit",
            "core",
            "--needs",
            json.dumps(needs(framing="cancelled")),
            "--always",
            "framing",
            "--job-name",
            "framing=TPC-H binary framing",
        ],
        jobs_source=lambda: None,
    )
    assert rc == SUPERSEDED_EXIT_CODE


@pytest.mark.parametrize(
    ("message", "minutes"),
    [
        ("The job has exceeded the maximum execution time of 15m0s", 15),
        ("The job has exceeded the maximum execution time of 1h30m0s", 90),
        ("The job has exceeded the maximum execution time of 4h0m0s", 240),
        ("The job has exceeded the maximum execution time of 10 minutes", 10),
    ],
)
def test_limit_wording_variants_yield_minutes(message: str, minutes: int) -> None:
    kind, detail = classify_cancelled_job(_job(runner_name="r", steps=[], annotation_messages=[message]))
    assert kind == "exceeded-limit"
    assert f"{minutes}-minute job limit" in detail


def test_cancelled_jobs_outside_the_units_needs_are_not_reported() -> None:
    other = _job(name="unrelated-job", annotation_messages=["The job has exceeded the maximum execution time of 15m0s"])
    jobs = [other, HUNG_IN_STEP, NEVER_ACQUIRED]
    causes = cancellation_causes(jobs, ["TPC-H binary framing"])
    assert [kind for kind, _ in causes] == ["exceeded-limit", "runner-never-acquired"]
    assert all("unrelated-job" not in detail for _, detail in causes)
    assert cancellation_causes([other], ["lint"]) == []


def test_job_name_alias_scopes_a_cancelled_need_to_its_display_name(capsys: pytest.CaptureFixture[str]) -> None:
    unrelated = _job(name="lint", annotation_messages=["The job has exceeded the maximum execution time of 15m0s"])
    args = [
        "--unit",
        "core",
        "--needs",
        json.dumps(needs(**{"tpch-binary-framing": "cancelled"})),
        "--always",
        "tpch-binary-framing",
    ]
    rc = main(args, jobs_source=lambda: [unrelated])
    assert rc == SUPERSEDED_EXIT_CODE
    rc = main(
        [*args, "--job-name", "tpch-binary-framing=TPC-H binary framing"], jobs_source=lambda: [unrelated, HUNG_IN_STEP]
    )
    assert rc == 1
    assert "exceeded the 15-minute job limit" in capsys.readouterr().out


WARN_MACOS_FRAMING = [
    "--unit",
    "core",
    "--needs",
    json.dumps(needs(**{"tpch-binary-framing": "cancelled", "lint": "success"})),
    "--always",
    "tpch-binary-framing",
    "--job-name",
    "tpch-binary-framing=TPC-H binary framing",
    "--warn-unacquired",
    "TPC-H binary framing (macos-latest)",
]
WINDOWS_FRAMING_PASSED = _job(name="TPC-H binary framing (windows-latest)", conclusion="success")


def test_warned_job_never_acquired_passes_with_a_warning(capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(WARN_MACOS_FRAMING, jobs_source=lambda: [NEVER_ACQUIRED, WINDOWS_FRAMING_PASSED])
    out = capsys.readouterr().out
    assert rc == 0
    assert "::warning::TPC-H binary framing (macos-latest): no runner was acquired" in out
    assert "core: ok" in out


@pytest.mark.parametrize("result", ["abandoned", "cancelled"])
@pytest.mark.parametrize(
    "case",
    [
        "recorded",
        "binaries-changed",
        "missing-attempt",
        "stale-macos",
        "stale-sibling",
        "missing-jobs",
        "missing-annotation",
        "mismatched-annotation",
        "missing-runtime",
        "missing-runner-id",
        "missing-runner-name",
        "assigned-runner",
        "started-step",
        "ran-and-failed",
        "wrong-platform",
        "missing-sibling",
        "failed-sibling",
        "additional-failed-sibling",
    ],
)
def test_framing_waiver_requires_current_attempt_runner_evidence(
    result: str, case: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_RUN_ID", "47860309494")
    monkeypatch.setenv("GITHUB_API_URL", "https://api.github.com")
    if case == "missing-attempt":
        monkeypatch.delenv("GITHUB_RUN_ATTEMPT", raising=False)
    else:
        monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")

    macos = _job(id=146817820347, run_attempt=2, runner_id=0, runner_name="", steps=[])
    windows = {**WINDOWS_FRAMING_PASSED, "id": 146817820581, "run_attempt": 2}
    jobs = [macos, windows]
    annotations = [{"message": NEVER_ACQUIRED["annotation_messages"][0]}]
    macos.update(
        {
            "stale-macos": {"run_attempt": 1},
            "assigned-runner": {"runner_id": 7},
            "started-step": {"steps": [{"started_at": "t1"}]},
            "ran-and-failed": {"conclusion": "failure", "runner_id": 7, "steps": [{"started_at": "t1"}]},
        }.get(case, {})
    )
    if case == "stale-sibling":
        windows["run_attempt"] = 1
    elif case == "missing-jobs":
        jobs.clear()
    elif case == "missing-annotation":
        annotations.clear()
    elif case == "mismatched-annotation":
        annotations[0]["message"] += " (reported by a step)"
    elif case in {"missing-runtime", "missing-runner-id", "missing-runner-name"}:
        fields = {"missing-runtime": "steps", "missing-runner-id": "runner_id", "missing-runner-name": "runner_name"}
        macos.pop(fields[case])
    elif case == "wrong-platform":
        macos["name"], windows["name"] = windows["name"], macos["name"]
    elif case == "missing-sibling":
        jobs.remove(windows)
    elif case == "failed-sibling":
        windows["conclusion"] = "failure"
    elif case == "additional-failed-sibling":
        jobs.append(_job(name="TPC-H binary framing (other)", run_attempt=2, conclusion="failure"))

    def fake_get(url: str, token: str) -> object:
        if url.endswith("/actions/runs/47860309494/attempts/2/jobs?per_page=100&page=1"):
            return {"jobs": jobs}
        if url.endswith("/check-runs/146817820347/annotations?per_page=100"):
            return annotations
        pytest.fail(f"Unexpected API request: {url}")

    monkeypatch.setattr(ci_unit_result, "_api_get", fake_get)
    argv = [
        *WARN_MACOS_FRAMING[:3],
        json.dumps(needs(**{"tpch-binary-framing": result, "lint": "success"})),
        *WARN_MACOS_FRAMING[4:],
    ]
    if case == "binaries-changed":
        argv = argv[:-2]
    rc = main(argv)
    out = capsys.readouterr().out
    if case == "recorded":
        assert rc == 0
        assert "::warning::TPC-H binary framing (macos-latest): no runner was acquired" in out
    elif result == "cancelled" and case == "missing-annotation":
        assert rc == SUPERSEDED_EXIT_CODE
        assert "::warning::" not in out
    else:
        assert rc == 1
        assert "core: FAILED" in out
        assert "::warning::" not in out


@pytest.mark.parametrize(
    ("jobs", "expected"),
    [
        ([HUNG_IN_STEP, WINDOWS_FRAMING_PASSED], "exceeded the 15-minute job limit"),
        (
            [
                _job(
                    name="TPC-H binary framing (windows-latest)",
                    annotation_messages=NEVER_ACQUIRED["annotation_messages"],
                )
            ],
            "no runner was acquired",
        ),
    ],
    ids=["warned-job-other-cause", "other-matrix-leg-never-acquired"],
)
def test_warning_covers_only_the_named_job_and_cause(
    jobs: list[dict[str, object]], expected: str, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = main(WARN_MACOS_FRAMING, jobs_source=lambda: jobs)
    out = capsys.readouterr().out
    assert rc == 1
    assert "FAILED" in out
    assert expected in out


def test_other_need_never_acquired_still_fails_beside_a_warned_job(capsys: pytest.CaptureFixture[str]) -> None:
    lint_unacquired = _job(name="lint", annotation_messages=NEVER_ACQUIRED["annotation_messages"])
    rc = main(
        [
            *WARN_MACOS_FRAMING[:3],
            json.dumps(needs(**{"tpch-binary-framing": "cancelled", "lint": "cancelled"})),
            *WARN_MACOS_FRAMING[4:],
        ],
        jobs_source=lambda: [NEVER_ACQUIRED, lint_unacquired],
    )
    out = capsys.readouterr().out
    assert rc == 1
    assert "lint: no runner was acquired" in out


def test_warned_job_beside_a_superseded_leg_stays_superseded() -> None:
    windows_superseded = _job(name="TPC-H binary framing (windows-latest)", annotation_messages=[])
    rc = main(WARN_MACOS_FRAMING, jobs_source=lambda: [NEVER_ACQUIRED, windows_superseded])
    assert rc == SUPERSEDED_EXIT_CODE


@pytest.mark.parametrize("conclusion", ["failure", "skipped", "timed_out"])
def test_warned_job_never_passes_a_need_whose_other_leg_did_not_succeed(
    conclusion: str, capsys: pytest.CaptureFixture[str]
) -> None:
    windows = _job(name="TPC-H binary framing (windows-latest)", conclusion=conclusion)
    rc = main(WARN_MACOS_FRAMING, jobs_source=lambda: [NEVER_ACQUIRED, windows])
    assert rc != 0
    assert "core: ok" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "ran",
    [
        {"runner_name": "GitHub Actions 7", "runner_id": 7},
        {"runner_id": 7},
        {"steps": [{"name": "Install dependencies", "status": "completed", "started_at": "t1"}]},
    ],
    ids=["runner-assigned", "runner-id-only", "step-started"],
)
def test_marker_printed_by_a_leg_that_ran_is_not_waived(
    ran: dict[str, object], capsys: pytest.CaptureFixture[str]
) -> None:
    forged = {
        **HUNG_IN_STEP,
        "runner_name": "",
        "steps": [],
        **ran,
        "annotation_messages": [
            NEVER_ACQUIRED["annotation_messages"][0],
            "The job has exceeded the maximum execution time of 15m0s",
        ],
    }
    rc = main(WARN_MACOS_FRAMING, jobs_source=lambda: [forged, WINDOWS_FRAMING_PASSED])
    out = capsys.readouterr().out
    assert rc == 1
    assert "::warning::" not in out


def test_warned_job_alone_does_not_pass_its_need(capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(WARN_MACOS_FRAMING, jobs_source=lambda: [NEVER_ACQUIRED])
    out = capsys.readouterr().out
    assert rc == 1
    assert "core: FAILED" in out
    assert "::warning::" not in out


def test_reusable_workflow_lane_job_is_classified_under_its_caller() -> None:
    lane = _job(
        name="trunk-lane-plain / medium-test (shard 1)",
        runner_name="r",
        steps=[{"name": "Run medium tests", "status": "in_progress", "conclusion": None, "started_at": "t1"}],
        annotation_messages=["The job has exceeded the maximum execution time of 60m0s"],
    )
    causes = cancellation_causes([lane, _job(name="trunk-lane-plainly")], ["trunk-lane-plain"])
    assert [kind for kind, _ in causes] == ["exceeded-limit"]
    assert "60-minute job limit" in causes[0][1]
    assert "Run medium tests" in causes[0][1]
