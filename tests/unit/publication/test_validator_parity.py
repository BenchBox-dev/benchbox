from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tests.utilities.posix_shell import run_posix_shell, skip_without_posix_shell

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts/publication/validator_parity.py"


def _load_parity_module():
    spec = importlib.util.spec_from_file_location("validator_parity_under_test", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_validator_parity_script_exists() -> None:
    assert SCRIPT.is_file(), "scripts/publication/validator_parity.py must exist (A2 w4)"


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True, check=False)
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stderr}"
    return result.stdout.strip()


def _minimal_bundle_dict() -> dict:
    return {
        "version": "2.2",
        "run": {"id": "abc123", "timestamp": "2026-04-01T12:00:00", "total_duration_ms": 5000},
        "benchmark": {"id": "tpch", "name": "TPC-H", "scale_factor": 1.0},
        "platform": {"name": "DuckDB", "version": "1.4.3"},
        "summary": {"validation": "passed", "queries": {"total": 22, "passed": 22, "failed": 0}},
        "phases": {"validation": {"status": "PASSED"}},
        "queries": [
            {
                "id": f"Q{i}",
                "ms": 100 + i * 10,
                "status": "SUCCESS",
                "rows": 1,
                "row_count_validation": {"status": "PASSED", "expected": 1, "actual": 1},
            }
            for i in range(1, 23)
        ],
    }


def _init_fixture_repo(repo: Path, rel: str) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    bundle_file = repo / rel
    bundle_file.parent.mkdir(parents=True, exist_ok=True)
    bundle_file.write_text(json.dumps(_minimal_bundle_dict()), encoding="utf-8")
    _git(repo, "add", rel)
    _git(repo, "commit", "-m", "add bundle")
    return _git(repo, "rev-parse", "HEAD")


def test_head_vs_merge_real_payloads_diverge_when_head_missing(tmp_path: Path, monkeypatch) -> None:
    parity = _load_parity_module()
    repo = tmp_path / "fixture-repo"
    rel = "results-data/bundles/tpch_result.json"
    merge_sha = _init_fixture_repo(repo, rel)
    _git(repo, "rm", "-q", rel)
    _git(repo, "commit", "-m", "drop bundle")
    head_sha = _git(repo, "rev-parse", "HEAD")
    monkeypatch.setattr(parity, "CHECKOUT_ROOT", repo)

    merge_rc, _ = parity._run_validation_on_payload([rel], merge_sha)
    assert merge_rc == 0
    head_rc, head_msg = parity._run_validation_on_payload([rel], head_sha)
    assert head_rc == 1
    assert "No bundles extracted" in head_msg
    rc, message = parity.compare_head_merge_outcomes([rel], merge_sha, head_sha)
    assert rc == 1
    assert "diverged" in message


def test_head_vs_merge_real_payloads_agree_when_identical(tmp_path: Path, monkeypatch) -> None:
    parity = _load_parity_module()
    repo = tmp_path / "fixture-repo"
    rel = "results-data/bundles/tpch_result.json"
    first_sha = _init_fixture_repo(repo, rel)
    _git(repo, "commit", "--allow-empty", "-m", "unrelated")
    second_sha = _git(repo, "rev-parse", "HEAD")
    monkeypatch.setattr(parity, "CHECKOUT_ROOT", repo)

    rc, message = parity.compare_head_merge_outcomes([rel], first_sha, second_sha)
    assert rc == 0
    assert message.startswith("Parity OK")


SLIM_RUNTIME = [
    "scripts/validate_submission.py",
    "scripts/generate_corpus_inventory.py",
    "scripts/publication/validator_parity.py",
    "benchbox/validation/bundle.py",
    "benchbox/core/results/query_status.py",
    "benchbox/core/results/timing_fields.py",
    "benchbox/core/results/schema_policy.py",
    "benchbox/core/results/subscale_policy.py",
    "benchbox/core/results/corpus_rule.py",
    "benchbox/core/results/corpus_rule_data.json",
    "benchbox/core/results/comparison_identity.py",
    "benchbox/core/results/comparison_identity.json",
    "benchbox/utils/datagen_contract_registry.py",
    "benchbox/utils/datagen_contract_registry.json",
    "benchbox/utils/datagen_frozen_history.py",
]


