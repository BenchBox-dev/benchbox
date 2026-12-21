from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts/seed_review_handoff.py"
WORKFLOW = REPO_ROOT / ".github/workflows/seed-intake-handoff.yml"
sys.path.insert(0, str(SCRIPT.parent))
SPEC = importlib.util.spec_from_file_location("seed_review_handoff", SCRIPT)
assert SPEC and SPEC.loader
handoff = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = handoff
SPEC.loader.exec_module(handoff)

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ID = 11
REPO = "BenchBox-dev/BenchBox"
HEAD = "a" * 40
BUNDLE = "results-data/bundles/tpcdi/duckdb/sf5/tpcdi_sf5_duckdb_sql_20261210_085202_e3271b43.json"
GLOBS = ["results-data/bundles/tpcdi/*/*/*_[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f].json"]


def _run(**over: Any) -> dict[str, Any]:
    run = {
        "id": 5,
        "run_attempt": 1,
        "event": "pull_request",
        "path": ".github/workflows/ci.yml",
        "head_sha": HEAD,
        "head_repository": {"id": REPO_ID},
        "pull_requests": [{"number": 7}],
    }
    return run | over


def _jobs(conclusion: str = "success", head: str = HEAD) -> list[dict[str, Any]]:
    return [
        {"name": "short-checks", "conclusion": "success", "head_sha": head},
        {"name": "results-data", "conclusion": conclusion, "head_sha": head},
    ]


def _pull(
    head: str = HEAD,
    state: str = "open",
    base: str = "develop",
    head_repo: int = REPO_ID,
    draft: bool = False,
    ref: str = "chore/seed-corpus-20261216-3118",
) -> dict[str, Any]:
    return {
        "state": state,
        "draft": draft,
        "head": {"sha": head, "repo": {"id": head_repo}, "ref": ref},
        "base": {"ref": base, "repo": {"id": REPO_ID}, "sha": "b" * 40},
    }


def _files(*entries: tuple[str, str]) -> list[dict[str, str]]:
    return [{"status": status, "filename": name} for status, name in entries]


DATA = _files(("added", BUNDLE), ("modified", "results-data/corpus-inventory.json"))


def _decide(**over: Any) -> bool:
    args = {"run": _run(), "jobs": _jobs(), "pull": _pull(), "files": DATA, "globs": GLOBS} | over
    return handoff.should_request_review(args["run"], REPO_ID, args["jobs"], args["pull"], args["files"], args["globs"])


def test_dispatches_when_results_data_succeeded_on_the_current_head() -> None:
    assert _decide()


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "skipped", None])
def test_no_dispatch_unless_results_data_succeeded(conclusion: str | None) -> None:
    assert not _decide(jobs=_jobs(conclusion))


def test_no_dispatch_for_another_job_succeeding() -> None:
    assert not _decide(jobs=[{"name": "short-checks", "conclusion": "success", "head_sha": HEAD}])


def test_no_dispatch_when_the_job_ran_on_another_head() -> None:
    assert not _decide(jobs=_jobs(head="b" * 40))


def test_no_dispatch_for_a_stale_head() -> None:
    assert not _decide(pull=_pull(head="b" * 40))


@pytest.mark.parametrize(
    "pull",
    [_pull(state="closed"), _pull(base="main"), _pull(head_repo=99)],
    ids=["closed", "ungated-base", "fork"],
)
def test_no_dispatch_for_an_ineligible_pull_request(pull: dict[str, Any]) -> None:
    assert not _decide(pull=pull)


@pytest.mark.parametrize(
    "run",
    [
        _run(event="pull_request_target"),
        _run(path=".github/workflows/other.yml"),
        _run(head_repository={"id": 99}),
        _run(pull_requests=[]),
    ],
    ids=["event", "workflow", "fork", "no-pr"],
)
def test_no_dispatch_for_a_foreign_run(run: dict[str, Any]) -> None:
    assert not _decide(run=run)


@pytest.mark.parametrize("status", ["renamed", "copied"])
def test_a_rename_or_copy_into_a_policy_path_counts_as_an_addition(status: str) -> None:
    assert _decide(files=_files((status, BUNDLE)))


def test_a_rename_out_of_a_policy_path_is_not_an_addition() -> None:
    assert not _decide(files=_files(("removed", BUNDLE), ("added", "scripts/new_tool.py")))


def test_a_truncated_file_listing_fails_closed() -> None:
    pull = _pull() | {"changed_files": 3001}
    assert _decide(pull=pull, files=_files(("modified", "scripts/a.py")))


def test_a_complete_listing_without_attested_additions_does_not_dispatch() -> None:
    pull = _pull() | {"changed_files": 1}
    assert not _decide(pull=pull, files=_files(("modified", "scripts/a.py")))


