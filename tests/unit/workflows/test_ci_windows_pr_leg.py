from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = [pytest.mark.unit, pytest.mark.fast]

WORKFLOWS_DIR = Path(__file__).resolve().parents[3] / ".github" / "workflows"
NEEDED = "needs.ci-paths.outputs.windows-leg-needed == 'true'"


def _jobs(name: str) -> dict[str, Any]:
    return yaml.safe_load((WORKFLOWS_DIR / name).read_text(encoding="utf-8"))["jobs"]


def _step(job: dict[str, Any], name: str) -> dict[str, Any]:
    return next(step for step in job["steps"] if step.get("name") == name)


def _marker(command: str) -> str:
    match = re.search(r'-m "([^"]+)"', command)
    assert match, command
    return match.group(1)


def test_windows_leg_runs_only_when_the_selection_needs_it() -> None:
    job = _jobs("ci.yml")["windows-tests"]

    assert job["needs"] == "ci-paths"
    assert job["if"] == "${{ " + NEEDED + " }}"
    assert job["runs-on"] == "windows-latest"
    assert not job.get("continue-on-error")


def test_windows_leg_uses_the_nightly_windows_python_and_marker() -> None:
    job = _jobs("ci.yml")["windows-tests"]
    nightly = _jobs("nightly-v2.yml")["windows"]

    ours = _step(job, "Run the selected and changed test files on Windows")["run"]
    theirs_step = _step(nightly, "Run fast tests")
    theirs = theirs_step["run"]
    assert _marker(ours) == _marker(theirs)
    assert "--timeout=120" in ours and "--timeout=120" in theirs
    assert theirs_step["env"]["BENCHBOX_MAX_XDIST_WORKERS"] == "4"
    assert _step(job, "Set up Python 3.12")["with"]["python-version"] == "3.12"
    assert job["timeout-minutes"] < nightly["timeout-minutes"]


