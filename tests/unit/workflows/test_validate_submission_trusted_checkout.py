from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from tests.utilities.posix_shell import run_posix_shell, skip_without_posix_shell

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "validate-submission.yml"


def _load():
    return yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))


def test_trigger_is_pull_request_target_not_pull_request():
    data = _load()
    on = data[True]
    assert "pull_request_target" in on, "must use pull_request_target for trusted execution"
    assert "pull_request" not in on, "must replace pull_request to avoid double-run"
    trg = on["pull_request_target"]
    assert trg["branches"] == ["develop"]
    assert "results-data/bundles/**" in trg["paths"]
    assert "results-data/corpus/**" in trg["paths"]
    assert trg["types"] == ["opened", "synchronize", "reopened"]


def test_same_repo_develop_prs_are_left_to_ci():
    job = _load()["jobs"]["validate"]
    assert job["if"] == "${{ github.event.pull_request.head.repo.full_name != github.repository }}"


def test_permissions_are_read_and_pr_write():
    data = _load()
    perms = data["permissions"]
    assert perms["contents"] == "read"
    assert perms["pull-requests"] == "write"


def test_checkout_uses_trusted_base_sha():
    data = _load()
    steps = data["jobs"]["validate"]["steps"]
    checkout = next(s for s in steps if s.get("uses", "").startswith("actions/checkout"))
    assert checkout["with"]["ref"] == "${{ github.event.pull_request.base.sha }}"
    assert str(checkout["with"]["fetch-depth"]) in ("0", "1")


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


@pytest.mark.medium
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


def test_head_ref_fetched_fail_closed_for_parity():
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "pull/${PR_NUMBER}/head" in text
    for line in text.splitlines():
        if "pull/${PR_NUMBER}/head" in line:
            assert "|| true" not in line
    assert 'git cat-file -e "$HEAD_SHA"' in text


def test_corpus_paths_producer_is_atomic_and_fails_closed():
    data = _load()
    steps = data["jobs"]["validate"]["steps"]
    corpus = next(s for s in steps if s.get("id") == "corpus-paths")
    run = corpus["run"]
    assert "CORPUS_CHANGED_PATHS_FILE.tmp" in run
    assert (
        'mv "$CORPUS_CHANGED_PATHS_FILE.tmp" "$CORPUS_CHANGED_PATHS_FILE"' in run
        or 'mv "$TMP" "$CORPUS_CHANGED_PATHS_FILE"' in run
    )
    assert ': > "' in run
    assert '"$EFFECTIVE_BASE...$EFFECTIVE_MERGE"' in run
    assert 'EFFECTIVE_BASE="$BASE_SHA"' in run and 'EFFECTIVE_MERGE="${MERGE_SHA:-HEAD}"' in run
    assert "git diff" in run and ("results-data/corpus" in run or "results-data/bundles" in run)
    assert 'rm -f "$CORPUS_CHANGED_PATHS_FILE' in run or 'rm -f "$TMP"' in run


def test_changed_bundles_uses_merge_sha_for_payload():
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert 'git ls-tree -r --name-only "$MERGE_SHA"' in text or 'git ls-tree -r --name-only "$EFFECTIVE_MERGE"' in text
    assert 'git cat-file -e "$MERGE_SHA:' in text or 'git cat-file -e "$EFFECTIVE_MERGE:' in text
    assert "ls-tree -r --name-only HEAD" not in text
    assert 'cat-file -e "HEAD:' not in text
    assert 'git show "$MERGE_SHA:' in text or 'git show "$EFFECTIVE_MERGE:' in text
    assert "/tmp/payload" in text
    assert "CHANGED_MANIFESTS" in text
    assert "CHANGED_APPLIED" in text
    assert "CHANGED_COMPANIONS" in text
    assert "--diff-filter=ACMR" in text
    assert "--diff-filter=ACMRD" in text


def test_validator_dispatch_is_trusted_base_with_merge_payload():
    data = _load()
    steps = data["jobs"]["validate"]["steps"]
    validate = next(s for s in steps if s.get("id") == "validate")
    run = validate["run"]
    assert "validate_submission.py" in run
    assert "pipefail" in run
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "Reject non-maintainer vendor/ additions" in text
    assert "Reject validator or workflow changes" in text
    assert "head.repo.full_name" in text
    assert "author_association" in text
    for f in [
        "scripts/validate_submission.py",
        "benchbox/validation/bundle.py",
        "scripts/generate_corpus_inventory.py",
        ".github/workflows/validate-submission.yml",
    ]:
        assert f in text
