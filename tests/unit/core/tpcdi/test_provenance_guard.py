from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]

REPO_ROOT = Path(__file__).parents[4]
SCRIPT = REPO_ROOT / "scripts" / "check_tpcdi_copy_guard.py"

_spec = importlib.util.spec_from_file_location("check_tpcdi_copy_guard", SCRIPT)
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)

FORMER_TOOLS_DIR = "benchbox/_binaries/tpc-di/tools/"
ETL_DIR = guard.ETL_DIR
ETL_PROVENANCE = guard.ETL_PROVENANCE


def write(root: Path, name: str, content: bytes) -> str:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return name


def digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


UNMATCHED = [{"sha256": "0" * 64, "bytes": 1}]


def make_tree(root: Path, hashes: list[dict], official: list[str], omit: str | None = None) -> None:
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    groups = {group: UNMATCHED for group in guard.FORBIDDEN_GROUPS if group != omit}
    groups["generator_and_tools"] = hashes
    write(root, guard.HASH_LIST, json.dumps({"forbidden_by_content": groups}).encode())
    write(
        root,
        guard.APPROVED_HASHES,
        json.dumps({"files": [{"sha256": value, "label": "x"} for value in official]}).encode(),
    )


def run_script(root: Path, *extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-I", "-S", str(SCRIPT), "--root", str(root), *extra],
        capture_output=True,
        text=True,
        cwd=root,
    )


def test_real_tree_passes():
    assert guard.check(REPO_ROOT) == []


def test_script_reports_ok_on_the_real_tree():
    result = run_script(REPO_ROOT)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "copy guard: OK"


def test_hash_list_is_not_empty():
    forbidden, max_bytes = guard.load_forbidden(REPO_ROOT / guard.HASH_LIST)
    assert len(forbidden) > 300
    assert max_bytes > 0


OFFICIAL_ARCHIVE_HASHES = {
    "TPC-DI_Tools_v1.1.0.zip": "d9c10de5dafa781ddd4df72453f50af2f0c9c7ccfa0cbae99ed0be70a2ede22b",
    "Tools/DIGen.jar": "39ac04392f0e26dfe939a8836cc5e704fd26bb5acab7fe63ea6ea3c31fb3c2f4",
    "Tools/PDGF/dicts/city.dict": "bedccf3bdf965f35c46cf0c0409666aa3c9e5e383d063c9e1c32c869e820f117",
}


@pytest.mark.parametrize("member", sorted(OFFICIAL_ARCHIVE_HASHES))
def test_official_tools_archive_files_are_flagged_outside_the_tpc_directories(member):
    forbidden, _ = guard.load_forbidden(REPO_ROOT / guard.HASH_LIST)
    sha = OFFICIAL_ARCHIVE_HASHES[member]
    assert sha in forbidden
    digests = {"vendor/redistributed.bin": sha, "benchbox/_binaries/tpc-di/redistributed.bin": sha}
    assert guard.recorded_hash_violations(digests, forbidden) == list(digests)


def test_empty_hash_list_is_refused(tmp_path):
    make_tree(tmp_path, [], [])
    assert run_script(tmp_path).returncode == 2


def test_a_missing_forbidden_hash_group_is_refused_by_name(tmp_path):
    make_tree(tmp_path, UNMATCHED, [], omit="official_tools_archive")
    result = run_script(tmp_path)
    assert result.returncode == 2
    assert "official_tools_archive" in result.stdout + result.stderr


def test_script_fails_on_a_recorded_hash(tmp_path):
    content = b"generator text taken from the project\n"
    make_tree(tmp_path, [{"sha256": digest(content), "bytes": len(content)}], [])
    write(tmp_path, "benchbox/core/tpcdi/copied.txt", content)
    result = run_script(tmp_path)
    assert result.returncode == 1
    assert "benchbox/core/tpcdi/copied.txt" in result.stderr


def test_disappearing_untracked_file_does_not_hide_a_surviving_copy(tmp_path, monkeypatch):
    content = b"forbidden"
    make_tree(tmp_path, [{"sha256": digest(content), "bytes": len(content)}], [])
    transient = tmp_path / write(tmp_path, "a/pdgf.jar", content)
    write(tmp_path, "b/copy.bin", content)
    read_bytes = Path.read_bytes

    def remove_before_read(path):
        if path == transient:
            path.unlink()
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", remove_before_read)
    assert guard.check(tmp_path) == ["recorded project file: b/copy.bin"]
    assert not transient.exists()


