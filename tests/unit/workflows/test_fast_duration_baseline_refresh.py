from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from functools import cache
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts.build_fast_duration_baseline import MAX_SOURCE_RUNS
from tests.utilities.posix_shell import run_posix_shell, skip_without_posix_shell

pytestmark = [pytest.mark.unit, pytest.mark.fast]

WORKFLOW = Path(__file__).resolve().parents[3] / ".github" / "workflows" / "fast-duration-baseline-refresh.yml"


@cache
def load() -> dict[str, Any]:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def job(name: str = "refresh") -> dict[str, Any]:
    return load()["jobs"][name]


def all_run_text(name: str = "refresh") -> str:
    return "\n".join(step.get("run", "") for step in job(name)["steps"] if "run" in step)


def test_refresh_runs_weekly_and_on_demand() -> None:
    triggers = load()[True]
    assert "schedule" in triggers
    assert "workflow_dispatch" in triggers
    assert len(triggers["schedule"]) == 1
    assert re.fullmatch(r"\d+ \d+ \* \* \d", triggers["schedule"][0]["cron"])


@pytest.mark.parametrize("name", ["refresh", "medium"])
def test_refresh_holds_only_contents_and_pull_request_write(name: str) -> None:
    permissions = job(name)["permissions"]
    assert permissions["contents"] == "write"
    assert permissions["pull-requests"] == "write"
    allowed = {"contents", "pull-requests"} | ({"issues"} if name == "refresh" else set())
    for scope, access in permissions.items():
        if scope in allowed:
            continue
        assert access != "write", scope


def test_only_the_refresh_job_may_write_issues() -> None:
    assert job("refresh")["permissions"]["issues"] == "write"
    assert "issues" not in job("medium")["permissions"]
    assert "issues" not in load()["permissions"]


@pytest.mark.parametrize(
    ("name", "prefix"), [("refresh", "chore/fast-baseline-"), ("medium", "chore/medium-durations-")]
)
def test_refresh_never_pushes_to_develop_or_merges(name: str, prefix: str) -> None:
    text = all_run_text(name)
    assert "git push origin develop" not in text
    assert "gh pr merge" not in text
    assert "--base develop" in text
    assert prefix in text


@pytest.mark.parametrize("name", ["refresh", "medium"])
def test_refresh_opens_at_most_one_pr(name: str) -> None:
    text = all_run_text(name)
    assert len(re.findall(r"gh pr create", text)) == 1
    assert 'gh pr list --head "$BRANCH"' in text


def test_refresh_bounds_and_logs_api_calls() -> None:
    text = all_run_text()
    assert "API_CALL_BUDGET" in text
    assert "MAX_SOURCE_RUNS" in text
    assert "MAX_PRS_SCAN" in text
    assert "api-calls.log" in text


def test_refresh_rebuilds_and_gate_checks_the_baseline() -> None:
    text = all_run_text()
    assert "scripts.build_fast_duration_baseline build" in text
    assert "scripts.build_fast_duration_baseline check" in text
    assert "tests/fixtures/fast_tier_baseline" in text
    assert "--collected-ids" in text


def test_refresh_job_no_longer_touches_the_medium_durations() -> None:
    text = all_run_text()
    assert "medium-refresh" not in text
    assert "t2-medium" not in text
    assert "tests/fixtures/medium_shard_durations.json" not in text


def test_refresh_only_commits_the_baseline() -> None:
    text = all_run_text()
    assert "git add tests/fixtures/fast_tier_baseline quality/docs-reference-inventory.json" in text


def test_medium_job_only_commits_the_medium_durations() -> None:
    text = all_run_text("medium")
    assert "git add tests/fixtures/medium_shard_durations.json quality/docs-reference-inventory.json" in text
    assert "fast_tier_baseline" not in text


def test_jobs_are_independent_so_a_medium_failure_cannot_stop_the_fast_pr() -> None:
    for name in ("refresh", "medium"):
        assert "needs" not in job(name)