def test_no_dispatch_when_the_pull_request_adds_no_attested_data() -> None:
    assert not _decide(files=_files(("modified", BUNDLE), ("added", "scripts/new_tool.py")))


SEED_REF = "chore/seed-corpus-20261216-3118"


def _verifier_runs(conclusion: str | None = "success", head: str = HEAD, **over: Any) -> dict[str, Any]:
    run = {
        "path": ".github/workflows/verify-seed-intake.yml",
        "id": 8,
        "run_attempt": 1,
        "run_started_at": "2026-12-21T00:00:00Z",
        "event": "pull_request_target",
        "head_sha": head,
        "head_repository": {"full_name": REPO},
        "head_branch": SEED_REF,
        "status": "completed" if conclusion else "in_progress",
        "conclusion": conclusion,
    }
    return {"workflow_runs": [run | over]}


def _main_calls(
    tmp_path: Path,
    pull: dict[str, Any],
    conclusion: str = "success",
    files: list[dict[str, str]] = DATA,
    runs: dict[str, Any] | list[dict[str, Any]] | None = None,
    refreshed: dict[str, Any] | None = None,
) -> list[list[str]]:
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"repository": {"id": REPO_ID}, "workflow_run": _run()}))
    policy = tmp_path / "review.yml"
    policy.write_text(
        yaml.safe_dump({"evidence": {"validated_additions": [{"attested_by": "results-data", "added": GLOBS}]}})
    )
    calls: list[list[str]] = []
    pull = {"changed_files": len(files)} | pull

    reads = 0

    def history(repository, head):
        assert repository == REPO and head == pull["head"]["sha"]
        if isinstance(runs, list):
            return runs.pop(0) if len(runs) > 1 else runs[0]
        return _verifier_runs() if runs is None else runs

    def fetch(path: str, paginate: bool = False) -> Any:
        if path.endswith("/jobs"):
            return [{"jobs": _jobs(conclusion)}]
        if path.endswith("/files"):
            return [files]
        nonlocal reads
        assert path.endswith("/pulls/7"), path
        reads += 1
        return refreshed if reads > 1 and refreshed is not None else pull

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(handoff, "gh_runs", history)
        patch.setattr(
            sys.modules["seed_addition_guard"], "_matches_policy", lambda repo, head, base, run: base == "b" * 40
        )
        handoff.main(
            ["--event", str(event), "--repository", REPO, "--policy", str(policy)],
            fetch=fetch,
            dispatch=calls.append,
            sleep=lambda _: None,
        )
    return calls


@pytest.mark.parametrize("change", ["head", "base", "repo", "draft", "state"])
def test_changed_draft_does_not_promote_after_wait(tmp_path: Path, change: str) -> None:
    fresh = _pull(draft=True)
    if change == "base":
        fresh["base"]["sha"] = "c" * 40
    elif change == "head":
        fresh["head"]["sha"] = "c" * 40
    elif change == "repo":
        fresh["head"]["repo"]["id"] = 42
    elif change == "draft":
        fresh["draft"] = False
    else:
        fresh["state"] = "closed"
    assert _main_calls(tmp_path, _pull(draft=True), refreshed=fresh) == []


@pytest.mark.parametrize("verdict, expected", [(True, "success"), (False, "failure"), (None, "pending")])
def test_seed_refresh_requires_both_current_ci_and_verifier(monkeypatch, verdict, expected):
    from scripts import refresh_seed_verification as refresh

    pull = _pull() | {"number": 7}
    run = _run(name="CI", status="completed", run_started_at="2026-12-21T01:00:00Z")
    jobs = _jobs("success")

    def fetch(path, paginate):
        if path.endswith("/jobs"):
            return [{"jobs": jobs}]
        return [{"total_count": 1, "workflow_runs": [run]}]

    monkeypatch.setattr(refresh, "gh_json", fetch)
    monkeypatch.setattr(refresh, "gh_runs", lambda *_: {})
    monkeypatch.setattr(refresh, "verifier_outcome", lambda *_: verdict)
    assert refresh.refreshed_state(REPO, pull) == expected
    jobs[:] = _jobs("failure")
    assert refresh.refreshed_state(REPO, pull) == "failure"
    run["status"] = "in_progress"
    assert refresh.refreshed_state(REPO, pull) == "pending"


def test_a_draft_seed_pull_request_is_marked_ready_before_the_review_is_requested(tmp_path: Path) -> None:
    calls = _main_calls(tmp_path, _pull(draft=True))

    assert calls[0] == ["gh", "pr", "ready", "7", "--repo", REPO]
    assert calls[1][:4] == ["gh", "workflow", "run", "review-verdict.yml"]
    assert f"head={HEAD}" in calls[1]
    assert len(calls) == 2


