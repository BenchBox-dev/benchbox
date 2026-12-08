from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.validate_submission import main

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _minimal_bundle():
    return {
        "version": "2.2",
        "run": {"id": "a", "timestamp": "2026-04-01T12:00:00", "total_duration_ms": 5000},
        "benchmark": {"id": "tpch", "name": "TPC-H", "scale_factor": 1.0},
        "platform": {"name": "DuckDB", "version": "1.4.3"},
        "summary": {"validation": "passed", "queries": {"total": 22, "passed": 22, "failed": 0}},
        "queries": [
            {
                "id": f"Q{i}",
                "ms": 100 + i * 10,
                "status": "SUCCESS",
                "rows": 5,
                "row_count_validation": {"status": "PASSED", "expected": 5, "actual": 5},
            }
            for i in range(1, 23)
        ],
    }


def test_corpus_flag_missing_file_fails_closed(tmp_path: Path):
    bundle = tmp_path / "b.json"
    bundle.write_text(json.dumps(_minimal_bundle()), encoding="utf-8")
    assert main([str(bundle), "--corpus-changed-paths", str(tmp_path / "missing.txt")]) == 1


def test_corpus_flag_empty_file_passes(tmp_path: Path):
    bundle = tmp_path / "b.json"
    bundle.write_text(json.dumps(_minimal_bundle()), encoding="utf-8")
    empty = tmp_path / "corpus.txt"
    empty.write_text("", encoding="utf-8")

    assert main([str(bundle), "--corpus-changed-paths", str(empty)]) == 0


def test_corpus_flag_valid_paths_pass(tmp_path: Path):
    bundle = tmp_path / "b.json"
    bundle.write_text(json.dumps(_minimal_bundle()), encoding="utf-8")
    corpus = tmp_path / "corpus.txt"
    corpus.write_text("results-data/corpus/foo.json\n", encoding="utf-8")
    assert main([str(bundle), "--corpus-changed-paths", str(corpus)]) == 0


def test_corpus_flag_invalid_path_fails(tmp_path: Path):
    bundle = tmp_path / "b.json"
    bundle.write_text(json.dumps(_minimal_bundle()), encoding="utf-8")
    corpus = tmp_path / "corpus.txt"
    corpus.write_text("/etc/passwd\n", encoding="utf-8")
    assert main([str(bundle), "--corpus-changed-paths", str(corpus)]) == 1


def test_corpus_flag_parity_with_bundle_validation(tmp_path: Path):

    bundle = tmp_path / "b.json"
    bundle.write_text(json.dumps(_minimal_bundle()), encoding="utf-8")
    empty = tmp_path / "corpus.txt"
    empty.write_text("", encoding="utf-8")
    assert main([str(bundle), "--corpus-changed-paths", str(empty), "--require-manifest"]) == 1


def _candidate_root(tmp_path: Path) -> Path:
    root = tmp_path / "candidate"
    (root / "results-data/bundles").mkdir(parents=True)
    return root


def _paths_file(tmp_path: Path, *paths: str) -> Path:
    listing = tmp_path / "changed.txt"
    listing.write_text("\n".join(paths) + "\n", encoding="utf-8")
    return listing


def test_new_bundle_absent_from_the_base_checkout_is_validated_from_the_candidate_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    base = tmp_path / "base"
    base.mkdir()
    monkeypatch.chdir(base)
    root = _candidate_root(tmp_path)
    new_path = "results-data/bundles/new.json"
    (root / new_path).write_text(json.dumps(_minimal_bundle()), encoding="utf-8")
    listing = _paths_file(tmp_path, new_path)

    assert main(["--corpus-changed-paths", str(listing)]) == 1
    assert main(["--corpus-changed-paths", str(listing), "--candidate-root", str(root)]) == 0
    capsys.readouterr()
    assert main([str(root / new_path), "--corpus-changed-paths", str(listing), "--candidate-root", str(root)]) == 1
    output = capsys.readouterr().out
    assert "disallowed corpus path" not in output
    assert "Corpus bundles must carry an export section" in output


def test_candidate_root_rejects_symlink_and_executable_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "base"
    base.mkdir()
    monkeypatch.chdir(base)
    root = _candidate_root(tmp_path)
    target = tmp_path / "target.json"
    target.write_text("{}", encoding="utf-8")
    (root / "results-data/bundles/link.json").symlink_to(target)
    executable = root / "results-data/bundles/exec.json"
    executable.write_text("{}", encoding="utf-8")
    executable.chmod(0o755)

    for name in ("link.json", "exec.json"):
        listing = _paths_file(tmp_path, f"results-data/bundles/{name}")
        assert main(["--corpus-changed-paths", str(listing), "--candidate-root", str(root)]) == 1


def test_candidate_root_must_be_a_directory(tmp_path: Path) -> None:
    listing = _paths_file(tmp_path, "results-data/bundles/new.json")

    assert main(["--corpus-changed-paths", str(listing), "--candidate-root", str(tmp_path / "missing")]) == 1