def test_medium_job_scans_only_successful_develop_push_trunk_runs() -> None:
    text = all_run_text("medium")
    assert "gh run list --workflow trunk.yml --branch develop --event push --status success" in text
    assert '--limit "$MAX_RUNS_SCAN"' in text
    assert step_named("Fetch the five newest", "medium")["env"]["MAX_RUNS_SCAN"] == "30"


def test_medium_job_keeps_five_runs_with_every_unexpired_medium_artifact() -> None:
    text = all_run_text("medium")
    assert step_named("Fetch the five newest", "medium")["env"]["SOURCE_RUNS"] == "5"
    assert "select(.expired | not)" in text
    for shard in range(4):
        assert f"t2-medium-shard-{shard}-" in text
    assert "t2-medium-nodeids-" in text


def test_medium_job_filters_the_refresh_by_the_newest_collected_ids() -> None:
    text = all_run_text("medium")
    assert "scripts.build_fast_duration_baseline medium-refresh" in text
    assert "--collected fast-refresh/medium/collected.txt" in text
    assert "scripts.build_fast_duration_baseline medium-drift" in text
    assert "--projected-durations" in text


def test_medium_pr_body_reports_drift_and_the_before_after_ratio() -> None:
    text = all_run_text("medium")
    assert "cat fast-refresh/drift.md" in text
    assert "max_to_mean_shard_seconds" in text
    assert "projected_max_to_mean_shard_seconds" in text


def _run_step(step: dict[str, Any], tmp_path: Path, stubs: dict[str, str], **env: str) -> subprocess.CompletedProcess:
    skip_without_posix_shell()
    bin_dir = tmp_path / "stubs"
    bin_dir.mkdir()
    for name, body in stubs.items():
        stub = bin_dir / name
        stub.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        stub.chmod(0o755)
    script = step["run"].replace("${{ github.repository }}", "owner/repo").replace("${{ github.run_number }}", "7")
    return run_posix_shell(
        f'export PATH="$PWD/stubs:$PATH"\n{script}',
        cwd=tmp_path,
        env={**os.environ, **env},
        capture_output=True,
        encoding="utf-8",
    )


@pytest.mark.skipif(shutil.which("jq") is None, reason="the source run step uses jq")
def test_refresh_only_accepts_successful_source_runs(tmp_path: Path) -> None:
    def source_run(run_id: int, conclusion: str) -> dict[str, Any]:
        return {
            "id": run_id,
            "path": ".github/workflows/test.yml",
            "event": "pull_request",
            "status": "completed",
            "conclusion": conclusion,
            "head_sha": "abc",
            "head_repository": {"full_name": "owner/repo"},
            "created_at": f"2026-01-0{run_id}T00:00:00Z",
        }

    runs = tmp_path / "runs.json"
    runs.write_text(
        json.dumps({"workflow_runs": [source_run(1, "success"), source_run(2, "failure")]}), encoding="utf-8"
    )
    gh = f"""case "$*" in
  "pr list"*) echo "5 abc 2026-01-09T00:00:00Z" ;;
  *"runs?head_sha"*) cat "{runs.as_posix()}" ;;
  *"/artifacts"*) echo 99 ;;
  "api"*) echo "{{}}" ;;
esac"""

    result = _run_step(
        step_named("Fetch recent merged-PR fast-junit artifacts"),
        tmp_path,
        {
            "gh": gh,
            "python3": 'echo "1 1 develop .github/workflows/test.yml"',
        },
        GITHUB_REPOSITORY="owner/repo",
        GITHUB_OUTPUT=str(tmp_path / "output"),
        GITHUB_STEP_SUMMARY=str(tmp_path / "summary"),
        API_CALL_BUDGET="100",
        MAX_PRS_SCAN="5",
        TRUNK_RUNS="1",
    )

    manifest = tmp_path / "fast-refresh" / "manifest.json"
    assert manifest.exists(), result.stdout + result.stderr
    assert [entry["run_id"] for entry in json.loads(manifest.read_text(encoding="utf-8"))] == [1]


