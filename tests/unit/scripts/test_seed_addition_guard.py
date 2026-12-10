from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from scripts import seed_addition_guard as guard

pytestmark = [pytest.mark.unit, pytest.mark.fast]

BUNDLE = "results-data/bundles/tpch/duckdb/sf1.0/tpch_sf1_duckdb_sql_20261206_064641_a110d817"
POLICY = {
    "evidence": {
        "validated_additions": [
            {
                "name": "seed",
                "added": [
                    "results-data/bundles/tpch/*/*/*_[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f].json"
                ],
                "attested_by": "results-data",
            },
            {"name": "other", "added": ["other/*.json"], "attested_by": "another-check"},
        ]
    }
}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, encoding="utf-8", errors="strict"
    ).stdout.strip()


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD")


def test_added_and_renamed_in_files_under_the_checks_own_globs_are_reported(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    old = tmp_path / f"{BUNDLE.replace('a110d817', 'b220e928')}.json"
    edited = tmp_path / f"{BUNDLE.replace('a110d817', 'c330fa39')}.json"
    old.parent.mkdir(parents=True)
    old.write_text('{"run": 1}\n', encoding="utf-8")
    edited.write_text('{"run": 2}\n', encoding="utf-8")
    base = _commit(tmp_path, "base")

    added = tmp_path / f"{BUNDLE}.json"
    added.write_text('{"run": 3}\n', encoding="utf-8")
    renamed = tmp_path / f"{BUNDLE.replace('a110d817', 'd440ab4a')}.json"
    old.rename(renamed)
    edited.write_text('{"run": 4}\n', encoding="utf-8")
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "x.json").write_text("{}\n", encoding="utf-8")
    head = _commit(tmp_path, "head")

    reported = guard.unread_additions(
        guard.added_paths(tmp_path, base, head), guard.added_globs(POLICY, "results-data")
    )

    assert reported == sorted([f"{BUNDLE}.json", f"{BUNDLE.replace('a110d817', 'd440ab4a')}.json"])


def test_a_recursive_glob_is_refused_rather_than_matched_differently_from_the_reviewer() -> None:
    policy = {
        "evidence": {"validated_additions": [{"added": ["results-data/**/*.json"], "attested_by": "results-data"}]}
    }

    with pytest.raises(ValueError, match=r"\*\*"):
        guard.added_globs(policy, "results-data")


REPO = "BenchBox-dev/BenchBox"
HEAD = "a" * 40


def _run(**overrides: object) -> dict:
    run = {
        "path": guard.VERIFIER_WORKFLOW,
        "event": "pull_request_target",
        "head_sha": HEAD,
        "head_repository": {"full_name": REPO},
        "head_branch": "chore/seed-corpus-20270101-3200",
        "status": "completed",
        "conclusion": "success",
    }
    run.update(overrides)
    return run


@pytest.mark.parametrize(
    ("run", "expected"),
    [
        (_run(), True),
        (_run(conclusion="failure"), False),
        (_run(conclusion="skipped"), False),
        (_run(status="in_progress", conclusion=None), None),
        (_run(path=".github/workflows/other.yml"), None),
        (_run(event="pull_request"), None),
        (_run(head_sha="b" * 40), None),
        (_run(head_repository={"full_name": "fork/BenchBox"}), None),
        (_run(head_branch="feature/x"), None),
    ],
)
def test_only_a_successful_verifier_run_for_the_head_on_a_seed_branch_attests(run: dict, expected: bool | None) -> None:
    assert guard.verifier_outcome({"workflow_runs": [run]}, REPO, HEAD) is expected


def test_a_missing_or_failed_verifier_fails_after_waiting_and_a_matching_one_passes() -> None:
    sleeps: list[float] = []
    calls = iter(
        [
            {"workflow_runs": []},
            {"workflow_runs": [_run(status="queued", conclusion=None)]},
            {"workflow_runs": [_run()]},
        ]
    )

    assert guard.await_verifier(REPO, HEAD, lambda *_: next(calls), sleeps.append, attempts=5, interval=1) is True
    assert sleeps == [1, 1]

    sleeps.clear()
    assert (
        guard.await_verifier(REPO, HEAD, lambda *_: {"workflow_runs": []}, sleeps.append, attempts=3, interval=1)
        is False
    )
    assert len(sleeps) == 2
    assert (
        guard.await_verifier(REPO, HEAD, lambda *_: {"workflow_runs": [_run(conclusion="failure")]}, sleeps.append)
        is False
    )