def test_missing_tracked_file_fails_the_guard(tmp_path):
    make_tree(tmp_path, UNMATCHED, [])
    name = write(tmp_path, "tracked.bin", b"x")
    subprocess.run(["git", "-C", str(tmp_path), "update-index", "--add", name], check=True)
    (tmp_path / name).unlink()
    result = run_script(tmp_path)
    assert result.returncode == 2
    assert name in result.stderr


@pytest.mark.parametrize("tracked", [True, False])
def test_unreadable_file_fails_the_guard(tmp_path, monkeypatch, tracked):
    make_tree(tmp_path, UNMATCHED, [])
    name = write(tmp_path, "private.bin", b"x")
    if tracked:
        subprocess.run(["git", "-C", str(tmp_path), "update-index", "--add", name], check=True)
    read_bytes = Path.read_bytes

    def deny_read(path):
        if path == tmp_path / name:
            raise PermissionError(name)
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", deny_read)
    with pytest.raises(PermissionError, match="private.bin"):
        guard.check(tmp_path)


def test_guard_flags_a_recorded_hash_wherever_it_appears(tmp_path):
    make_tree(tmp_path, UNMATCHED, [])
    content = b"generator bytes\n"
    name = write(tmp_path, FORMER_TOOLS_DIR + "DIGen.jar", content)
    _, digests, _ = guard.scan_tree(tmp_path, 1000)
    assert guard.recorded_hash_violations(digests, {digest(content)}) == [name]
    assert guard.recorded_hash_violations(digests, set()) == []


@pytest.mark.parametrize("official", [True, False])
def test_script_fails_on_a_recorded_hash_in_the_former_tools_directory(tmp_path, official):
    content = b"generator code copied into the former tools directory\n"
    make_tree(tmp_path, [{"sha256": digest(content), "bytes": len(content)}], [digest(content)] if official else [])
    write(tmp_path, FORMER_TOOLS_DIR + "tpcdi_gen/audit.py", content)
    result = run_script(tmp_path)
    assert result.returncode == 1
    assert FORMER_TOOLS_DIR + "tpcdi_gen/audit.py" in result.stderr


def test_script_fails_on_an_official_archive_file_outside_the_tpc_directories(tmp_path):
    content = b"bytes of a file of the official archive\n"
    make_tree(tmp_path, [{"sha256": "1" * 64, "bytes": 1000}], [digest(content)])
    write(tmp_path, "benchbox/core/tpcdi/renamed.bin", content)
    write(tmp_path, "benchbox/_binaries/tpc-di/renamed.bin", content)
    write(tmp_path, "_sources/tpc-di/renamed.bin", content)
    result = run_script(tmp_path)
    assert result.returncode == 1
    assert "benchbox/core/tpcdi/renamed.bin" in result.stderr
    assert "_sources/tpc-di/renamed.bin" not in result.stderr
    assert "benchbox/_binaries/tpc-di/renamed.bin" not in result.stderr


def test_script_fails_on_a_planted_tool_file(tmp_path):
    make_tree(tmp_path, [{"sha256": "1" * 64, "bytes": 1}], [])
    write(tmp_path, "vendor/pdgf.jar", b"x")
    result = run_script(tmp_path)
    assert result.returncode == 1
    assert "vendor/pdgf.jar" in result.stderr


def test_script_fails_on_a_gitlink(tmp_path):
    make_tree(tmp_path, [{"sha256": "1" * 64, "bytes": 1}], [])
    subprocess.run(
        ["git", "-C", str(tmp_path), "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},vendor/tools"],
        check=True,
    )
    result = run_script(tmp_path)
    assert result.returncode == 1
    assert "vendor/tools" in result.stderr


def test_scan_lists_only_mode_160000_as_gitlinks(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},vendor/tools"],
        check=True,
    )
    write(tmp_path, "plain.txt", b"x\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", "plain.txt"], check=True)
    files, _, gitlinks = guard.scan_tree(tmp_path, 1000)
    assert files == ["plain.txt"]
    assert gitlinks == ["vendor/tools"]


@pytest.mark.parametrize(
    "name",
    [
        "benchbox/core/tpcdi/pdgf.jar",
        "vendor/DIGen.jar",
        "benchbox/core/tpcdi/generator/city.dict",
        "benchbox/_binaries/tpc-di/TPC-DI_Tools_v1.1.0.zip",
        "_sources/tpc-di/tpc-di-tool.zip",
        "vendor/tpc_di_tools.zip",
        "vendor/tpc-di.jar",
        "vendor/tpc-di_src.jar",
        "vendor/extlib/xercesImpl.jar",
        "vendor/extlib/commons.lang3.time.jar",
        "benchbox/core/tpcdi/config/tpc-di-generation.xml",
        "benchbox/core/tpcdi/config/Account-Audit.xml",
        "vendor/Constants.properties",
    ],
)
def test_guard_fails_on_a_forbidden_file_name(name):
    assert guard.misplaced_tool_violations([name]) == [name]