def test_a_draft_seed_pull_request_stays_a_draft_when_results_data_failed(tmp_path: Path) -> None:
    assert _main_calls(tmp_path, _pull(draft=True), conclusion="failure") == []


@pytest.mark.parametrize(
    "runs",
    [
        {"workflow_runs": []},
        _verifier_runs("failure"),
        _verifier_runs(None),
        _verifier_runs(head="b" * 40),
        _verifier_runs(head_repository={"full_name": "attacker/BenchBox"}),
        _verifier_runs(event="pull_request"),
        _verifier_runs(path=".github/workflows/other.yml"),
        _verifier_runs(head_branch="feature/hand-made-bundles"),
    ],
    ids=["none", "failed", "pending", "stale", "impostor-fork", "event", "workflow", "branch"],
)
def test_a_draft_without_a_passed_intake_verifier_on_its_head_stays_a_draft(
    tmp_path: Path, runs: dict[str, Any]
) -> None:
    assert _main_calls(tmp_path, _pull(draft=True), runs=runs) == []


@pytest.mark.parametrize(
    "ref",
    ["feature/hand-made-bundles", "chore/seed-corpus-", "chore/seed-corpus-2026-1", "chore/seed-corpus-20261216-0"],
)
def test_a_draft_off_the_seed_branch_pattern_stays_a_draft_even_with_a_verifier_pass(tmp_path: Path, ref: str) -> None:
    assert _main_calls(tmp_path, _pull(draft=True, ref=ref), runs=_verifier_runs(head_branch=ref)) == []


@pytest.mark.parametrize(
    "files",
    [
        DATA + _files(("added", "scripts/new_tool.py"), ("removed", "scripts/old_tool.py")),
        _files(("renamed", BUNDLE), ("modified", "results-data/corpus-inventory.json")),
        _files(("copied", BUNDLE)),
    ],
    ids=["removal", "rename", "copy"],
)
def test_a_draft_with_removed_renamed_or_copied_files_stays_a_draft(
    tmp_path: Path, files: list[dict[str, str]]
) -> None:
    assert _main_calls(tmp_path, _pull(draft=True), files=files) == []


def test_a_draft_with_a_truncated_file_listing_stays_a_draft(tmp_path: Path) -> None:
    assert _main_calls(tmp_path, _pull(draft=True) | {"changed_files": 3001}) == []


def test_a_draft_that_does_not_report_its_file_count_stays_a_draft() -> None:
    assert handoff.seed_draft_shape(_pull(draft=True), DATA) is False


def test_a_draft_waits_for_a_verifier_that_finishes_after_ci(tmp_path: Path) -> None:
    calls = _main_calls(
        tmp_path, _pull(draft=True), runs=[_verifier_runs(None), _verifier_runs(None), _verifier_runs()]
    )

    assert calls[0] == ["gh", "pr", "ready", "7", "--repo", REPO]
    assert len(calls) == 2


def test_a_draft_stays_a_draft_when_the_verifier_never_finishes(tmp_path: Path) -> None:
    assert _main_calls(tmp_path, _pull(draft=True), runs=[_verifier_runs(None)]) == []


def test_a_draft_stale_against_the_attested_run_stays_a_draft(tmp_path: Path) -> None:
    assert _main_calls(tmp_path, _pull(draft=True, head="b" * 40), runs=_verifier_runs(head="b" * 40)) == []


def test_main_dispatches_review_for_the_attested_head(tmp_path: Path) -> None:
    calls = _main_calls(tmp_path, _pull())

    assert len(calls) == 1 and calls[0][:5] == ["gh", "workflow", "run", "review-verdict.yml", "--repo"]
    assert "pr=7" in calls[0] and f"head={HEAD}" in calls[0]


def test_main_skips_a_failed_job(tmp_path: Path) -> None:
    assert _main_calls(tmp_path, _pull(), conclusion="failure") == []


def test_workflow_triggers_on_ci_completion_and_runs_only_trusted_code() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    trigger = workflow[True]["workflow_run"]
    assert trigger == {"workflows": ["CI"], "types": ["completed"]}
    assert workflow["permissions"] == {}
    job = workflow["jobs"]["handoff"]
    assert "head_repository.id == github.event.repository.id" in job["if"]
    checkout = next(step for step in job["steps"] if "actions/checkout" in step.get("uses", ""))
    assert checkout["with"]["ref"] == "${{ github.event.repository.default_branch }}"
    assert checkout["with"]["persist-credentials"] is False
    assert "secrets." not in WORKFLOW.read_text(encoding="utf-8")
    assert job["permissions"] == {"actions": "write", "contents": "write", "pull-requests": "write"}
    checked_out = next(step for step in job["steps"] if "actions/checkout" in step.get("uses", ""))["with"]
    assert "scripts/seed_addition_guard.py" in checked_out["sparse-checkout"]