def test_main_fails_a_seed_glob_addition_without_a_verified_run_and_passes_with_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _git(tmp_path, "init", "-q")
    (tmp_path / "README").write_text("x\n", encoding="utf-8")
    base = _commit(tmp_path, "base")
    bundle = tmp_path / f"{BUNDLE}.json"
    bundle.parent.mkdir(parents=True)
    bundle.write_text("{}\n", encoding="utf-8")
    head = _commit(tmp_path, "head")
    policy = tmp_path / "policy.yml"
    policy.write_text(
        "evidence:\n  validated_additions:\n    - name: s\n      added:\n"
        "        - results-data/bundles/tpch/*/*/*_[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f].json\n"
        "      attested_by: results-data\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    argv = ["--policy", str(policy), "--check", "results-data", "--base", base, "--head", head, "--repository", REPO]

    monkeypatch.setattr(guard, "gh_runs", lambda *_: {"workflow_runs": [_run(head_sha=head)]})
    monkeypatch.setattr(
        guard, "await_verifier", lambda repo, h: guard.verifier_outcome(guard.gh_runs(repo, h), repo, h) is True
    )
    assert guard.main(argv) == 0

    monkeypatch.setattr(guard, "gh_runs", lambda *_: {"workflow_runs": [_run(head_sha=head, conclusion="failure")]})
    assert guard.main(argv) == 1
    assert f"{BUNDLE}.json" in capsys.readouterr().out


PLANS_GLOB = "        - results-data/bundles/tpch/*/*/*_[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f].plans.json\n"


def _owner_submission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    manifest: dict | None,
    plans: bool = False,
    scheduled_verified: bool = False,
    validator_accepts: bool = True,
    head_repository: str = REPO,
    association: str = "OWNER",
) -> tuple[int, list[dict[str, bytes]]]:
    _git(tmp_path, "init", "-q")
    (tmp_path / "README").write_text("x\n", encoding="utf-8")
    base = _commit(tmp_path, "base")
    bundle = tmp_path / f"{BUNDLE}.json"
    bundle.parent.mkdir(parents=True)
    bundle.write_text('{"run": 1}\n', encoding="utf-8")
    if manifest is not None:
        (tmp_path / f"{BUNDLE}.manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    if plans:
        (tmp_path / f"{BUNDLE}.plans.json").write_text("{}\n", encoding="utf-8")
    head = _commit(tmp_path, "head")
    policy = tmp_path / "policy.yml"
    policy.write_text(
        "evidence:\n  validated_additions:\n    - name: s\n      added:\n"
        "        - results-data/bundles/tpch/*/*/*_[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f].json\n"
        + PLANS_GLOB
        + "      attested_by: results-data\n",
        encoding="utf-8",
    )
    validated: list[dict[str, bytes]] = []

    def validate(files: dict[str, bytes]) -> bool:
        validated.append(files)
        return validator_accepts

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HEAD_REPOSITORY", head_repository)
    monkeypatch.setenv("AUTHOR_ASSOCIATION", association)
    monkeypatch.setattr(guard, "base_validator", lambda *_: validate)
    monkeypatch.setattr(guard, "await_verifier", lambda *_: scheduled_verified)
    argv = ["--policy", str(policy), "--check", "results-data", "--base", base, "--head", head, "--repository", REPO]
    return guard.main(argv), validated


def _internal_manifest(**overrides: object) -> dict:
    return {
        "bundle_file": f"{Path(BUNDLE).name}.json",
        "bundle_hash": "0" * 64,
        "manifest_version": "1.0",
        "result_source": "internal",
        "submitted_by": "maintainer",
        **overrides,
    }


def test_an_internally_staged_bundle_with_its_manifest_is_validated_against_the_manifest_and_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, validated = _owner_submission(tmp_path, monkeypatch, manifest=_internal_manifest())

    assert code == 0
    assert [sorted(files) for files in validated] == [[f"{BUNDLE}.json", f"{BUNDLE}.manifest.json"]]


def test_an_internally_staged_bundle_that_fails_validation_against_its_manifest_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, validated = _owner_submission(
        tmp_path, monkeypatch, manifest=_internal_manifest(), validator_accepts=False, scheduled_verified=True
    )

    assert code == 1
    assert len(validated) == 1


def test_a_bundle_without_a_manifest_is_refused_without_a_scheduled_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, validated = _owner_submission(tmp_path, monkeypatch, manifest=None)

    assert code == 1
    assert validated == []


@pytest.mark.parametrize(
    "manifest",
    [
        _internal_manifest(result_source="community"),
        _internal_manifest(bundle_file="tpch_sf1_duckdb_sql_20261206_064641_ffffffff.json"),
    ],
)
def test_a_manifest_that_does_not_declare_this_bundle_internal_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manifest: dict
) -> None:
    code, validated = _owner_submission(tmp_path, monkeypatch, manifest=manifest)

    assert code == 1
    assert validated == []