def step_index(name_fragment: str, name: str = "refresh") -> int:
    for index, step in enumerate(job(name)["steps"]):
        if name_fragment in step.get("name", ""):
            return index
    raise AssertionError(name_fragment)


def step_named(name_fragment: str, name: str = "refresh") -> dict[str, Any]:
    return job(name)["steps"][step_index(name_fragment, name)]


def test_medium_inventory_is_regenerated_after_the_rebuild_and_before_the_commit() -> None:
    regenerate = step_index("Regenerate the docs reference inventory", "medium")
    verify = step_index("Verify the docs reference inventory is current", "medium")
    assert step_index("Rebuild the medium-shard durations", "medium") < step_index("Check for medium", "medium")
    assert step_index("Check for medium", "medium") < regenerate < verify
    assert verify < step_index("Create medium durations PR", "medium")
    for fragment in ("Regenerate the docs reference inventory", "Verify the docs reference inventory is current"):
        assert step_named(fragment, "medium")["if"] == "steps.check.outputs.changed == 'true'"


def test_medium_pr_uses_the_existing_pr_token_so_runs_start_unapproved() -> None:
    expected = "${{ secrets.CROSS_SURFACE_BASELINE_PR_TOKEN || github.token }}"
    assert step_named("Checkout code", "medium")["with"]["token"] == expected
    assert step_named("Create medium durations PR", "medium")["env"]["GH_TOKEN"] == expected


def test_inventory_is_regenerated_after_the_shards_and_before_the_commit() -> None:
    regenerate = step_index("Regenerate the docs reference inventory")
    assert step_index("Build the refreshed baseline") < regenerate
    assert step_index("Check for baseline changes") < regenerate
    assert regenerate < step_index("Create refresh PR")
    assert step_named("Regenerate the docs reference inventory")["run"].strip() == (
        "uv run -- python scripts/doc_reference_inventory.py"
    )


def test_stale_inventory_fails_the_refresh_with_a_clear_message() -> None:
    verify = step_named("Verify the docs reference inventory is current")
    assert step_index("Regenerate the docs reference inventory") < step_index(
        "Verify the docs reference inventory is current"
    )
    assert step_index("Verify the docs reference inventory is current") < step_index("Create refresh PR")
    assert "scripts/doc_reference_inventory.py --check" in verify["run"]
    assert "::error::" in verify["run"]
    assert "exit 1" in verify["run"]


def test_inventory_steps_only_run_when_the_baseline_changed() -> None:
    for fragment in ("Regenerate the docs reference inventory", "Verify the docs reference inventory is current"):
        assert step_named(fragment)["if"] == "steps.check.outputs.changed == 'true'"


def test_refresh_pr_uses_the_existing_pr_token_so_runs_start_unapproved() -> None:
    expected = "${{ secrets.CROSS_SURFACE_BASELINE_PR_TOKEN || github.token }}"
    assert step_named("Checkout code")["with"]["token"] == expected
    assert step_named("Create refresh PR")["env"]["GH_TOKEN"] == expected


def test_medium_pr_supersedes_earlier_open_refresh_prs_after_opening_the_new_one() -> None:
    text = all_run_text("medium")
    assert text.index("gh pr create") < text.index("gh pr close")
    assert 'startswith(\\"chore/medium-durations-\\")' in text
    assert 'select(.headRefName != \\"$BRANCH\\")' in text
    assert "Superseded by #$NEW_NUMBER" in text
    assert text.count("gh pr close") == 1


