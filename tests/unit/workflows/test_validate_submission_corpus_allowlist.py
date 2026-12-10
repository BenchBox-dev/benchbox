from __future__ import annotations

import shlex
import sys
from pathlib import Path

import pytest
import yaml

from tests.utilities.posix_shell import run_posix_shell, skip_without_posix_shell

pytestmark = [pytest.mark.unit, pytest.mark.medium]

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "validate-submission.yml"


def _run_allowlist(tmp_path: Path, stage_change: str):
    skip_without_posix_shell()
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    job = workflow["jobs"]["validate"]
    script = next(step["run"] for step in job["steps"] if step.get("id") == "corpus-allowlist")
    script = script.replace("uv run -- python", shlex.quote(Path(sys.executable).as_posix()))
    script = script.replace(
        "scripts/validate_submission.py", shlex.quote((REPO_ROOT / "scripts/validate_submission.py").as_posix())
    )
    return run_posix_shell(
        "set -e\n"
        "git init -q && git config user.email t@t && git config user.name t\n"
        "mkdir -p results-data/bundles\n"
        "printf '{}' > results-data/corpus-inventory.json\n"
        "printf '{}' > results-data/bundles/existing.json\n"
        "git add results-data && git commit -qm base\n"
        "export BASE_SHA=$(git rev-parse HEAD)\n"
        f"{stage_change}\n"
        "git rm -q results-data/bundles/existing.json\n"
        "git add results-data && git commit -qm submission\n"
        "export MERGE_SHA=$(git rev-parse HEAD)\n"
        'git checkout -q --detach "$BASE_SHA"\n'
        f"{script}",
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        cwd=tmp_path,
        env={
            "PATH": "/usr/bin:/bin:/usr/local/bin",
            "HOME": tmp_path.as_posix(),
            "USERPROFILE": tmp_path.as_posix(),
            "RUNNER_TEMP": tmp_path.as_posix(),
            "GITHUB_ENV": (tmp_path / "env").as_posix(),
        },
    )


def test_corpus_allowlist_step_fails_closed_on_disallowed_path(tmp_path: Path) -> None:
    run = _run_allowlist(tmp_path, "printf '{}' > results-data/bundles/unexpected.sh")

    assert run.returncode != 0, f"allowlist gate failed open; stderr:\n{run.stderr}"
    assert "disallowed corpus path" in f"{run.stdout}\n{run.stderr}"


def test_corpus_allowlist_step_passes_for_only_supported_data(tmp_path: Path) -> None:
    run = _run_allowlist(tmp_path, "printf '{}' > results-data/bundles/bundle.json")

    assert run.returncode == 0, run.stdout + run.stderr
    assert not (tmp_path / "results-data/bundles/bundle.json").exists()
    assert (tmp_path / "results-data/bundles/existing.json").is_file()


@pytest.mark.skipif(sys.platform == "win32", reason="Requires POSIX file modes and symlinks")
@pytest.mark.parametrize(
    ("stage_change", "reason"),
    [
        ("ln -s ../corpus-inventory.json results-data/bundles/link.json", "symlinks are not allowed"),
        (
            "printf '{}' > results-data/bundles/executable.json && chmod +x results-data/bundles/executable.json",
            "executable file is not allowed",
        ),
    ],
)
def test_corpus_allowlist_checks_file_types_in_the_pr_tree(tmp_path: Path, stage_change: str, reason: str) -> None:
    run = _run_allowlist(tmp_path, stage_change)

    assert run.returncode == 1, run.stdout + run.stderr
    assert reason in run.stdout


@pytest.mark.skipif(sys.platform == "win32", reason="Requires POSIX file names")
@pytest.mark.parametrize(
    "stage_change",
    [
        "printf '{}' > \"results-data/bundles/accent$(printf '\\303\\251').sh\"",
        'printf \'{}\' > "results-data/bundles/quote\\"d.sh"',
        "printf '{}' > \"results-data/bundles/new$(printf '\\nline').json\"",
    ],
    ids=["non-ascii", "double-quote", "newline"],
)
def test_corpus_allowlist_refuses_paths_git_would_quote(tmp_path: Path, stage_change: str) -> None:
    run = _run_allowlist(tmp_path, stage_change)

    assert run.returncode != 0, f"allowlist gate failed open; output:\n{run.stdout}\n{run.stderr}"
