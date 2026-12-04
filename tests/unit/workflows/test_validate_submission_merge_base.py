from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from tests.utilities.posix_shell import run_posix_shell, skip_without_posix_shell

pytestmark = [pytest.mark.unit, pytest.mark.medium]

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "validate-submission.yml"

ORIGIN_SETUP = """set -e
git init -q -b published-results origin
cd origin
git config user.email t@t && git config user.name t
git config uploadpack.allowAnySHA1InWant true
mkdir -p results-data/bundles
printf '{}' > results-data/bundles/existing.json
git add -A && git commit -q -m base
printf 'other' > notes.txt && git add -A && git commit -q -m 'base moves on'
BASE=$(git rev-parse HEAD)
git checkout -q -b pr HEAD~1
printf '{}' > results-data/bundles/added.json
git add -A && git commit -q -m 'add bundle'
HEAD_SHA=$(git rev-parse HEAD)
git checkout -q published-results
git merge -q --no-ff -m merge pr
git update-ref refs/pull/7/head "$HEAD_SHA"
git update-ref refs/pull/7/merge HEAD
git reset -q --hard "$BASE"
git checkout -q --orphan unrelated
git rm -rqf .
printf '{}' > orphan.json && git add -A && git commit -q -m orphan
git update-ref refs/pull/8/head HEAD
ORPHAN_SHA=$(git rev-parse HEAD)
git checkout -q published-results
cd ..
git clone -q --single-branch --branch published-results "file://$PWD/origin" work
cd work
: > "$GITHUB_ENV" && : > "$GITHUB_OUTPUT"
export BASE_SHA_INPUT="$BASE"
"""


def _resolve_step() -> str:
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    return next(step for step in workflow["jobs"]["validate"]["steps"] if step.get("id") == "shas")["run"]


def _run(tmp_path: Path, pr: str, then: str = "") -> tuple[int, str]:
    skip_without_posix_shell()
    script = (
        f"export GITHUB_ENV={tmp_path.as_posix()}/env GITHUB_OUTPUT={tmp_path.as_posix()}/out\n"
        f"{ORIGIN_SETUP}"
        f"export PR_NUMBER={pr}\n"
        f"export HEAD_SHA=$({'echo $ORPHAN_SHA' if pr == '8' else 'echo $HEAD_SHA'})\n"
        f"( {_resolve_step()} )\n"
        f"{then}"
    )
    run = run_posix_shell(script, capture_output=True, encoding="utf-8", errors="replace", cwd=tmp_path)
    return run.returncode, run.stdout + run.stderr


def test_diffs_after_the_resolve_step_see_the_bundle_a_pr_adds(tmp_path: Path) -> None:
    returncode, output = _run(
        tmp_path,
        "7",
        then=(
            'MERGE=$(sed -n "s/^MERGE_SHA=//p" "$GITHUB_ENV")\n'
            "git diff --no-renames --name-only --diff-filter=ACMR \"$BASE...$MERGE\" -- 'results-data/bundles/*.json'\n"
        ),
    )

    assert returncode == 0, output
    assert "results-data/bundles/added.json" in output.splitlines()


def test_resolve_step_fails_when_the_pr_shares_no_history_with_its_base(tmp_path: Path) -> None:
    returncode, output = _run(tmp_path, "8")

    assert returncode != 0, output
    assert "No merge base between BASE_SHA" in output