@pytest.mark.parametrize(
    ("name", "create", "prefix"),
    [
        ("refresh", "Create refresh PR", "chore/fast-baseline-"),
        ("medium", "Create medium durations PR", "chore/medium-durations-"),
    ],
)
def test_a_run_that_found_an_earlier_open_refresh_fails_after_its_own_work(name: str, create: str, prefix: str) -> None:
    find_index = step_index("Find earlier refresh pull requests left open", name)
    fail_index = step_index("Fail when an earlier refresh was left unmerged", name)
    assert find_index < step_index(create, name) < fail_index == len(job(name)["steps"]) - 1

    find = job(name)["steps"][find_index]
    assert "if" not in find
    assert find["env"]["HEAD_PREFIX"] == prefix
    assert 'startswith(\\"$HEAD_PREFIX\\")' in find["run"]
    assert "gh pr close" not in find["run"] and "gh pr create" not in find["run"]
    assert 'echo "open=$OPEN" >> "$GITHUB_OUTPUT"' in find["run"]

    fail = job(name)["steps"][fail_index]
    assert fail["if"] == "steps.earlier.outputs.open != ''"
    assert fail["env"]["EARLIER"] == "${{ steps.earlier.outputs.open }}"
    assert "::error::" in fail["run"] and "$EARLIER" in fail["run"]
    assert fail["run"].rstrip().endswith("exit 1")


CEILING_PATH = "quality/fast-duration-ceiling.json"
OVER_TITLE = "Fast-tier duration is over its ceiling"


def test_refresh_pr_is_not_blocked_by_the_ceiling_output() -> None:
    assert step_named("Create refresh PR")["if"] == "steps.check.outputs.changed == 'true'"
    ceiling = step_named("Check the refreshed baseline against the ceiling")
    assert ceiling["id"] == "ceiling"
    assert step_index("Gate-check the refreshed baseline") < step_index(
        "Check the refreshed baseline against the ceiling"
    )
    assert step_index("Check the refreshed baseline against the ceiling") < step_index("Create refresh PR")
    assert "ceiling-check" in ceiling["run"]
    assert "--previous fast-refresh/previous-baseline" in ceiling["run"]
    assert "over=true" in ceiling["run"]


def test_previous_baseline_is_copied_before_the_build_overwrites_it() -> None:
    build = step_named("Build the refreshed baseline")["run"]
    assert build.index("fast-refresh/previous-baseline") < build.index("scripts.build_fast_duration_baseline build")


@pytest.mark.skipif(sys.platform == "win32" or shutil.which("jq") is None, reason="duration alerts use jq on Ubuntu")
@pytest.mark.parametrize(
    ("name", "key"),
    [
        ("Open or update the over-ceiling issue", "ISSUE_TITLE"),
        ("Open, update or close the normalized trend issue", "ALARM_TITLE"),
    ],
)
def test_duration_alerts_never_reuse_a_human_issue_or_pull_request(name: str, key: str) -> None:
    step = step_named(name)
    title = step["env"][key]
    selector = next(line for line in step["run"].splitlines() if "jq -r --arg title" in line).split("'")[1]
    bot = {"user": {"id": 41898282}, "title": title, "number": 123}
    others = [dict(bot, user={"id": 9}), dict(bot, pull_request={}), dict(bot, title="unrelated")]
    for pages, expected in [([others], ""), ([others, [bot]], "123")]:
        result = subprocess.run(
            ["bash", "-c", 'jq -r --arg title "$1" "$2"', "bash", title, selector],
            input=json.dumps(pages),
            text=True,
            capture_output=True,
            check=True,
        )
        assert result.stdout.strip() == expected


def test_over_ceiling_opens_or_updates_one_issue_and_still_commits_the_baseline() -> None:
    step = step_named("Open or update the over-ceiling issue")
    assert step["id"] == "issue"
    assert step["if"] == "steps.ceiling.outputs.over == 'true'"
    assert step["env"]["GH_TOKEN"] == "${{ github.token }}"
    text = step["run"]
    assert text.count("gh issue create") == 1
    assert "gh issue edit" in text
    assert OVER_TITLE in step["env"]["ISSUE_TITLE"]
    assert "scripts.duration_refresh_report over-ceiling-issue" in text
    assert "--previous fast-refresh/previous-baseline" in text
    assert "number=$NUMBER" in text
    assert "exit 1" not in text
    assert "::error::" not in text
    assert step_index("Check the refreshed baseline against the ceiling") < step_index(
        "Open or update the over-ceiling issue"
    )