def _copy_slim_runtime(repo: Path) -> None:
    for path in SLIM_RUNTIME:
        destination = repo / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes((REPO_ROOT / path).read_bytes())


@pytest.mark.parametrize("case", ["identical", "invalid_head", "missing_head", "missing_runtime"])
def test_parity_executes_real_payloads_in_an_isolated_slim_checkout(tmp_path: Path, case: str) -> None:
    repo = tmp_path / "slim"
    rel = "results-data/bundles/tpch_result.json"
    base = _init_fixture_repo(repo, rel)
    payload = _minimal_bundle_dict()
    payload["queries"][0]["ms"] += 1
    (repo / rel).write_text(json.dumps(payload), encoding="utf-8")
    _git(repo, "add", rel)
    _git(repo, "commit", "-m", "update bundle")
    merge = _git(repo, "rev-parse", "HEAD")
    head = merge
    if case == "missing_head":
        _git(repo, "rm", rel)
        _git(repo, "commit", "-m", "remove head payload")
        head = _git(repo, "rev-parse", "HEAD")
    elif case == "invalid_head":
        payload["summary"]["validation"] = "failed"
        (repo / rel).write_text(json.dumps(payload), encoding="utf-8")
        _git(repo, "add", rel)
        _git(repo, "commit", "-m", "invalid head payload")
        head = _git(repo, "rev-parse", "HEAD")

    _copy_slim_runtime(repo)
    if case == "missing_runtime":
        (repo / "benchbox/validation/bundle.py").unlink()
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "scripts/publication/validator_parity.py",
            "--base-sha",
            base,
            "--merge-sha",
            merge,
            "--head-sha",
            head,
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    if case == "identical":
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Changed bundles (1):" in result.stdout
        assert "Parity OK" in result.stdout
    else:
        assert result.returncode != 0, result.stdout + result.stderr
        if case in {"invalid_head", "missing_head"}:
            assert "diverged" in result.stderr
        else:
            assert "bundle.py" in result.stderr


def _offlist_bundle_dict(benchmark: str, compliance_class: str | None) -> dict:
    from benchbox.validation.bundle import CANONICAL_LOGICAL_QUERY_IDS

    canonical = sorted(CANONICAL_LOGICAL_QUERY_IDS[benchmark])
    if benchmark == "tpcds":
        variants = {"14": ("14a", "14b"), "23": ("23a", "23b"), "24": ("24a", "24b"), "39": ("39a", "39b")}
        canonical = sorted(
            {variant for query_id in canonical for variant in variants.get(query_id, (query_id,))},
        )
    payload = {
        "version": "2.1",
        "run": {"id": "abc123", "timestamp": "2026-04-01T12:00:00", "total_duration_ms": 5000},
        "benchmark": {"id": benchmark, "name": benchmark, "scale_factor": 2.0},
        "platform": {"name": "DuckDB", "version": "1.4.3"},
        "summary": {
            "validation": "no_reference",
            "queries": {"total": len(canonical), "passed": len(canonical), "failed": 0},
        },
        "phases": {"validation": {"status": "PASSED"}},
        "queries": [{"id": qid, "ms": 100 + index * 10, "status": "SUCCESS"} for index, qid in enumerate(canonical)],
    }
    if compliance_class is not None:
        payload["benchmark"]["compliance_class"] = compliance_class
    return payload


