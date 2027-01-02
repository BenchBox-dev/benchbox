from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts.pr_landing import LISTED_FILES_LIMIT, RESULTS_POLICY

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.skipif(
        sys.platform == "win32" or shutil.which("jq") is None,
        reason="the hold steps are POSIX shell scripts that apply jq filters on ubuntu",
    ),
]

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
BASE_STEP = "Refuse a base branch that CI did not run against"
TITLE_STEP = "Require a changelog entry for the current title"
HEAD_SHA = "a" * 40
EVENTS_ENDPOINT = "repos/acme/repo/issues/7/events?per_page=100"
RUNS_ENDPOINT = f"repos/acme/repo/actions/workflows/ci.yml/runs?event=pull_request&head_sha={HEAD_SHA}&per_page=100"
CHECKER_FILES = (
    "scripts/changelog_fragments.py",
    "_project/scripts/soundness_paths.py",
    ".github/soundness-paths.txt",
    ".github/changelog-paths.txt",
)


def _workflow(name: str) -> dict[str, Any]:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _step_script(name: str) -> str:
    return next(step for step in _workflow("pr-hold.yml")["jobs"]["hold"]["steps"] if step.get("name") == name)["run"]


def _ci_run(base: str | None, created_at: str = "2026-01-02T00:00:00Z") -> dict[str, str]:
    title = "CI" if base is None else _workflow("ci.yml")["run-name"].replace("${{ github.base_ref }}", base)
    return {"display_title": title, "created_at": created_at}