def test_ceiling_state_is_recorded_after_the_issue_and_before_the_change_check() -> None:
    step = step_named("Record the ceiling state in the baseline manifest")
    assert step["env"]["ISSUE_NUMBER"] == "${{ steps.issue.outputs.number }}"
    assert "scripts.build_fast_duration_baseline ceiling-state" in step["run"]
    assert '--issue "$ISSUE_NUMBER"' in step["run"]
    assert "--ceiling quality/fast-duration-ceiling.json" in step["run"]
    assert step_index("Open or update the over-ceiling issue") < step_index("Record the ceiling state")
    assert step_index("Record the ceiling state") < step_index("Check for baseline changes")


def test_refresh_pr_body_carries_the_report_and_the_over_ceiling_issue() -> None:
    step = step_named("Create refresh PR")
    assert step["env"]["ISSUE_NUMBER"] == "${{ steps.issue.outputs.number }}"
    assert "cat fast-refresh/report.md" in step["run"]
    assert "see issue #$ISSUE_NUMBER" in step["run"]


def test_refresh_budget_covers_the_jobs_calls_added_for_the_step_medians() -> None:
    fetch = step_named("Fetch recent merged-PR fast-junit artifacts")
    env = fetch["env"]
    trunk = 1 + 2 * int(env["TRUNK_RUNS"])
    bound = 1 + 2 * int(env["MAX_PRS_SCAN"]) + 2 * MAX_SOURCE_RUNS + trunk
    assert int(env["API_CALL_BUDGET"]) == bound
    assert int(env["MAX_PRS_SCAN"]) >= MAX_SOURCE_RUNS
    run = fetch["run"]
    assert 'api_call "run $run_id jobs"' in run
    assert "gh run list --workflow trunk.yml --branch develop --event push --status success" in run
    assert 'api_call "run $trunk_id jobs"' in run
    assert "fast-junit-trunk-$trunk_sha" in run


def test_refresh_summary_reports_medians_trends_and_alarm_state() -> None:
    step = step_named("Report CPU-model medians")
    assert "scripts.duration_refresh_report fast-report" in step["run"]
    assert "--jobs-dir fast-refresh/jobs" in step["run"]
    assert "--trunk-dir fast-refresh/trunk" in step["run"]
    assert "$GITHUB_STEP_SUMMARY" in step["run"]
    assert step_index("Record the ceiling state") < step_index("Report CPU-model medians")
    assert step_index("Report CPU-model medians") < step_index("Create refresh PR")