@pytest.mark.parametrize("allow_partial", [False, True], ids=["strict", "partial"])
@pytest.mark.parametrize("compliance_class", [None, "official", "unofficial_nonstandard"])
@pytest.mark.parametrize("benchmark_id", ["tpch", "tpcds"])
def test_parity_in_a_slim_checkout_matches_the_registry_verdict_for_off_list_scales(
    tmp_path: Path, monkeypatch, benchmark_id: str, compliance_class: str | None, allow_partial: bool
) -> None:
    repo = tmp_path / "slim"
    base = _init_fixture_repo(repo, "results-data/bundles/tpch_result.json")
    rel = f"results-data/bundles/offlist_{benchmark_id}.json"
    (repo / rel).write_text(json.dumps(_offlist_bundle_dict(benchmark_id, compliance_class)), encoding="utf-8")
    _git(repo, "add", rel)
    _git(repo, "commit", "-m", "add off-list bundle")
    merge = _git(repo, "rev-parse", "HEAD")

    parity = _load_parity_module()
    monkeypatch.setattr(parity, "CHECKOUT_ROOT", repo)
    registry_rc, registry_summary = parity._run_validation_on_payload([rel], merge, allow_partial=allow_partial)
    assert registry_rc == 0, registry_summary

    _copy_slim_runtime(repo)
    command = [
        sys.executable,
        "-I",
        "-S",
        "scripts/publication/validator_parity.py",
        "--base-sha",
        base,
        "--merge-sha",
        merge,
        "--head-sha",
        merge,
    ]
    if allow_partial:
        command.append("--allow-partial-validation")
    result = subprocess.run(command, cwd=repo, capture_output=True, text=True, check=False, timeout=120)

    assert result.returncode == registry_rc, result.stdout + result.stderr
    assert "Parity OK" in result.stdout
    assert f"{rel}: OK" in registry_summary.replace("\\", "/")
    assert f"{rel}: OK" in result.stdout.replace("\\", "/")


def test_missing_payload_at_requested_sha_fails_closed(tmp_path: Path, monkeypatch) -> None:
    parity = _load_parity_module()
    repo = tmp_path / "fixture-repo"
    rel = "results-data/bundles/tpch_result.json"
    merge_sha = _init_fixture_repo(repo, rel)
    monkeypatch.setattr(parity, "CHECKOUT_ROOT", repo)

    rc, message = parity._run_validation_on_payload(["results-data/bundles/ghost.json"], merge_sha)
    assert rc == 1
    assert "No bundles extracted" in message


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, encoding="utf-8", errors="replace", check=True
    ).stdout.strip()