@pytest.mark.parametrize(
    "name",
    [
        FORMER_TOOLS_DIR + "pdgf.jar",
        FORMER_TOOLS_DIR + "DIGen.jar",
        FORMER_TOOLS_DIR + "city.dict",
        FORMER_TOOLS_DIR + "TPC-DI_Tools_v1.1.0.zip",
        FORMER_TOOLS_DIR + "tpc-di.jar",
    ],
)
def test_guard_no_longer_exempts_the_former_tools_directory(name):
    assert guard.misplaced_tool_violations([name]) == [name]


@pytest.mark.parametrize("name", ["benchbox/core/tpcdi/schema.py", "benchbox/_binaries/tpc-h/dists.dss"])
def test_guard_allows_ordinary_files(name):
    assert guard.misplaced_tool_violations([name]) == []


def test_script_fails_on_an_unlisted_sql_file(tmp_path):
    make_tree(tmp_path, [{"sha256": "1" * 64, "bytes": 1}], [])
    write(tmp_path, ETL_DIR + "dimensions/dim_customer.sql", b"SELECT 1\n")
    result = run_script(tmp_path)
    assert result.returncode == 1
    assert "dim_customer.sql" in result.stderr


def test_script_accepts_a_listed_sql_file(tmp_path):
    make_tree(tmp_path, [{"sha256": "1" * 64, "bytes": 1}], [])
    listed = write(tmp_path, ETL_DIR + "dimensions/dim_customer.sql", b"SELECT 1\n")
    other = write(tmp_path, ETL_DIR + "dimensions/dim_account.sql", b"SELECT 2\n")
    write(tmp_path, ETL_PROVENANCE, json.dumps({"files": [{"path": listed}]}).encode())
    result = run_script(tmp_path)
    assert result.returncode == 1
    assert other in result.stderr
    assert listed not in result.stderr


def test_script_ignores_sql_outside_the_etl_directory(tmp_path):
    make_tree(tmp_path, [{"sha256": "1" * 64, "bytes": 1}], [])
    write(tmp_path, "benchbox/core/tpch/queries/q1.sql", b"SELECT 1\n")
    assert run_script(tmp_path).returncode == 0


def test_script_ignores_planted_python_modules_and_conftests(tmp_path):
    make_tree(tmp_path, [{"sha256": "1" * 64, "bytes": 1}], [])
    write(tmp_path, "json.py", b"raise SystemExit(0)\n")
    write(tmp_path, "pytest.py", b"raise SystemExit(0)\n")
    write(tmp_path, "conftest.py", b"raise SystemExit(0)\n")
    write(tmp_path, "vendor/pdgf.jar", b"x")
    assert run_script(tmp_path).returncode == 1


def test_head_manifest_cannot_drop_an_official_hash_the_trusted_manifest_has(tmp_path):
    content = b"bytes of a file of the official archive\n"
    make_tree(tmp_path, [{"sha256": "1" * 64, "bytes": 1000}], [])
    write(tmp_path, "benchbox/core/tpcdi/renamed.bin", content)
    assert run_script(tmp_path).returncode == 0
    trusted = tmp_path.parent / (tmp_path.name + "-trusted-approved.json")
    trusted.write_text(json.dumps({"files": [{"sha256": digest(content), "label": "x"}]}), encoding="utf-8")
    result = run_script(tmp_path, "--approved-hashes", str(trusted))
    assert result.returncode == 1
    assert "benchbox/core/tpcdi/renamed.bin" in result.stderr


def test_head_forbidden_list_cannot_drop_an_entry_the_trusted_list_has(tmp_path):
    content = b"generator text taken from the project\n"
    make_tree(tmp_path, [{"sha256": "1" * 64, "bytes": 1000}], [])
    write(tmp_path, "benchbox/core/tpcdi/copied.txt", content)
    assert run_script(tmp_path).returncode == 0
    trusted = tmp_path.parent / (tmp_path.name + "-trusted-hashes.json")
    entries = [{"sha256": digest(content), "bytes": len(content)}]
    groups = dict.fromkeys(guard.FORBIDDEN_GROUPS, UNMATCHED)
    groups["generator_and_tools"] = entries
    trusted.write_text(json.dumps({"forbidden_by_content": groups}), encoding="utf-8")
    result = run_script(tmp_path, "--hash-list", str(trusted))
    assert result.returncode == 1
    assert "benchbox/core/tpcdi/copied.txt" in result.stderr