def test_a_bundle_beside_another_unread_file_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    code, validated = _owner_submission(tmp_path, monkeypatch, manifest=_internal_manifest(), plans=True)

    assert code == 1
    assert validated == []


def test_a_fork_head_a_non_maintainer_author_or_a_manifest_not_submitted_by_a_maintainer_gets_no_exemption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, validated = _owner_submission(
        tmp_path, monkeypatch, manifest=_internal_manifest(), head_repository="fork/BenchBox"
    )
    assert (code, validated) == (1, [])

    (tmp_path / "b").mkdir()
    code, validated = _owner_submission(
        tmp_path / "b", monkeypatch, manifest=_internal_manifest(submitted_by="community")
    )
    assert (code, validated) == (1, [])

    (tmp_path / "c").mkdir()
    code, validated = _owner_submission(
        tmp_path / "c", monkeypatch, manifest=_internal_manifest(), association="CONTRIBUTOR"
    )
    assert (code, validated) == (1, [])


def test_the_scheduled_path_still_accepts_a_verified_branch_without_validating_a_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, validated = _owner_submission(tmp_path, monkeypatch, manifest=None, scheduled_verified=True)

    assert code == 0
    assert validated == []


ROOT = Path(__file__).resolve().parents[3]


def test_every_validated_addition_is_attested_by_the_results_data_job_that_runs_the_guard() -> None:
    policy = yaml.safe_load((ROOT / ".github" / "review.yml").read_text(encoding="utf-8"))
    jobs = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))["jobs"]
    units = yaml.safe_load((ROOT / ".github" / "ci-units.yml").read_text(encoding="utf-8"))
    steps = jobs["results-data"]["steps"]
    guard_step = next(step for step in steps if "seed_addition_guard.py" in step.get("run", ""))
    aggregate = next(step for step in steps if step.get("id") == "aggregate")

    for entry in policy["evidence"]["validated_additions"]:
        assert entry["attested_by"] == "results-data"
        assert jobs["results-data"]["name"].endswith("&& 'results-data (text edit)' || 'results-data' }}")
        assert f"--check {entry['attested_by']}" in guard_step["run"]
        assert 'git show "$BASE_SHA:scripts/seed_addition_guard.py"' in guard_step["run"]
        assert "grep" not in guard_step["run"]
        assert "exit 1" in guard_step["run"]
        assert steps.index(guard_step) < steps.index(aggregate)
        assert "results-data/**" in units["results-data"]


@pytest.mark.parametrize("variant", ["", ".plans", ".override", ".manifest", ".tuning", ".applied"])
@pytest.mark.parametrize(
    "directory",
    [
        "tpch/duckdb/sf1.0",
        "ssb/datafusion/sf0.01",
        "tpch/duckdb",
        "tpch/duckdb/sf1.0/x",
        "vendor/duckdb/sf1.0",
        "duckdb-version-matrix/duckdb/sf1.0",
    ],
)
def test_the_guard_leaves_unread_exactly_what_the_reviewer_leaves_unread(
    theseus_engine, variant: str, directory: str
) -> None:
    import importlib

    glob_match = importlib.import_module("theseus_reviewer.globs").glob_match
    policy = yaml.safe_load((ROOT / ".github" / "review.yml").read_text(encoding="utf-8"))
    entries = policy["evidence"]["validated_additions"]
    path = f"results-data/bundles/{directory}/tpch_sf1_duckdb_sql_20261206_064641_a110d817{variant}.json"

    reviewer = any(glob_match(path, glob) for entry in entries for glob in entry["added"])
    guarded = bool(guard.unread_additions([path], guard.added_globs(policy, "results-data")))

    assert guarded is reviewer
