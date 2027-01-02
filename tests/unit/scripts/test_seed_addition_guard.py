from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from scripts import seed_addition_guard as guard

REPO = "BenchBox-dev/BenchBox"
pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture(autouse=True)
def _same_repository_head(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PR_HEAD_REPOSITORY", REPO)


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


def _manifest(producer: str | None, run: int = 1) -> str:
    payload: dict = {"bundle_file": f"x{run}.json", "manifest_version": "1.0"}
    if producer is not None:
        payload["producer"] = producer
    return json.dumps(payload) + "\n"


def _other(run_id: str) -> str:
    return f"{BUNDLE.replace('a110d817', run_id)}.json"


def _sibling(bundle: str) -> str:
    return bundle.removesuffix(".json") + ".manifest.json"


def _seed(repo: Path, files: dict[str, str]) -> str:
    for name, text in files.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return _commit(repo, "change")


def _repo(tmp_path: Path, base_files: dict[str, str] | None = None) -> tuple[Path, str]:
    _git(tmp_path, "init", "-q")
    base = _seed(tmp_path, {"README": "x\n", **(base_files or {})})
    return tmp_path, base


QUIET_START = {"cpu_count": 10, "host_load": {"start": {"load_average": [1.0, 1.0, 1.0]}}}
QUIET_BUNDLE = json.dumps({"run": 1, "environment": QUIET_START}) + "\n"


def _added(bundle: str, producer: str | bool | None) -> dict[str, str]:
    files = {bundle: QUIET_BUNDLE}
    if producer is not False:
        files[_sibling(bundle)] = _manifest(producer)
    return files


def test_a_manual_bundle_needs_no_proof_and_a_ci_claim_is_reported(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    head = _seed(
        repo,
        {**_added(f"{BUNDLE}.json", "manual"), **_added(_other("d440ab4a"), "ci")},
    )

    found = guard.producer_findings(repo, base, head)

    assert found.claims_ci == [_sibling(_other("d440ab4a"))]
    assert found.unrecorded == []


@pytest.mark.parametrize("producer", [None, "maintainer", "internal", "", "CI2"])
def test_an_added_bundle_whose_manifest_records_no_valid_producer_is_refused(
    tmp_path: Path, producer: str | None
) -> None:
    repo, base = _repo(tmp_path)
    head = _seed(repo, _added(f"{BUNDLE}.json", producer))

    assert guard.producer_findings(repo, base, head).unrecorded == [f"{BUNDLE}.json"]


def test_an_added_bundle_with_no_manifest_is_refused(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    head = _seed(repo, _added(f"{BUNDLE}.json", False))

    assert guard.producer_findings(repo, base, head).unrecorded == [f"{BUNDLE}.json"]


def test_a_flat_layout_bundle_is_held_to_the_same_rule(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    head = _seed(repo, _added("results-data/bundles/flat_20261206_064641_a110d817.json", False))

    assert guard.producer_findings(repo, base, head).unrecorded == [
        "results-data/bundles/flat_20261206_064641_a110d817.json"
    ]


def test_a_byte_identical_move_needs_no_new_producer(tmp_path: Path) -> None:
    flat = "results-data/bundles/tpch_sf1_duckdb_sql_20261206_064641_a110d817.json"
    repo, base = _repo(tmp_path, {flat: '{"run": 1}\n'})
    (repo / BUNDLE).parent.mkdir(parents=True)
    (repo / flat).rename(repo / f"{BUNDLE}.json")
    head = _commit(repo, "move")

    assert guard.producer_findings(repo, base, head).unrecorded == []


def test_a_copy_of_existing_bytes_is_not_a_move(tmp_path: Path) -> None:
    flat = "results-data/bundles/tpch_sf1_duckdb_sql_20261206_064641_a110d817.json"
    repo, base = _repo(tmp_path, {flat: '{"run": 1}\n'})
    head = _seed(repo, {f"{BUNDLE}.json": '{"run": 1}\n'})

    assert guard.producer_findings(repo, base, head).unrecorded == [f"{BUNDLE}.json"]


def test_a_proven_ci_manifest_renamed_next_to_a_new_bundle_is_still_a_ci_claim(tmp_path: Path) -> None:
    old = "results-data/bundles/tpch_sf1_duckdb_sql_20261206_064641_a110d817"
    repo, base = _repo(tmp_path, {f"{old}.json": '{"run": 1}\n', f"{old}.manifest.json": _manifest("ci")})
    (repo / BUNDLE).parent.mkdir(parents=True, exist_ok=True)
    (repo / f"{old}.manifest.json").rename(repo / f"{BUNDLE}.manifest.json")
    (repo / f"{BUNDLE}.json").write_text('{"run": 2}\n', encoding="utf-8")
    head = _commit(repo, "rename manifest beside a new bundle")

    findings = guard.producer_findings(repo, base, head)

    assert findings.claims_ci == [f"{BUNDLE}.manifest.json", f"{old}.manifest.json"]


def test_a_byte_identical_move_of_a_ci_bundle_and_its_manifest_needs_no_new_proof(tmp_path: Path) -> None:
    old = "results-data/bundles/tpch_sf1_duckdb_sql_20261206_064641_a110d817"
    repo, base = _repo(tmp_path, {f"{old}.json": '{"run": 1}\n', f"{old}.manifest.json": _manifest("ci")})
    (repo / BUNDLE).parent.mkdir(parents=True, exist_ok=True)
    (repo / f"{old}.json").rename(repo / f"{BUNDLE}.json")
    (repo / f"{old}.manifest.json").rename(repo / f"{BUNDLE}.manifest.json")
    head = _commit(repo, "move")

    findings = guard.producer_findings(repo, base, head)

    assert findings.claims_ci == [] and findings.unrecorded == []


def test_a_ci_manifest_moved_beside_an_existing_bundle_is_still_a_ci_claim(tmp_path: Path) -> None:
    old = "results-data/bundles/tpch_sf1_duckdb_sql_20261206_064641_a110d817"
    repo, base = _repo(
        tmp_path,
        {f"{old}.manifest.json": _manifest("ci"), f"{BUNDLE}.json": '{"run": 2}\n'},
    )
    (repo / f"{old}.manifest.json").rename(repo / f"{BUNDLE}.manifest.json")
    head = _commit(repo, "adopt an existing bundle")

    assert guard.producer_findings(repo, base, head).claims_ci == [f"{BUNDLE}.manifest.json"]


def test_a_ci_submission_manifest_moved_into_a_directory_is_still_a_ci_claim(tmp_path: Path) -> None:
    name = "submission-manifest.json"
    flat = f"results-data/bundles/{name}"
    nested = f"results-data/bundles/tpch/duckdb/sf1.0/{name}"
    repo, base = _repo(tmp_path, {flat: _manifest("ci"), f"{BUNDLE}.json": '{"run": 2}\n'})
    (repo / nested).parent.mkdir(parents=True, exist_ok=True)
    (repo / flat).rename(repo / nested)
    head = _commit(repo, "move")

    assert guard.producer_findings(repo, base, head).claims_ci == [nested]


def test_a_manifest_added_as_a_symlink_is_refused(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {f"{BUNDLE}.json": '{"run": 2}\n', "elsewhere.manifest.json": _manifest("ci")})
    link = repo / f"{BUNDLE}.manifest.json"
    link.symlink_to(repo / "elsewhere.manifest.json")
    head = _commit(repo, "link")

    assert guard.producer_findings(repo, base, head).irregular == [f"{BUNDLE}.manifest.json"]


def test_a_modified_manifest_that_claims_ci_is_reported_and_a_modified_manual_one_is_not(tmp_path: Path) -> None:
    other = _other("d440ab4a")
    repo, base = _repo(
        tmp_path,
        {f"{BUNDLE}.json": "{}\n", _sibling(f"{BUNDLE}.json"): _manifest(None), _sibling(other): _manifest(None)},
    )
    head = _seed(repo, {_sibling(f"{BUNDLE}.json"): _manifest("ci", 2), _sibling(other): _manifest("manual", 2)})

    found = guard.producer_findings(repo, base, head)

    assert found.claims_ci == [_sibling(f"{BUNDLE}.json")]
    assert found.unrecorded == []


def test_companions_and_existing_bundles_are_not_new_bundles(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {f"{BUNDLE}.json": "{}\n"})
    head = _seed(
        repo, {f"{BUNDLE}.plans.json": "{}\n", f"{BUNDLE}.override.json": "{}\n", f"{BUNDLE}.json": '{"run": 2}\n'}
    )

    assert guard.producer_findings(repo, base, head).unrecorded == []


def test_unparseable_manifest_is_not_a_producer(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    head = _seed(repo, {f"{BUNDLE}.json": "{}\n", _sibling(f"{BUNDLE}.json"): "not json\n"})

    found = guard.producer_findings(repo, base, head)

    assert found.unrecorded == [f"{BUNDLE}.json"] and found.claims_ci == []


def test_a_recursive_glob_is_refused_rather_than_matched_differently_from_the_reviewer() -> None:
    policy = {
        "evidence": {"validated_additions": [{"added": ["results-data/**/*.json"], "attested_by": "results-data"}]}
    }

    with pytest.raises(ValueError, match=r"\*\*"):
        guard.added_globs(policy, "results-data")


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


def _main_argv(tmp_path: Path, base: str, head: str) -> list[str]:
    policy = tmp_path / "policy.yml"
    policy.write_text(
        "evidence:\n  validated_additions:\n    - name: s\n      added:\n"
        "        - results-data/bundles/tpch/*/*/*_[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f].json\n"
        "      attested_by: results-data\n",
        encoding="utf-8",
    )
    return ["--policy", str(policy), "--check", "results-data", "--base", base, "--head", head, "--repository", REPO]


def test_main_fails_a_ci_claim_without_a_verified_run_and_passes_with_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, base = _repo(tmp_path)
    head = _seed(repo, _added(f"{BUNDLE}.json", "ci"))
    monkeypatch.chdir(repo)
    argv = _main_argv(repo, base, head)

    monkeypatch.setattr(guard, "gh_runs", lambda *_: {"workflow_runs": [_run(head_sha=head)]})
    monkeypatch.setattr(
        guard, "await_verifier", lambda repo, h: guard.verifier_outcome(guard.gh_runs(repo, h), repo, h) is True
    )
    assert guard.main(argv) == 0

    monkeypatch.setattr(guard, "gh_runs", lambda *_: {"workflow_runs": [_run(head_sha=head, conclusion="failure")]})
    assert guard.main(argv) == 1
    assert _sibling(f"{BUNDLE}.json") in capsys.readouterr().out


def test_main_passes_an_honest_manual_bundle_without_asking_for_a_verifier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _repo(tmp_path)
    head = _seed(repo, _added(f"{BUNDLE}.json", "manual"))
    monkeypatch.chdir(repo)
    monkeypatch.setattr(guard, "await_verifier", lambda *_: pytest.fail("a manual bundle needs no verifier"))

    assert guard.main(_main_argv(repo, base, head)) == 0


def test_main_fails_an_added_bundle_without_a_producer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, base = _repo(tmp_path)
    head = _seed(repo, _added(f"{BUNDLE}.json", False))
    monkeypatch.chdir(repo)
    monkeypatch.setattr(guard, "await_verifier", lambda *_: pytest.fail("no claim to prove"))

    assert guard.main(_main_argv(repo, base, head)) == 1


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
        assert jobs["results-data"]["name"] == "results-data"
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
        "tpch/duckdb/vendor",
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


def test_a_directory_level_submission_manifest_claiming_ci_is_reported(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    manifest = "results-data/bundles/tpch/duckdb/sf1.0/submission-manifest.json"
    head = _seed(repo, {manifest: _manifest("ci")})

    assert guard.producer_findings(repo, base, head).claims_ci == [manifest]


def _main_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, base_files: dict[str, str], new_files: dict[str, str]
) -> int:
    repo, base = _repo(tmp_path, base_files)
    head = _seed(repo, new_files)
    policy = tmp_path / "review.yml"
    policy.write_text(
        "evidence:\n  validated_additions:\n    - name: x\n      added:\n"
        "        - results-data/bundles/tpch/*/*/*_[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f].json\n"
        "        - results-data/bundles/tpch/*/*/*_[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f].plans.json\n"
        "        - results-data/bundles/tpch/*/*/*_[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f].manifest.json\n"
        "      attested_by: results-data\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(repo)
    return guard.main(
        ["--policy", str(policy), "--check", "results-data", "--base", base, "--head", head, "--repository", REPO]
    )


def test_a_plans_file_added_alone_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _main_with(tmp_path, monkeypatch, {}, {f"{BUNDLE}.plans.json": "{}\n"}) == 1


def _run_at_load(load_average: list | None, cpu_count: int | None, runtime_type: str = "local") -> str:
    environment = {
        "cpu_count": cpu_count,
        "host_load": {"start": {"load_average": load_average}},
        "platform_runtime": {"runtime_type": runtime_type},
    }
    return json.dumps({"run": 1, "environment": environment}) + "\n"


NOT_RECORDED = "does not record how busy the machine was when it started"


@pytest.mark.parametrize(
    ("bundle", "result_source", "refusal"),
    [
        (_run_at_load([9.0, 10.1, 3.0], 10), "internal", "5-minute load average of 10.1 on a machine with 10 CPUs"),
        (_run_at_load([30.0, 1.0, 1.0], 10), "internal", "1-minute load average of 30 on a machine with 10 CPUs"),
        (_run_at_load([10.0, 10.0, 30.0], 10), "internal", None),
        (_run_at_load(None, 10), "internal", NOT_RECORDED),
        (_run_at_load([None, None, None], 10), "internal", NOT_RECORDED),
        (_run_at_load([False, 0, 0], 10), "internal", NOT_RECORDED),
        (_run_at_load([0, -1, 0], 10), "internal", NOT_RECORDED),
        (_run_at_load([0, 0, 0], 0), "internal", NOT_RECORDED),
        (_run_at_load([1.0, 1.0, 1.0], None), "internal", NOT_RECORDED),
        ('{"run": 1}\n', "internal", NOT_RECORDED),
        (_run_at_load([40.0, 40.0, 40.0], None, "managed_cloud"), "internal", None),
        (_run_at_load([40.0, 40.0, 40.0], 10), "community", None),
    ],
    ids=[
        "busy-for-five-minutes",
        "sudden-burst",
        "at-the-limit",
        "load-not-recorded",
        "empty-samples",
        "boolean-sample",
        "negative-sample",
        "zero-cpus",
        "cpu-count-not-recorded",
        "no-environment",
        "managed-cloud-engine",
        "community-run",
    ],
)
def test_a_new_result_of_ours_needs_a_recorded_quiet_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bundle: str,
    result_source: str,
    refusal: str | None,
) -> None:
    manifest = {**json.loads(_manifest("manual")), "result_source": result_source}
    files = {f"{BUNDLE}.json": bundle, _sibling(f"{BUNDLE}.json"): json.dumps(manifest)}

    status = _main_with(tmp_path, monkeypatch, {}, files)
    printed = capsys.readouterr().out
    if refusal is None:
        assert status == 0
    else:
        assert status == 1
        assert refusal in printed


def test_the_guard_exempts_the_same_managed_engines_as_core() -> None:
    from benchbox.core.results.hardware_class import MANAGED_RUNTIME_TYPES

    assert MANAGED_RUNTIME_TYPES == guard.MANAGED_RUNTIME_TYPES


@pytest.mark.parametrize(("result_source", "status"), [("vendor", 0), ("internal", 1)])
def test_a_vendors_own_busy_machine_is_not_ours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, result_source: str, status: int
) -> None:
    bundle = f"{BUNDLE.replace('/bundles/', '/bundles/vendor/')}.json"
    manifest = {**json.loads(_manifest("manual")), "result_source": result_source}
    files = {bundle: _run_at_load([40.0, 40.0, 40.0], 10), _sibling(bundle): json.dumps(manifest)}

    assert _main_with(tmp_path, monkeypatch, {}, files) == status


def test_a_published_result_that_started_on_a_busy_machine_can_still_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flat = "results-data/bundles/tpch_sf1_duckdb_sql_20261206_064641_a110d817.json"
    repo, base = _repo(tmp_path, {flat: _run_at_load([40.0, 40.0, 40.0], 10), "policy.yml": yaml.safe_dump(POLICY)})
    (repo / BUNDLE).parent.mkdir(parents=True)
    (repo / flat).rename(repo / f"{BUNDLE}.json")
    head = _commit(repo, "move")
    monkeypatch.chdir(repo)

    arguments = ["--policy", "policy.yml", "--check", "results-data", "--repository", REPO]
    assert guard.main([*arguments, "--base", base, "--head", head]) == 0


def test_a_plans_file_added_for_an_existing_bundle_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    existing = {f"{BUNDLE}.json": '{"run": 1}\n', _sibling(BUNDLE + ".json"): _manifest("manual")}

    assert _main_with(tmp_path, monkeypatch, existing, {f"{BUNDLE}.plans.json": "{}\n"}) == 1


def test_a_bundle_added_with_its_plans_and_a_recorded_producer_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {**_added(f"{BUNDLE}.json", "manual"), f"{BUNDLE}.plans.json": "{}\n"}

    assert _main_with(tmp_path, monkeypatch, {}, files) == 0


FLAT = "results-data/bundles/tpch_sf1_duckdb_sql_20261206_064641_a110d817.json"


def test_a_bundle_moved_without_its_manifest_is_a_fresh_unrecorded_bundle(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {FLAT: '{"run": 1}\n', _sibling(FLAT): _manifest("manual")})
    (repo / BUNDLE).parent.mkdir(parents=True)
    (repo / FLAT).rename(repo / f"{BUNDLE}.json")
    head = _commit(repo, "move")

    assert guard.producer_findings(repo, base, head).unrecorded == [f"{BUNDLE}.json"]


def test_a_bundle_moved_with_its_manifest_needs_no_new_producer(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {FLAT: '{"run": 1}\n', _sibling(FLAT): _manifest("manual")})
    (repo / BUNDLE).parent.mkdir(parents=True)
    (repo / FLAT).rename(repo / f"{BUNDLE}.json")
    (repo / _sibling(FLAT)).rename(repo / _sibling(f"{BUNDLE}.json"))
    head = _commit(repo, "move")

    assert guard.producer_findings(repo, base, head).unrecorded == []


def test_a_plans_file_added_beside_a_relocated_bundle_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _repo(tmp_path, {FLAT: '{"run": 1}\n'})
    (repo / BUNDLE).parent.mkdir(parents=True)
    (repo / FLAT).rename(repo / f"{BUNDLE}.json")
    (repo / f"{BUNDLE}.plans.json").write_text("{}\n", encoding="utf-8")
    head = _commit(repo, "move and add")
    policy = tmp_path / "review.yml"
    policy.write_text(
        "evidence:\n  validated_additions:\n    - name: x\n      added:\n"
        "        - results-data/bundles/tpch/*/*/*_[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f].plans.json\n"
        "      attested_by: results-data\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(repo)

    assert (
        guard.main(
            ["--policy", str(policy), "--check", "results-data", "--base", base, "--head", head, "--repository", REPO]
        )
        == 1
    )


def test_a_second_copy_of_a_moved_bundle_is_not_a_move(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {FLAT: '{"run": 1}\n'})
    (repo / BUNDLE).parent.mkdir(parents=True)
    (repo / FLAT).rename(repo / f"{BUNDLE}.json")
    other = BUNDLE.replace("sf1.0", "sf10")
    (repo / other).parent.mkdir(parents=True)
    (repo / f"{other}.json").write_text('{"run": 1}\n', encoding="utf-8")
    head = _commit(repo, "move and copy")

    assert guard.producer_findings(repo, base, head).unrecorded == [f"{other}.json"]


def test_a_bundle_cannot_be_moved_in_from_outside_the_corpus(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {"tests/fixtures/shared.json": '{"run": 1}\n'})
    target = f"{BUNDLE}.json"
    (repo / target).parent.mkdir(parents=True)
    (repo / "tests/fixtures/shared.json").rename(repo / target)
    head = _commit(repo, "move in")

    assert guard.producer_findings(repo, base, head).unrecorded == [target]


def test_a_ci_manifest_from_another_bundle_does_not_ride_along_with_a_moved_bundle(tmp_path: Path) -> None:
    first = "results-data/bundles/tpch/duckdb/sf1/tpch_sf1_duckdb_sql_20261206_064641_a110d817.json"
    second = "results-data/bundles/tpch/duckdb/sf10/tpch_sf10_duckdb_sql_20261206_064641_a110d817.json"
    third = "results-data/bundles/tpch/duckdb/sf100/tpch_sf100_duckdb_sql_20261206_064641_a110d817.json"
    repo, base = _repo(tmp_path, {first: '{"run": 1}\n', _sibling(second): _manifest("ci")})
    (repo / third).parent.mkdir(parents=True)
    (repo / first).rename(repo / third)
    (repo / _sibling(second)).rename(repo / _sibling(third))
    head = _commit(repo, "swap")

    findings = guard.producer_findings(repo, base, head)

    assert findings.claims_ci == [_sibling(third)]


def test_a_plans_file_moved_from_elsewhere_is_not_tied_to_a_moved_bundle(tmp_path: Path) -> None:
    flat = "results-data/bundles/tpch_sf1_duckdb_sql_20261206_064641_a110d817.json"
    plans = "results-data/bundles/other/duckdb/sf1/tpch_sf1_duckdb_sql_20261206_064641_a110d817.plans.json"
    repo, base = _repo(tmp_path, {flat: '{"run": 1}\n', plans: "{}\n"})
    (repo / BUNDLE).parent.mkdir(parents=True)
    (repo / flat).rename(repo / f"{BUNDLE}.json")
    (repo / plans).rename(repo / f"{BUNDLE}.plans.json")
    head = _commit(repo, "move")

    assert f"{BUNDLE}.plans.json" not in guard.producer_findings(repo, base, head).moved


def test_unread_additions_from_a_fork_are_refused_even_with_a_manual_producer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _repo(tmp_path)
    head = _seed(repo, _added(f"{BUNDLE}.json", "manual"))
    policy = tmp_path / "review.yml"
    policy.write_text(
        "evidence:\n  validated_additions:\n    - name: x\n      added:\n"
        "        - results-data/bundles/tpch/*/*/*_[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f].json\n"
        "      attested_by: results-data\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(repo)
    argv = ["--policy", str(policy), "--check", "results-data", "--base", base, "--head", head, "--repository", REPO]

    assert guard.main([*argv, "--head-repository", "fork/r"]) == 1
    assert guard.main([*argv, "--head-repository", REPO.upper()]) == 0
    monkeypatch.delenv("PR_HEAD_REPOSITORY")
    assert guard.main(argv) == 1


@pytest.mark.parametrize(
    ("source", "code"),
    [("vendor", 1), ("bogus", 1), (" Vendor", 1), (5, 1), (None, 1), ("internal", 0), ("community", 0)],
)
def test_an_unread_manifest_may_not_grant_a_trust_label_beyond_internal_or_community(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, code: int
) -> None:
    manifest = json.dumps({"producer": "manual", "result_source": source}) + "\n"
    files = {f"{BUNDLE}.json": QUIET_BUNDLE, _sibling(f"{BUNDLE}.json"): manifest}

    assert _main_with(tmp_path, monkeypatch, {}, files) == code


def test_an_unread_addition_under_a_vendor_path_segment_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = BUNDLE.replace("/sf1.0/", "/vendor/")

    assert _main_with(tmp_path, monkeypatch, {}, _added(bundle, "manual")) == 1


@pytest.mark.parametrize(
    "extra",
    [
        {"cpu_attestation": {"attested_by": "maintainer"}},
        {"known_defects": ["reason"]},
        {"vendor_name": "Acme"},
        {"funding": "vendor-sponsored"},
        {"submitted_by": "someone"},
        {"manifest_version": "2.0"},
        {"plan_tier": "free"},
        {"self_run": False},
        {"vendor_permission": "x"},
        {"released_build": True},
    ],
)
def test_an_unread_manifest_may_not_carry_fields_the_stager_does_not_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: dict
) -> None:
    manifest = json.dumps({"producer": "manual", "result_source": "internal", **extra}) + "\n"
    files = {f"{BUNDLE}.json": '{"run": 1}\n', _sibling(f"{BUNDLE}.json"): manifest}

    assert _main_with(tmp_path, monkeypatch, {}, files) == 1


@pytest.mark.parametrize(
    ("provenance", "outcome"),
    [
        ({"source": "maintainer"}, 0),
        ({"source": "maintainer", "plan_tier": "paid", "self_run": True}, 0),
        ({"vendor_permission": "x"}, 1),
        ({"plan_tier": "free"}, 1),
        ({"funding": "free-trial"}, 1),
        ("text", 1),
    ],
)
def test_an_unread_bundle_may_declare_only_what_results_data_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provenance: object, outcome: int
) -> None:
    files = {
        f"{BUNDLE}.json": json.dumps({"run": 1, "environment": QUIET_START, "provenance": provenance}) + "\n",
        _sibling(f"{BUNDLE}.json"): _manifest("manual"),
    }

    assert _main_with(tmp_path, monkeypatch, {}, files) == outcome


def test_declarations_that_results_data_checks_may_stay_unread(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    declared = {"plan_tier": "paid", "self_run": True, "repeatable_with_benchbox_version": "0.6.1"}
    manifest = json.dumps({"producer": "manual", "result_source": "internal", **declared}) + "\n"
    files = {f"{BUNDLE}.json": QUIET_BUNDLE, _sibling(f"{BUNDLE}.json"): manifest}

    assert _main_with(tmp_path, monkeypatch, {}, files) == 0


def test_the_results_data_job_checks_vendor_declarations() -> None:
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    runs = [step for job in workflow["jobs"].values() for step in job.get("steps", [])]
    step = next(step for step in runs if "scripts/vendor_condition_corpus_report.py" in step.get("run", ""))

    assert step["id"] == "results-corpus"
    assert not step.get("continue-on-error")


def test_known_defects_are_unread_only_on_a_ci_claim_the_verifier_matched() -> None:
    record = {"result_source": "internal", "known_defects": ["x"]}

    assert guard.stamped_only({**record, "producer": "ci"})
    assert not guard.stamped_only({**record, "producer": "manual"})


PLANS = f"{BUNDLE}.plans.json"
TUNING = f"{BUNDLE}.tuning.json"
SIBLING = f"{BUNDLE}.manifest.json"
CI_MANIFEST = {
    "bundle_hash": "a" * 64,
    "companion_hashes": {Path(PLANS).name: "b" * 64, Path(TUNING).name: "c" * 64},
    "producer": "ci",
}
WITHOUT_PLANS = {**CI_MANIFEST, "companion_hashes": {Path(TUNING).name: "c" * 64}}


def _claims_after(
    tmp_path: Path, manifest: dict | None, *, deleted: tuple[str, ...] = (PLANS,), edited: tuple[str, ...] = ()
) -> list[str]:
    repo, base = _repo(
        tmp_path,
        {f"{BUNDLE}.json": "{}\n", PLANS: "{}\n", TUNING: "{}\n", SIBLING: json.dumps(CI_MANIFEST) + "\n"},
    )
    for name in deleted:
        (repo / name).unlink()
    files = dict.fromkeys(edited, '{"changed": 1}\n')
    if manifest is not None:
        files[SIBLING] = json.dumps(manifest, indent=2) + "\n"
    head = _seed(repo, files)
    return guard.producer_findings(repo, base, head).claims_ci


def test_a_ci_manifest_may_drop_the_entry_of_a_deleted_plans_file(tmp_path: Path) -> None:
    assert _claims_after(tmp_path, WITHOUT_PLANS) == []


@pytest.mark.parametrize(
    ("manifest", "deleted", "edited"),
    [
        pytest.param({**WITHOUT_PLANS, "funding": "personal"}, (PLANS,), (), id="other-edit"),
        pytest.param(WITHOUT_PLANS, (), (), id="file-stays"),
        pytest.param(None, (PLANS,), (), id="entry-stays"),
        pytest.param(
            {**CI_MANIFEST, "companion_hashes": {Path(TUNING).name: "d" * 64}}, (PLANS,), (), id="hash-changed"
        ),
        pytest.param({**WITHOUT_PLANS, "bundle_hash": "d" * 64}, (PLANS,), (), id="bundle-hash-changed"),
        pytest.param(WITHOUT_PLANS, (PLANS,), (f"{BUNDLE}.json",), id="primary-changed"),
        pytest.param(WITHOUT_PLANS, (PLANS, f"{BUNDLE}.json"), (), id="primary-deleted"),
        pytest.param(
            {key: value for key, value in WITHOUT_PLANS.items() if key != "producer"},
            (PLANS,),
            (),
            id="producer-removed",
        ),
        pytest.param({**WITHOUT_PLANS, "producer": "manual"}, (PLANS,), (), id="producer-changed"),
        pytest.param(
            {**CI_MANIFEST, "companion_hashes": {Path(PLANS).name: "b" * 64}}, (TUNING,), (), id="tuning-withdrawn"
        ),
    ],
)
def test_every_other_change_to_a_ci_manifest_still_needs_proof(
    tmp_path: Path, manifest: dict | None, deleted: tuple[str, ...], edited: tuple[str, ...]
) -> None:
    assert _claims_after(tmp_path, manifest, deleted=deleted, edited=edited) == [SIBLING]


UNRANKED = {
    **CI_MANIFEST,
    "known_defects": ["superseded-measurement-method"],
    "known_defect_reason": "Measured with an XML reader BenchBox no longer uses.",
}


def test_a_ci_manifest_may_gain_the_reason_its_result_is_not_ranked(tmp_path: Path) -> None:
    assert _claims_after(tmp_path, UNRANKED, deleted=()) == []


@pytest.mark.parametrize(
    ("manifest", "deleted", "edited"),
    [
        pytest.param({**UNRANKED, "known_defects": []}, (), (), id="no-defect-named"),
        pytest.param({**CI_MANIFEST, "known_defect_reason": "Old."}, (), (), id="reason-alone"),
        pytest.param({**UNRANKED, "bundle_hash": "d" * 64}, (), (), id="bundle-hash-changed"),
        pytest.param({**UNRANKED, "funding": "personal"}, (), (), id="other-edit"),
        pytest.param({**UNRANKED, "producer": "manual"}, (), (), id="producer-changed"),
        pytest.param(UNRANKED, (), (f"{BUNDLE}.json",), id="primary-changed"),
        pytest.param(UNRANKED, (f"{BUNDLE}.json",), (), id="primary-deleted"),
    ],
)
def test_a_known_defect_covers_no_other_change_to_a_ci_manifest(
    tmp_path: Path, manifest: dict, deleted: tuple[str, ...], edited: tuple[str, ...]
) -> None:
    assert _claims_after(tmp_path, manifest, deleted=deleted, edited=edited) == [SIBLING]


IDENTITY = {
    "bundle_file": f"{Path(BUNDLE).name}.json",
    "bundle_hash": "a" * 64,
    "manifest_version": "1.0",
    "result_source": "internal",
}
UNRANKING = {**IDENTITY, "known_defects": ["superseded-measurement-method"]}
OUTCOMES = {"results-data/compliance-classes.json": '{"results": {"changed": 1}}\n'}


@pytest.mark.parametrize(
    ("manifest", "others", "expected"),
    [
        pytest.param(UNRANKING, OUTCOMES, 0, id="only-unranks"),
        pytest.param(UNRANKING, {}, 1, id="reviewed-outcomes-unchanged"),
        pytest.param(IDENTITY, OUTCOMES, 1, id="names-no-defect"),
        pytest.param({**UNRANKING, "known_defect_reason": "Measured with an old reader."}, OUTCOMES, 0, id="reason"),
        pytest.param({**UNRANKING, "producer": "manual"}, OUTCOMES, 1, id="claims-manual"),
        pytest.param({**UNRANKING, "producer": "ci"}, OUTCOMES, 1, id="claims-ci"),
        pytest.param({**UNRANKING, "result_source": "community"}, OUTCOMES, 1, id="relabels-origin"),
        pytest.param({k: v for k, v in UNRANKING.items() if k != "result_source"}, OUTCOMES, 1, id="drops-origin"),
        pytest.param({**UNRANKING, "funding": "personal"}, OUTCOMES, 1, id="claims-funding"),
        pytest.param(UNRANKING, {**OUTCOMES, f"{BUNDLE}.json": '{"changed": 1}\n'}, 1, id="bundle-changed"),
    ],
)
def test_a_manifest_added_beside_a_published_bundle_may_only_unrank_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manifest: dict, others: dict[str, str], expected: int
) -> None:
    repo, base = _repo(tmp_path, {f"{BUNDLE}.json": "{}\n", "results-data/compliance-classes.json": "{}\n"})
    head = _seed(repo, {SIBLING: json.dumps(manifest) + "\n", **others})
    monkeypatch.chdir(repo)
    monkeypatch.setattr(guard, "await_verifier", lambda *_: False)
    argv = _main_argv(repo, base, head)
    Path(argv[1]).write_text(
        "evidence:\n  validated_additions:\n    - name: s\n      added:\n"
        "        - results-data/bundles/tpch/*/*/*.manifest.json\n      attested_by: results-data\n",
        encoding="utf-8",
    )

    assert guard.main(argv) == expected


@pytest.mark.parametrize(
    "after",
    [
        pytest.param(CI_MANIFEST, id="defect-removed"),
        pytest.param({**UNRANKED, "known_defect_reason": "Another reason."}, id="reason-rewritten"),
        pytest.param({**UNRANKED, "known_defects": ["superseded-data-generator"]}, id="defect-replaced"),
    ],
)
def test_changing_a_recorded_defect_on_a_ci_manifest_needs_proof(tmp_path: Path, after: dict) -> None:
    repo, base = _repo(tmp_path, {f"{BUNDLE}.json": "{}\n", SIBLING: json.dumps(UNRANKED) + "\n"})
    head = _seed(repo, {SIBLING: json.dumps(after) + "\n"})

    assert guard.producer_findings(repo, base, head).claims_ci == [SIBLING]


def test_a_new_ci_manifest_beside_a_deleted_plans_file_needs_proof(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {f"{BUNDLE}.json": "{}\n", PLANS: "{}\n"})
    (repo / PLANS).unlink()
    head = _seed(repo, {SIBLING: json.dumps(WITHOUT_PLANS) + "\n"})

    assert guard.producer_findings(repo, base, head).claims_ci == [SIBLING]


def test_deleting_a_ci_manifest_while_its_bundle_stays_needs_proof(tmp_path: Path) -> None:
    assert _claims_after(tmp_path, None, deleted=(SIBLING,)) == [SIBLING]


def test_withdrawing_a_whole_ci_result_needs_no_proof(tmp_path: Path) -> None:
    assert _claims_after(tmp_path, None, deleted=(f"{BUNDLE}.json", PLANS, TUNING, SIBLING)) == []


def test_moving_a_ci_bundle_without_its_manifest_needs_proof(tmp_path: Path) -> None:
    old = "results-data/bundles/tpch_sf1_duckdb_sql_20261206_064641_a110d817"
    repo, base = _repo(tmp_path, {f"{old}.json": '{"run": 1}\n', f"{old}.manifest.json": _manifest("ci")})
    (repo / BUNDLE).parent.mkdir(parents=True, exist_ok=True)
    (repo / f"{old}.json").rename(repo / f"{BUNDLE}.json")
    (repo / f"{old}.manifest.json").unlink()
    head = _seed(repo, {SIBLING: _manifest("manual", 2)})

    assert guard.producer_findings(repo, base, head).claims_ci == [f"{old}.manifest.json"]
