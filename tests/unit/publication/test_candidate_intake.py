from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts/publication/candidate_intake.py"
NEW_BUNDLE = "results-data/bundles/tpch/duckdb/new.json"


def _load():
    spec = importlib.util.spec_from_file_location("candidate_intake_under_test", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


intake = _load()


def _git(repo: Path, *args: str, stdin: str | None = None) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, input=stdin, capture_output=True, text=True, check=True, encoding="utf-8"
    ).stdout.strip()


def _stage(repo: Path, mode: str, path: str, content: str) -> None:
    oid = _git(repo, "hash-object", "-w", "--stdin", stdin=content)
    _git(repo, "update-index", "--add", "--cacheinfo", f"{mode},{oid},{path}")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "base"
    root.mkdir()
    _git(root, "init", "-q", "-b", "develop")
    _git(root, "config", "user.email", "t@example.invalid")
    _git(root, "config", "user.name", "t")
    (root / "results-data/bundles").mkdir(parents=True)
    (root / "results-data/bundles/existing.json").write_text("{}\n", encoding="utf-8")
    (root / "results-data/corpus-inventory.json").write_text("{}\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "base")
    monkeypatch.chdir(root)
    return root


def _candidate(repo: Path, mode: str = "100644", extra: dict[str, str] | None = None) -> tuple[str, str]:
    base = _git(repo, "rev-parse", "HEAD")
    if mode == "160000":
        _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{base},{NEW_BUNDLE}")
    else:
        _stage(repo, mode, NEW_BUNDLE, '{"candidate": true}\n')
    for path, content in (extra or {}).items():
        _stage(repo, "100644", path, content)
    _git(repo, "commit", "-q", "-m", "candidate")
    return base, _git(repo, "rev-parse", "HEAD")


def _extract(base: str, head: str, dest: Path) -> int:
    return intake.main(["extract", "--base-sha", base, "--merge-sha", head, "--head-sha", head, "--dest", str(dest)])


def test_regular_blob_is_extracted_exactly_to_a_separate_root(repo: Path, tmp_path: Path) -> None:
    base, head = _candidate(repo)
    dest = tmp_path / "candidate"

    assert _extract(base, head, dest) == 0

    assert (dest / NEW_BUNDLE).read_text(encoding="utf-8") == '{"candidate": true}\n'
    assert (dest / "results-data/bundles/existing.json").is_file()
    assert not (repo / NEW_BUNDLE).exists()


@pytest.mark.parametrize(
    ("mode", "label"),
    [("100755", "executable"), ("120000", "symlink"), ("160000", "gitlink")],
)
def test_non_regular_modes_fail_closed_before_extraction(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], mode: str, label: str
) -> None:
    base, head = _candidate(repo, mode)
    dest = tmp_path / "candidate"

    assert _extract(base, head, dest) == 1

    assert not dest.exists(), f"{label} candidate must not be extracted"
    assert f"mode {mode}" in capsys.readouterr().err


def test_a_bad_mode_on_the_pull_head_is_refused_when_the_merge_ref_is_clean(repo: Path, tmp_path: Path) -> None:
    base, head = _candidate(repo)
    clean_merge = head
    _stage(repo, "120000", NEW_BUNDLE, "target")
    _git(repo, "commit", "-q", "-m", "head differs")
    bad_head = _git(repo, "rev-parse", "HEAD")
    dest = tmp_path / "candidate"

    rc = intake.main(
        ["extract", "--base-sha", base, "--merge-sha", clean_merge, "--head-sha", bad_head, "--dest", str(dest)]
    )

    assert rc == 1
    assert not dest.exists()


def test_fork_guard_refuses_mixed_paths(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    base, head = _candidate(repo, extra={"scripts/evil.py": "print(1)\n"})

    assert intake.main(["fork-guard", "--base-sha", base, "--merge-sha", head]) == 1

    err = capsys.readouterr().err
    assert "scripts/evil.py" in err
    assert NEW_BUNDLE not in err


def test_fork_guard_refuses_other_corpus_files_next_to_the_inventory(repo: Path) -> None:
    base, head = _candidate(repo, extra={"results-data/corpus/index.json": "{}\n"})

    assert intake.main(["fork-guard", "--base-sha", base, "--merge-sha", head]) == 1


def test_fork_pr_with_a_new_bundle_and_the_regenerated_inventory_passes_from_the_candidate_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import generate_corpus_inventory as inventory_script

    work = tmp_path / "fork"
    work.mkdir()
    _git(work, "init", "-q", "-b", "develop")
    _git(work, "config", "user.email", "t@example.invalid")
    _git(work, "config", "user.name", "t")
    _git(work, "commit", "-q", "--allow-empty", "-m", "base")
    base = _git(work, "rev-parse", "HEAD")
    bundle_path = work / "results-data/bundles/tpch_new.json"
    bundle_path.parent.mkdir(parents=True)
    bundle_path.write_text(
        json.dumps(
            {
                "version": "2.1",
                "run": {"id": "r", "timestamp": "2026-04-12T12:00:00+00:00", "total_duration_ms": 1},
                "benchmark": {"id": "tpch", "name": "TPC-H", "scale_factor": 0.01, "test_type": "power"},
                "platform": {"name": "DuckDB", "version": "1.0.0"},
                "summary": {"queries": {"total": 1, "passed": 1, "failed": 0}},
                "queries": [{"id": "Q1", "ms": 1, "status": "pass"}],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(work)
    assert inventory_script.main(["--write", "--root", str(work)]) == 0
    _git(work, "add", "results-data")
    _git(work, "commit", "-q", "-m", "bundle and inventory")
    head = _git(work, "rev-parse", "HEAD")
    dest = tmp_path / "candidate"

    assert intake.main(["fork-guard", "--base-sha", base, "--merge-sha", head]) == 0
    assert _extract(base, head, dest) == 0
    assert (dest / "results-data/corpus-inventory.json").is_file()
    assert inventory_script.main(["--check", "--root", str(dest)]) == 0


def test_an_executable_or_symlinked_inventory_is_refused(repo: Path, tmp_path: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    _stage(repo, "120000", "results-data/corpus-inventory.json", "elsewhere")
    _git(repo, "commit", "-q", "-m", "link")
    head = _git(repo, "rev-parse", "HEAD")

    assert _extract(base, head, tmp_path / "candidate") == 1


def test_fork_guard_accepts_bundle_only_changes(repo: Path) -> None:
    base, head = _candidate(repo)

    assert intake.main(["fork-guard", "--base-sha", base, "--merge-sha", head]) == 0


def test_mixed_paths_do_not_stop_candidate_extraction_for_a_same_repo_pr(repo: Path, tmp_path: Path) -> None:
    base, head = _candidate(repo, extra={"benchbox/notes.txt": "maintainer note\n"})
    dest = tmp_path / "candidate"

    assert _extract(base, head, dest) == 0

    assert (dest / NEW_BUNDLE).is_file()
    assert not (dest / "benchbox/notes.txt").exists()


def test_symlink_swapped_in_for_an_existing_bundle_is_refused(repo: Path, tmp_path: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    _stage(repo, "120000", "results-data/bundles/existing.json", "/etc/passwd")
    _git(repo, "commit", "-q", "-m", "swap")
    head = _git(repo, "rev-parse", "HEAD")

    assert _extract(base, head, tmp_path / "candidate") == 1


def test_non_sha_arguments_are_refused(repo: Path, tmp_path: Path) -> None:
    assert intake.main(["fork-guard", "--base-sha", "HEAD", "--merge-sha", "HEAD"]) == 1
    assert _extract("HEAD", "HEAD", tmp_path / "candidate") == 1