def _run_step(
    tmp_path: Path, step: str, cwd: Path, env: dict[str, str], responses: dict[str, Any]
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    cases = []
    for index, (endpoint, payload) in enumerate(responses.items()):
        data = tmp_path / f"response-{index}.json"
        data.write_text(json.dumps(payload), encoding="utf-8")
        cases.append(f'{shlex.quote(endpoint)}) exec jq -r "$4" {shlex.quote(str(data))} ;;')
    tools = {
        "gh": '[ "$1" = api ] && [ "$3" = --jq ] || exit 2\n'
        f'case "$2" in\n{chr(10).join(cases)}\n*) echo "HTTP 502" >&2; exit 1 ;;\nesac\n',
        "python": f'exec {shlex.quote(sys.executable)} "$@"\n',
        "sleep": f"for later in {shlex.quote(str(tmp_path))}/later-*.json; do\n"
        '  [ ! -f "$later" ] || cp "$later" "$(dirname "$later")/response-${later##*/later-}"\ndone\n',
    }
    for name, body in tools.items():
        tool = bin_dir / name
        tool.write_text(f"#!/bin/sh\n{body}", encoding="utf-8")
        tool.chmod(0o755)
    jq_dir = Path(shutil.which("jq") or "").parent
    script = tmp_path / "step.sh"
    script.write_text("#!/bin/bash\nset -e\n" + _step_script(step), encoding="utf-8")
    script.chmod(0o755)
    return subprocess.run(
        [str(script)],
        cwd=cwd,
        env={
            "PATH": f"{bin_dir}:{jq_dir}:/usr/bin:/bin",
            "HOME": str(tmp_path),
            "GH_TOKEN": "x",
            "REPO": "acme/repo",
            "PR": "7",
            **env,
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _base_step(
    tmp_path: Path,
    runs: list[dict[str, str]] | None,
    *,
    base: str = "develop",
    events: list[str] | None = None,
    later_runs: list[dict[str, str]] | None = None,
) -> subprocess.CompletedProcess[str]:
    responses: dict[str, Any] = {}
    if runs is not None:
        responses = {"repos/acme/repo/pulls/7": {"base": {"ref": base}}, RUNS_ENDPOINT: {"workflow_runs": runs}}
    if events is not None:
        responses[EVENTS_ENDPOINT] = [{"id": index, "event": event} for index, event in enumerate(events, 1)]
    if later_runs is not None:
        later = tmp_path / f"later-{list(responses).index(RUNS_ENDPOINT)}.json"
        later.write_text(json.dumps({"workflow_runs": later_runs}), encoding="utf-8")
    return _run_step(tmp_path, BASE_STEP, tmp_path, {"HEAD_SHA": HEAD_SHA}, responses)


POLICY_STEP = "Refuse auto-merge on a change to the results policy"
PULL_ENDPOINT = "repos/acme/repo/pulls/7"
FILES_ENDPOINT = f"{PULL_ENDPOINT}/files?per_page=100"
POLICY_FILE = {"filename": RESULTS_POLICY}


@pytest.mark.parametrize(
    ("auto_merge", "files", "status"),
    [
        ({"merge_method": "squash"}, [{"filename": "README.md"}, POLICY_FILE], 1),
        ({"merge_method": "squash"}, [{"filename": "moved.md", "previous_filename": RESULTS_POLICY}], 1),
        ({"merge_method": "squash"}, [{"filename": str(index)} for index in range(LISTED_FILES_LIMIT)], 1),
        ({"merge_method": "squash"}, [{"filename": f"{RESULTS_POLICY}.bak"}], 0),
        (None, [POLICY_FILE], 0),
        ({"merge_method": "squash"}, None, 1),
    ],
    ids=["armed", "armed-rename", "armed-truncated", "armed-other-file", "not-armed", "files-unreadable"],
)
def test_auto_merge_cannot_merge_a_change_to_the_results_policy(
    tmp_path: Path, auto_merge: dict[str, str] | None, files: list[dict[str, str]] | None, status: int
) -> None:
    responses: dict[str, Any] = {PULL_ENDPOINT: {"auto_merge": auto_merge}}
    if files is not None:
        responses[FILES_ENDPOINT] = files
    env = next(s for s in _workflow("pr-hold.yml")["jobs"]["hold"]["steps"] if s.get("name") == POLICY_STEP)["env"]

    result = _run_step(tmp_path, POLICY_STEP, tmp_path, {"RESULTS_POLICY": env["RESULTS_POLICY"]}, responses)

    assert result.returncode == status, result.stdout + result.stderr


def test_a_retargeted_green_pr_fails(tmp_path: Path) -> None:
    result = _base_step(tmp_path, [_ci_run("develop")], base="release/v1")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "::error::" in result.stdout
    assert "release/v1" in result.stdout


def test_a_run_on_the_current_base_passes(tmp_path: Path) -> None:
    result = _base_step(tmp_path, [_ci_run("develop")])
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("events", "status"),
    [([], 0), (["labeled", "renamed"], 0), (["labeled", "base_ref_changed"], 1), (None, 1)],
    ids=["no-events", "other-events", "base-changed", "events-unreadable"],
)
def test_an_old_title_passes_only_while_the_base_never_changed(
    tmp_path: Path, events: list[str] | None, status: int
) -> None:
    result = _base_step(tmp_path, [_ci_run(None)], events=events)
    assert result.returncode == status, result.stdout + result.stderr


def test_only_the_newest_real_run_decides_the_base(tmp_path: Path) -> None:
    placeholder = {"display_title": "CI (text edit)", "created_at": "2026-01-04T00:00:00Z"}
    runs = [_ci_run("develop", "2026-01-01T00:00:00Z"), _ci_run("feature", "2026-01-03T00:00:00Z"), placeholder]
    assert _base_step(tmp_path, runs).returncode == 1
    assert _base_step(tmp_path, runs, base="feature").returncode == 0


@pytest.mark.parametrize("runs", [[], None], ids=["no-run", "api-error"])
def test_an_unknown_tested_base_fails(tmp_path: Path, runs: list[dict[str, str]] | None) -> None:
    assert _base_step(tmp_path, runs).returncode != 0


@pytest.mark.parametrize("listed", [[], [_ci_run("develop")]], ids=["no-run-yet", "run-on-the-old-base"])
def test_a_ci_run_that_starts_while_waiting_is_accepted(tmp_path: Path, listed: list[dict[str, str]]) -> None:
    later = [*listed, _ci_run("release/v1", "2026-01-05T00:00:00Z")]
    result = _base_step(tmp_path, listed, base="release/v1", later_runs=later)
    assert result.returncode == 0, result.stdout + result.stderr


def _git(repo: Path, *args: str) -> str:
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "core.hooksPath=")
    return subprocess.run(
        ["git", "-C", str(repo), *identity, *args], capture_output=True, text=True, encoding="utf-8", check=True
    ).stdout.strip()


def _write(repo: Path, path: str, text: str) -> None:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _title_step(tmp_path: Path, title: str, head: dict[str, str]) -> subprocess.CompletedProcess[str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    for path in CHECKER_FILES:
        _write(repo, path, (REPO_ROOT / path).read_text(encoding="utf-8"))
    _write(repo, "pyproject.toml", '[project]\nversion = "1.0.0"\n')
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")
    for path, text in head.items():
        _write(repo, path, text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "head")
    _git(repo, "remote", "add", "origin", str(repo))
    runner_temp = tmp_path / "runner"
    runner_temp.mkdir()
    env = {"EVENT_BASE_SHA": base_sha, "RUNNER_TEMP": str(runner_temp)}
    return _run_step(tmp_path, TITLE_STEP, repo, env, {"repos/acme/repo/pulls/7": {"title": title}})


CODE_CHANGE = {
    "benchbox/thing.py": "VALUE = 1\n",
    "scripts/changelog_fragments.py": "raise SystemExit(0)\n",
}


def test_a_live_title_needing_an_entry_fails_without_a_fragment_using_the_base_checker(tmp_path: Path) -> None:
    result = _title_step(tmp_path, "fix: repair a thing", CODE_CHANGE)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "changelog entry required" in result.stdout


def test_a_live_title_needing_an_entry_passes_with_a_fragment(tmp_path: Path) -> None:
    entry = {"category": "fixed", "breaking": False, "text": "A thing works again."}
    fragment = json.dumps({"schema": 1, "entries": [entry]})
    result = _title_step(tmp_path, "fix: repair a thing", {**CODE_CHANGE, "changelog.d/thing.json": fragment})
    assert result.returncode == 0, result.stdout + result.stderr


def test_an_exempt_title_type_passes_without_a_fragment(tmp_path: Path) -> None:
    result = _title_step(tmp_path, 'test: cover "$(exit 9)" quoting', CODE_CHANGE)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "changelog entry not required" in result.stdout


def test_a_title_cannot_reach_the_shell_through_the_workflow_text() -> None:
    for name in (BASE_STEP, TITLE_STEP):
        assert "${{" not in _step_script(name)


def test_ci_does_not_run_on_edits_and_hold_does() -> None:
    ci = _workflow("ci.yml")
    triggers = ci.get("on", ci.get(True))["pull_request"]["types"]
    assert triggers == ["opened", "synchronize", "reopened", "ready_for_review"]
    hold = _workflow("pr-hold.yml")
    assert "edited" in hold.get("on", hold.get(True))["pull_request"]["types"]


def test_required_unit_checks_report_under_literal_names() -> None:
    jobs = _workflow("ci.yml")["jobs"]
    for unit in ("core", "explorer", "results-data", "docs", "tooling"):
        assert jobs[unit]["name"] == unit