def test_worker_blocked_on_a_child_is_identified(tmp_path: Path) -> None:
    (tmp_path / "conftest.py").write_text(
        "from _benchbox_pytest_xdist_safety import _report_running_tests\n"
        "def pytest_configure(config):\n"
        "    if not hasattr(config, 'workerinput'):\n"
        "        _report_running_tests(config, 0.1)\n",
        encoding="utf-8",
    )
    (tmp_path / "test_probe.py").write_text(
        "import subprocess, sys\n"
        "def test_waiting_for_child():\n"
        "    subprocess.run([sys.executable, '-c', 'import time; time.sleep(3)'], timeout=5, check=True)\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "xdist.plugin",
            "-p",
            "pytest_timeout",
            "-n1",
            "--timeout=1",
            "--timeout-method=thread",
            "--max-worker-restart=0",
            "-q",
            "test_probe.py",
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "PYTHONPATH": str(WORKFLOWS_DIR.parents[1]),
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "PYTEST_ADDOPTS": "",
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == pytest.ExitCode.TESTS_FAILED, result.stdout + result.stderr
    assert "[benchbox] Still running: test_probe.py::test_waiting_for_child" in result.stderr
    assert "crashed while running" in result.stdout


def test_windows_leg_runs_the_files_published_by_ci_paths() -> None:
    jobs = _jobs("ci.yml")
    select = _step(jobs["ci-paths"], "Select tests for the Windows leg")
    upload = _step(jobs["ci-paths"], "Upload coverage selection")
    run = _step(jobs["windows-tests"], "Run the selected and changed test files on Windows")
    download = _step(jobs["windows-tests"], "Download coverage selection")

    assert select["id"] == "windows-select"
    assert "windows-targets" in select["run"]
    assert "--selection-in coverage-selection.json" in select["run"]
    assert "--changed-in .ci-paths/changed.txt" in select["run"]
    assert "windows-test-files.txt" in upload["with"]["path"]
    assert upload["with"]["name"] == download["with"]["name"]
    assert "coverage-selection/windows-test-files.txt" in run["run"]
    assert run["shell"] == "bash"
    assert run["env"]["BENCHBOX_MAX_XDIST_WORKERS"] == "4"
    assert jobs["ci-paths"]["outputs"]["windows-leg-needed"] == "${{ steps.windows-select.outputs.windows-leg-needed }}"


def test_windows_leg_trigger_covers_tests_scripts_project_scripts_and_benchbox_python() -> None:
    select = _step(_jobs("ci.yml")["ci-paths"], "Select tests for the Windows leg")["run"]
    pattern = re.search(r"grep -qE '([^']+)' \.ci-paths/changed\.txt", select)
    assert pattern, select
    trigger = re.compile(pattern.group(1))

    for path in (
        "tests/unit/test_module_state_guard.py",
        "tests/unit/scripts/test_check_doc_anchors.py",
        "scripts/sqlglot_delivery.py",
        "_project/scripts/preflight_targets.py",
        "benchbox/core/runner.py",
    ):
        assert trigger.search(path), path
    for path in ("README.md", "tests/fixtures/data.json", "examples/run.py", ".github/workflows/ci.yml"):
        assert not trigger.search(path), path


def test_windows_leg_gates_the_required_core_aggregate() -> None:
    core = _jobs("ci.yml")["core"]
    run = "\n".join(step.get("run", "") for step in core["steps"])

    assert "windows-tests" in core["needs"]
    assert f"--expect windows-tests=${{{{ {NEEDED} }}}}" in run


def test_windows_leg_has_no_secrets_and_pinned_actions() -> None:
    job = _jobs("ci.yml")["windows-tests"]
    pinned = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")

    for step in job["steps"]:
        if "uses" in step:
            assert pinned.match(step["uses"]), step["uses"]
    assert "secrets." not in yaml.safe_dump(job)
    assert _step(job, "Checkout code")["with"]["persist-credentials"] is False


@pytest.mark.parametrize(("count", "status"), [(0, 1), (1, 5), (1, 1), (1000, 0)])
def test_windows_leg_executes_target_file_and_preserves_pytest_result(tmp_path: Path, count: int, status: int) -> None:
    bash = shutil.which("bash")
    assert bash is not None
    run = _step(_jobs("ci.yml")["windows-tests"], "Run the selected and changed test files on Windows")["run"]
    targets = [f"tests/unit/long_directory_name/test_target_{index:04d}.py" for index in range(count)]
    selection = tmp_path / "coverage-selection"
    selection.mkdir()
    (selection / "windows-test-files.txt").write_text(
        "".join(f"{target}\n" for target in targets), encoding="utf-8", newline="\n"
    )
    binaries = tmp_path / "bin"
    binaries.mkdir()
    uv = binaries / "uv"
    uv.write_text('#!/usr/bin/env bash\nshift 3\nexec python "$@"\n', encoding="utf-8", newline="\n")
    uv.chmod(0o755)
    (tmp_path / "pytest.py").write_text(
        "import json, pathlib\n"
        "def main(args):\n"
        "    pathlib.Path('called.json').write_text(json.dumps(args), encoding='utf-8')\n"
        f"    return {status}\n",
        encoding="utf-8",
    )
    (tmp_path / "step.sh").write_text(run, encoding="utf-8", newline="\n")
    result = subprocess.run(
        [bash, "step.sh"],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": str(binaries) + os.pathsep + os.environ["PATH"],
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.txt"),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    expected = 0 if status == 5 else status
    if not targets:
        expected = 1
    assert result.returncode == expected, result.stderr
    called = tmp_path / "called.json"
    if not targets:
        assert not called.exists()
        assert "::error::" in result.stdout
        assert "empty test target file" in (tmp_path / "summary.txt").read_text(encoding="utf-8")
        return
    args = json.loads(called.read_text(encoding="utf-8"))
    assert args[-count:] == targets
    assert "--timeout=120" in args
    assert args[args.index("-n") + 1] == "auto"
    assert "--dist" not in args
    summary = tmp_path / "summary.txt"
    if status == 5:
        assert "::notice::" in result.stdout
        assert "no tests matching the fast-tier marker" in result.stdout
        assert f"{count} selected test files contained no fast-tier tests" in summary.read_text(encoding="utf-8")
    else:
        assert not summary.exists()


def test_windows_leg_fails_when_a_fast_marked_target_collects_nothing(tmp_path: Path) -> None:
    bash = shutil.which("bash")
    assert bash is not None
    run = _step(_jobs("ci.yml")["windows-tests"], "Run the selected and changed test files on Windows")["run"]
    selection = tmp_path / "coverage-selection"
    selection.mkdir()
    target = tmp_path / "tests" / "test_fast_target.py"
    target.parent.mkdir()
    target.write_text("import pytest\npytestmark = [pytest.mark.fast]\n", encoding="utf-8")
    (selection / "windows-test-files.txt").write_text("tests/test_fast_target.py\n", encoding="utf-8", newline="\n")
    binaries = tmp_path / "bin"
    binaries.mkdir()
    uv = binaries / "uv"
    uv.write_text('#!/usr/bin/env bash\nshift 3\nexec python "$@"\n', encoding="utf-8", newline="\n")
    uv.chmod(0o755)
    (tmp_path / "pytest.py").write_text("def main(args):\n    return 5\n", encoding="utf-8")
    (tmp_path / "step.sh").write_text(run, encoding="utf-8", newline="\n")
    result = subprocess.run(
        [bash, "step.sh"],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": str(binaries) + os.pathsep + os.environ["PATH"],
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.txt"),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 1
    assert "::error::" in result.stdout
    assert "tests/test_fast_target.py" in (tmp_path / "summary.txt").read_text(encoding="utf-8")