def _collect_corpus_paths_step() -> str:
    workflow = yaml.safe_load((REPO_ROOT / ".github/workflows/validate-submission.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["validate"]["steps"]
    run = next(step["run"] for step in steps if step.get("name") == "Collect corpus changed paths")
    return "\n".join(line for line in run.splitlines() if "validate_submission.py" not in line)


def test_a_bundle_submission_passes_the_parity_corpus_check_with_the_paths_the_workflow_collects(
    tmp_path: Path, monkeypatch
) -> None:
    skip_without_posix_shell()
    repo = tmp_path / "corpus-repo"
    (repo / "results-data/corpus").mkdir(parents=True)
    (repo / "results-data/bundles").mkdir(parents=True)
    _git(repo.parent, "init", "-q", str(repo))
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "test")
    (repo / "results-data/corpus/index.json").write_text("{}\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")
    (repo / "results-data/bundles/tpch_sf1_duckdb_sql_20261202_000000_aaaaaaaa.json").write_text(
        "{}\n", encoding="utf-8"
    )
    (repo / "results-data/corpus/index.json").write_text('{"bundles": 1}\n', encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "submission")
    merge_sha = _git(repo, "rev-parse", "HEAD")
    combined = tmp_path / "corpus_changed_paths.txt"
    subtree = tmp_path / "corpus_subtree_paths.txt"

    run_posix_shell(
        _collect_corpus_paths_step(),
        cwd=repo,
        env={
            **os.environ,
            "BASE_SHA": base_sha,
            "MERGE_SHA": merge_sha,
            "CORPUS_CHANGED_PATHS_FILE": str(combined),
            "CORPUS_SUBTREE_PATHS_FILE": str(subtree),
        },
        check=True,
        capture_output=True,
    )

    assert combined.read_text(encoding="utf-8").split() == [
        "results-data/bundles/tpch_sf1_duckdb_sql_20261202_000000_aaaaaaaa.json",
        "results-data/corpus/index.json",
    ]
    assert subtree.read_text(encoding="utf-8").split() == ["results-data/corpus/index.json"]
    parity = _load_parity_module()
    monkeypatch.setattr(parity, "CHECKOUT_ROOT", repo)
    assert parity._validate_corpus_changed_paths(subtree, base_sha, merge_sha) == 0
    assert parity._validate_corpus_changed_paths(combined, base_sha, merge_sha) == 1


def test_validator_parity_uses_three_dot_semantics(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "diverged-repo"
    bundles = repo / "results-data/bundles"
    bundles.mkdir(parents=True)

    def commit(name: str, content: str = "{}\n") -> str:
        (bundles / name).write_text(content, encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", name)
        return _git(repo, "rev-parse", "HEAD")

    _git(tmp_path, "init", "-q", "-b", "main", str(repo))
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "test")
    commit("existing.json")
    _git(repo, "checkout", "-q", "-b", "pr")
    head_sha = commit("pr_side.json")
    _git(repo, "checkout", "-q", "main")
    base_sha = commit("existing.json", '{"base": "moved"}\n')
    parity = _load_parity_module()
    monkeypatch.setattr(parity, "CHECKOUT_ROOT", repo)

    assert parity._discover_changed_bundles(base_sha, head_sha) == ["results-data/bundles/pr_side.json"]


def test_head_vs_merge_divergence_fails(monkeypatch) -> None:
    parity = _load_parity_module()
    calls: list[str] = []

    def fake_validate(bundle_paths, sha, require_manifest=False, allow_partial=False):
        calls.append(sha)
        if sha == "merge" * 8:
            return 0, "merge ok"
        return 1, "head fail"

    monkeypatch.setattr(parity, "_run_validation_on_payload", fake_validate)
    rc, message = parity.compare_head_merge_outcomes(
        ["results-data/bundles/example.json"],
        "merge" * 8,
        "head0" * 8,
    )
    assert rc == 1
    assert "diverged" in message
    assert calls == ["merge" * 8, "head0" * 8]


def test_head_vs_merge_both_fail(monkeypatch) -> None:
    parity = _load_parity_module()
    monkeypatch.setattr(
        parity,
        "_run_validation_on_payload",
        lambda *args, **kwargs: (1, "fail"),
    )
    rc, message = parity.compare_head_merge_outcomes([], "a" * 40, "b" * 40)
    assert rc == 1
    assert "both" in message.lower() and "failed" in message.lower()


def test_head_vs_merge_both_succeed(monkeypatch) -> None:
    parity = _load_parity_module()
    monkeypatch.setattr(
        parity,
        "_run_validation_on_payload",
        lambda *args, **kwargs: (0, "ok"),
    )
    rc, message = parity.compare_head_merge_outcomes([], "a" * 40, "b" * 40)
    assert rc == 0
    assert message.startswith("Parity OK")


def test_validate_submission_corpus_flag_exists() -> None:
    from scripts.validate_submission import _validate_corpus_changed_paths_file

    assert callable(_validate_corpus_changed_paths_file)
    assert _validate_corpus_changed_paths_file(None) is None


def test_validator_parity_executable_and_parses_args() -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert "--base-sha" in result.stdout
    assert "--merge-sha" in result.stdout
    assert "--head-sha" in result.stdout
    assert "--corpus-changed-paths" in result.stdout


def test_validator_parity_needs_base_and_merge_sha(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPT)],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        check=False,
    )
    assert result.returncode == 2
    assert "BASE_SHA" in result.stderr or "MERGE_SHA" in result.stderr or "HEAD_SHA" in result.stderr


def test_validator_parity_check_without_shas_is_not_ok() -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--check"],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        check=False,
        env={
            k: v
            for k, v in __import__("os").environ.items()
            if k not in {"BASE_SHA", "MERGE_SHA", "HEAD_SHA", "PR_HEAD_SHA"}
        },
    )
    assert result.returncode != 0
    assert result.returncode == 2


def test_validator_parity_corpus_missing_file_is_error(tmp_path: Path) -> None:
    repo = REPO_ROOT
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo), capture_output=True, text=True, check=False)
    if base.returncode != 0:
        pytest.skip("no HEAD")
    sha = base.stdout.strip()
    missing = tmp_path / "missing.txt"
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--base-sha",
            sha,
            "--merge-sha",
            sha,
            "--head-sha",
            sha,
            "--corpus-changed-paths",
            str(missing),
        ],
        capture_output=True,
        text=True,
        cwd=str(repo),
        check=False,
    )
    assert result.returncode == 1
    assert "CORPUS_CHANGED_PATHS_FILE missing" in result.stderr or "missing" in result.stderr.lower()
