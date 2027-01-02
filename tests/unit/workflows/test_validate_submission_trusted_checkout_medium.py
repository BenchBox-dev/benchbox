from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from tests.utilities.posix_shell import run_posix_shell, skip_without_posix_shell

pytestmark = [pytest.mark.unit, pytest.mark.medium]

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "validate-submission.yml"


def _load():
    return yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))


_DIVERGED_PR_ORIGIN = """set -e
git init -q -b develop origin
cd origin
git config user.email t@t && git config user.name t && git config commit.gpgsign false
mkdir -p results-data/bundles
printf '{}' > results-data/bundles/existing.json
git add -A && git commit -q -m base
git checkout -q -b pr
printf '{}' > results-data/bundles/added.json
git add -A && git commit -q -m 'add bundle'
HEAD_SHA=$(git rev-parse HEAD)
git checkout -q develop
printf '{}' > results-data/bundles/base_only.json
git add -A && git commit -q -m 'base moves on'
BASE=$(git rev-parse HEAD)
git merge -q --no-ff -m merge pr
MERGE=$(git rev-parse HEAD)
git update-ref refs/pull/7/head "$HEAD_SHA"
git update-ref refs/pull/7/merge "$MERGE"
git reset -q --hard "$BASE"
cd ..
git clone -q "file://$PWD/origin" work
cd work
: > "$GITHUB_ENV" && : > "$GITHUB_OUTPUT"
export BASE_SHA_INPUT="$BASE" HEAD_SHA
"""


@pytest.mark.parametrize(
    ("pr_number", "merge_sha_variable"),
    [("7", "MERGE"), ("11", "HEAD_SHA"), ("7", None)],
    ids=["merge-ref", "no-merge-ref", "merge-sha-unset"],
)
def test_shas_resolved_via_event_and_fetch_head_fallback(tmp_path: Path, pr_number: str, merge_sha_variable):
    skip_without_posix_shell()
    steps = _load()["jobs"]["validate"]["steps"]
    resolve = next(step["run"] for step in steps if step.get("id") == "shas")
    collect = next(step["run"] for step in steps if step.get("id") == "corpus-paths")
    collected_merge = (
        "export MERGE_SHA=$(sed -n 's/^MERGE_SHA=//p' \"$GITHUB_ENV\")"
        if merge_sha_variable
        else 'git checkout -q --detach "$HEAD_SHA"'
    )
    script = (
        f"export GITHUB_ENV={tmp_path.as_posix()}/env GITHUB_OUTPUT={tmp_path.as_posix()}/out\n"
        f"{_DIVERGED_PR_ORIGIN}"
        f"export PR_NUMBER={pr_number}\n"
        f"( {resolve} )\n"
        'export BASE_SHA="$BASE"\n'
        f"{collected_merge}\n"
        f"export CORPUS_CHANGED_PATHS_FILE={tmp_path.as_posix()}/changed\n"
        f"export CORPUS_SUBTREE_PATHS_FILE={tmp_path.as_posix()}/subtree\n"
        f"( {collect} )\n"
        'echo "BASE=$BASE" "MERGE=$MERGE" "HEAD_SHA=$HEAD_SHA" > ' + f"{tmp_path.as_posix()}/shas\n"
    )

    run = run_posix_shell(script, capture_output=True, encoding="utf-8", errors="replace", cwd=tmp_path)

    assert run.returncode == 0, run.stdout + run.stderr
    assert (tmp_path / "changed").read_text(encoding="utf-8").split() == ["results-data/bundles/added.json"]
    if merge_sha_variable:
        shas = dict(pair.split("=") for pair in (tmp_path / "shas").read_text(encoding="utf-8").split())
        exported = dict(line.split("=", 1) for line in (tmp_path / "env").read_text(encoding="utf-8").splitlines())
        assert exported["BASE_SHA"] == shas["BASE"]
        assert exported["MERGE_SHA"] == shas[merge_sha_variable]