def test_trend_alarm_replaces_the_raw_median_workflow_with_one_issue() -> None:
    step = step_named("Open, update or close the normalized trend issue")
    text = step["run"]
    assert step["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert step["env"]["ALARM"] == "${{ steps.report.outputs.alarm }}"
    assert text.count("gh issue create") == 1
    assert "gh issue edit" in text
    assert "gh issue close" in text
    assert not (WORKFLOW.parent / "trunk-duration-trend.yml").exists()


def test_medium_job_reports_path_growth_and_trend_into_the_summary_and_pr_body() -> None:
    text = all_run_text("medium")
    step = step_named("Report the medium path", "medium")
    assert "scripts.duration_refresh_report medium-report" in step["run"]
    assert "$GITHUB_STEP_SUMMARY" in step["run"]
    assert step_index("Rebuild the medium-shard durations", "medium") < step_index("Report the medium path", "medium")
    assert step_index("Report the medium path", "medium") < step_index("Create medium durations PR", "medium")
    assert "cat fast-refresh/medium-report.md" in text
    assert 'gh api "repos/${{ github.repository }}/actions/runs/$run_id/jobs?per_page=100"' in text
    assert 'name=$(printf \'%s\\n\' "$names" | grep "^t2-medium-nodeids-" | sed -n 1p)' in text
    assert "sha.txt" in text


def test_refresh_never_writes_the_ceiling_file() -> None:
    for name in ("refresh", "medium"):
        for line in all_run_text(name).splitlines():
            if CEILING_PATH in line:
                assert "--ceiling" in line or "::error::" in line, line
            if line.strip().startswith("git add"):
                assert CEILING_PATH not in line
    assert not re.search(r">>?\s*\S*fast-duration-ceiling", all_run_text())


def test_summary_is_written_after_the_build_and_before_the_commit_without_running_registry_code() -> None:
    step = step_named("Write the refresh summary")
    assert step["if"] == "steps.check.outputs.changed == 'true'"
    assert step_index("Check for baseline changes") < step_index("Write the refresh summary")
    assert step_index("Write the refresh summary") < step_index("Create refresh PR")
    run = step["run"]
    assert "scripts.build_fast_duration_baseline summary" in run
    assert "--previous fast-refresh/previous-baseline" in run
    assert "--baseline tests/fixtures/fast_tier_baseline" in run
    assert "npx" not in all_run_text()


def test_refresh_commits_the_whole_baseline_directory_with_its_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    repo = tmp_path / "repo"
    baseline = "tests/fixtures/fast_tier_baseline"
    tracked = [f"{baseline}/existing.json", "quality/docs-reference-inventory.json", "unrelated.txt"]
    for name in tracked:
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text("old\n", encoding="utf-8")

    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, encoding="utf-8").stdout

    git("init", "-q", "-b", "develop")
    git("config", "user.email", "t@t")
    git("config", "user.name", "t")
    git("config", "commit.gpgsign", "false")
    git("add", ".")
    git("commit", "-q", "-m", "base")
    git("init", "-q", "--bare", str(tmp_path / "origin.git"))
    git("remote", "add", "origin", str(tmp_path / "origin.git"))
    for name in [*tracked, f"{baseline}/added.json"]:
        (repo / name).write_text("new\n", encoding="utf-8")
    reports = repo / "fast-refresh"
    reports.mkdir()
    for name in ("source-runs.md", "report.md", "gate-report.json", "api-calls.log"):
        (reports / name).write_text("", encoding="utf-8")

    step = step_named("Create refresh PR")
    step = {"run": f'cd "{repo.as_posix()}"\n{step["run"]}'}
    result = _run_step(step, tmp_path, {"gh": "exit 0"}, ISSUE_NUMBER="")

    assert result.returncode == 0, result.stdout + result.stderr
    assert sorted(git("show", "--name-only", "--format=", "HEAD").split()) == sorted(
        ["quality/docs-reference-inventory.json", f"{baseline}/added.json", f"{baseline}/existing.json"]
    )


def test_refresh_selects_from_merged_same_repository_pull_requests_newest_first() -> None:
    run = step_named("Fetch recent merged-PR fast-junit artifacts")["run"]
    assert 'gh pr list --state merged --base "$BASELINE_BRANCH" --limit "$MAX_PRS_SCAN"' in run
    assert "--json number,headRefOid,mergedAt,isCrossRepository" in run
    assert "select(.isCrossRepository == false)" in run
    assert "sort_by([.mergedAt, .number]) | reverse" in run
    assert "gh run list --workflow ci.yml" not in run
    assert 'name="fast-junit-$pr_number-$pr_head"' in run
    assert "head_sha=$pr_head&event=pull_request" in run


def selection_filter() -> str:
    run = step_named("Fetch recent merged-PR fast-junit artifacts")["run"]
    match = re.search(r"'(\[\.workflow_runs\[\].*?\| \.id // empty)'", run, re.DOTALL)
    assert match
    return match.group(1)


@pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("jq") is None,
    reason="the selection filter runs under bash and jq on the Linux runner",
)
def test_refresh_picks_the_latest_successful_same_repository_run_created_before_the_merge() -> None:
    def run(run_id: int, created: str, **overrides: Any) -> dict[str, Any]:
        record = {
            "id": run_id,
            "path": ".github/workflows/ci.yml",
            "event": "pull_request",
            "status": "completed",
            "conclusion": "success",
            "head_sha": "abc",
            "head_repository": {"full_name": "Owner/Repo"},
            "created_at": created,
        }
        record.update(overrides)
        return record

    runs = [
        run(1, "2026-12-01T00:00:00Z"),
        run(2, "2026-12-02T00:00:00Z"),
        run(3, "2026-12-03T00:00:00Z", conclusion="failure"),
        run(4, "2026-12-03T01:00:00Z", head_repository={"full_name": "fork/Repo"}),
        run(5, "2026-12-03T02:00:00Z", path=".github/workflows/other.yml"),
        run(6, "2026-12-03T03:00:00Z", status="in_progress", conclusion=None),
        run(7, "2026-12-03T04:00:00Z", head_sha="def"),
        run(8, "2026-12-05T00:00:00Z"),
    ]

    def pick(payload: list[dict[str, Any]], merged: str) -> str:
        result = subprocess.run(
            [
                "bash",
                "-c",
                'jq -r --arg repo owner/repo --arg sha abc --arg merged "$1" --arg path .github/workflows/ci.yml "$2"',
                "bash",
                merged,
                selection_filter(),
            ],
            input=json.dumps({"workflow_runs": payload}),
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip()

    assert pick(runs, "2026-12-04T00:00:00Z") == "2"
    assert pick(list(reversed(runs)), "2026-12-04T00:00:00Z") == "2"
    assert pick(runs, "2026-12-06T00:00:00Z") == "8"
    assert pick(runs, "2026-11-30T00:00:00Z") == ""


def test_refresh_takes_its_run_bounds_from_the_script_and_fails_below_the_floor() -> None:
    fetch = step_named("Fetch recent merged-PR fast-junit artifacts")
    assert "MAX_SOURCE_RUNS" not in fetch["env"]
    run = fetch["run"]
    assert (
        "from scripts.build_fast_duration_baseline import BASELINE_BRANCH, CI_WORKFLOW_PATH, MAX_SOURCE_RUNS, MIN_SOURCE_RUNS"
        in run
    )
    assert '[ "$kept" -lt "$MIN_SOURCE_RUNS" ]' in run
    assert "exit 1" in run.split('"$kept" -lt "$MIN_SOURCE_RUNS"')[1].split("\n          fi")[0].split("\nfi")[0]


def test_medium_fetch_declares_and_counts_every_call_within_its_bound() -> None:
    fetch = step_named("Fetch the five newest", "medium")
    env = fetch["env"]
    per_kept_run = 4 + 1 + 1
    bound = 1 + int(env["MAX_RUNS_SCAN"]) + int(env["SOURCE_RUNS"]) * per_kept_run
    assert int(env["API_CALL_BUDGET"]) == bound
    run = fetch["run"]
    assert '"$calls" -gt "$API_CALL_BUDGET"' in run
    gh_calls = len(re.findall(r"^\s*(?:names=\$\(|if ! )?gh (?:run|api)\b|\$\(gh run list", run, re.MULTILINE))
    assert len(re.findall(r"^\s*api_call \"", run, re.MULTILINE)) == gh_calls


def test_medium_report_normalizes_against_the_pre_refresh_durations_without_extra_downloads() -> None:
    fetch = step_named("Fetch the five newest", "medium")["run"]
    assert "fast-junit-trunk" not in fetch
    drift = step_named("Report medium-shard drift", "medium")["run"]
    assert "cp tests/fixtures/medium_shard_durations.json fast-refresh/medium/previous-durations.json" in drift
    report = step_named("Report the medium path", "medium")["run"]
    assert "--recorded fast-refresh/medium/previous-durations.json" in report
    assert step_index("Report medium-shard drift", "medium") < step_index(
        "Rebuild the medium-shard durations", "medium"
    )


def test_trend_issue_is_closed_only_when_the_alarm_is_armed_and_quiet() -> None:
    report = step_named("Report CPU-model medians")["run"]
    assert "armed=$(jq -r .armed fast-refresh/alarm.json)" in report
    step = step_named("Open, update or close the normalized trend issue")
    assert step["env"]["ARMED"] == "${{ steps.report.outputs.armed }}"
    text = step["run"]
    assert 'elif [ "$ARMED" = "true" ] && [ -n "$EXISTING" ]; then' in text
    assert text.index("gh issue close") > text.index('"$ARMED" = "true"')
