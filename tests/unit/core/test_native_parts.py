from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("benchbox_datagen", reason="benchbox-datagen is not installed")

from benchbox.core.native_parts import (
    PartSetError,
    generate_part_slice,
    parse_part_spec,
    part_stamp_paths,
    require_verified_part_set,
    verify_part_set,
)
from benchbox.core.part_guard import verified_part_set_in
from benchbox.core.part_replace import replace_part_set
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, file_sha256
from benchbox.utils.part_publication import publication_lock

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.data_generation,
]

PARTS = 4
SPECS = ("1-2/4", "3/4", "4/4")


@pytest.fixture(scope="module")
def part_set_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    directory = tmp_path_factory.mktemp("part-set") / "tpch"
    for spec in SPECS:
        generate_part_slice("tpch", 0.01, directory, parse_part_spec(spec))
    return directory


@pytest.fixture
def part_set(part_set_template: Path, tmp_path: Path) -> Path:
    directory = tmp_path / "tpch"
    shutil.copytree(part_set_template, directory)
    return directory


def test_interrupted_worker_blocks_replacement_until_attempt_is_moved_offline(part_set: Path) -> None:
    manifest = verify_part_set(part_set)
    replacement = part_set.with_name("replacement")
    shutil.copytree(part_set, replacement)
    expected = file_sha256(manifest)
    before = {p: (file_sha256(p), p.stat().st_mtime_ns) for p in part_set.iterdir() if p.is_file()}
    interrupted = """
import os, sys
from pathlib import Path
from benchbox.core import native_parts

native_parts._publish_part = lambda *args: os._exit(9)
native_parts.generate_part_slice("tpch", 0.01, Path(sys.argv[1]), native_parts.parse_part_spec("1/4"))
"""
    worker = subprocess.run([sys.executable, "-c", interrupted, str(part_set)], timeout=60)
    assert worker.returncode == 9
    (attempt,) = part_set.glob(".part-attempt-*")
    with pytest.raises(PartSetError, match="Stop all workers") as refusal:
        replace_part_set(part_set, replacement, expected_manifest_sha256=expected, readers_stopped=True)
    assert attempt.name in str(refusal.value)
    with publication_lock(part_set):
        attempt.rename(part_set.parent / "quarantined")
    assert {p: (file_sha256(p), p.stat().st_mtime_ns) for p in part_set.iterdir() if p.is_file()} == before
    replace_part_set(part_set, replacement, expected_manifest_sha256=expected, readers_stopped=True)
    assert file_sha256(manifest) == expected


def _edit_stamp(directory: Path, name_fragment: str, change: Any) -> None:
    path = next(path for path in part_stamp_paths(directory) if name_fragment in path.name)
    stamp = json.loads(path.read_text(encoding="utf-8"))
    change(stamp)
    path.write_text(json.dumps(stamp), encoding="utf-8")


@pytest.mark.parametrize(
    ("spec", "selected", "parts"),
    [("3/8", (3,), 8), ("1-4/8", (1, 2, 3, 4), 8), (" 2-2/2 ", (2,), 2)],
)
def test_part_spec_selects_consecutive_parts(spec: str, selected: tuple[int, ...], parts: int) -> None:
    selection = parse_part_spec(spec)
    assert (selection.selected, selection.parts) == (selected, parts)


@pytest.mark.parametrize("spec", ["3", "0/4", "5/4", "3-2/4", "1/1", "a/4", "1-/4", "1/4/5"])
def test_part_spec_rejects_invalid_values(spec: str) -> None:
    with pytest.raises(PartSetError, match="--datagen-part"):
        parse_part_spec(spec)


def test_concurrent_part_runs_keep_each_others_files(tmp_path: Path) -> None:
    directory = tmp_path / "tpch"
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [
            pool.submit(generate_part_slice, "tpch", 0.01, directory, parse_part_spec(spec))
            for spec in ("1-2/4", "3-4/4")
        ]
        for job in jobs:
            job.result()
    names = {path.name for path in directory.iterdir()}
    for table in ("lineitem", "orders", "part", "partsupp", "customer", "supplier"):
        assert {f"{table}.tbl.{part}" for part in range(1, PARTS + 1)} <= names
    assert {"nation.tbl", "region.tbl"} <= names
    assert len(part_stamp_paths(directory)) == 4
    verify_part_set(directory)


def test_refuse_an_unrelated_manifest(tmp_path: Path) -> None:
    full_manifest = tmp_path / MANIFEST_FILENAME
    full_manifest.write_text('{"sentinel": true}\n', encoding="utf-8")
    with pytest.raises(PartSetError, match="existing dataset"):
        generate_part_slice("tpch", 0.01, tmp_path, parse_part_spec("1/4"))
    assert full_manifest.read_text(encoding="utf-8") == '{"sentinel": true}\n'
    assert list(tmp_path.iterdir()) == [full_manifest]


def test_retry_single_part_of_range_is_a_noop(part_set: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    verify_part_set(part_set)
    before = {p.name: p.stat().st_mtime_ns for p in part_set.iterdir()}
    monkeypatch.setattr("benchbox.core.native_parts.write_native_tables", lambda *a, **kw: pytest.fail("regenerated"))
    generate_part_slice("tpch", 0.01, part_set, parse_part_spec("2/4"))
    assert {p.name: p.stat().st_mtime_ns for p in part_set.iterdir()} == before
    require_verified_part_set(part_set)


def test_compatible_patch_verifies_without_rewriting_or_mixing_writers(
    part_set: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import benchbox_datagen

    manifest = verify_part_set(part_set)
    original = manifest.read_bytes()
    files = {p: p.stat().st_mtime_ns for p in part_set.iterdir()}
    major, minor, patch = benchbox_datagen.__version__.split(".")
    monkeypatch.setattr(benchbox_datagen, "__version__", f"{major}.{minor}.{int(patch) + 1}")
    assert require_verified_part_set(part_set)
    verify_part_set(part_set)
    assert manifest.read_bytes() == original
    assert {p: p.stat().st_mtime_ns for p in part_set.iterdir()} == files
    with pytest.raises(PartSetError, match="Conflicting part-set identity"):
        generate_part_slice("tpch", 0.01, part_set, parse_part_spec("1/4"))


@pytest.mark.parametrize("incompatible", ["release", "evidence", "contract"])
def test_cross_release_verification_requires_patch_evidence(part_set: Path, incompatible: str) -> None:
    from benchbox.utils.datagen_contract import CLASS_UNVERIFIED, EVIDENCE_CLASS_FIELD
    from benchbox.utils.datagen_contract_registry import ENTRIES_FIELD

    for path in part_stamp_paths(part_set):
        stamp = json.loads(path.read_bytes())
        stamp["generator_backend_version"] = "0.0.1" if incompatible == "release" else "0.4.8"
        if incompatible == "evidence":
            stamp[EVIDENCE_CLASS_FIELD] = CLASS_UNVERIFIED
        if incompatible == "contract":
            stamp[ENTRIES_FIELD] = {}
        path.write_text(json.dumps(stamp), encoding="utf-8")
    with pytest.raises(PartSetError, match="Cannot verify parts"):
        verify_part_set(part_set)
    assert not (part_set / MANIFEST_FILENAME).exists()


def test_duplicate_attempts_repair_only_damaged_files(part_set: Path) -> None:
    verify_part_set(part_set)
    first = part_set / "orders.tbl.2"
    second = part_set / "part.tbl.2"
    original = {path: path.read_bytes() for path in (first, second)}
    times = {p: p.stat().st_mtime_ns for p in part_set.iterdir() if p not in original}
    first.write_bytes(b"x" * len(original[first]))
    second.unlink()
    with pytest.raises(PartSetError, match="changed"):
        require_verified_part_set(part_set)
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [
            pool.submit(generate_part_slice, "tpch", 0.01, part_set, parse_part_spec(spec)) for spec in ("2/4", "1-2/4")
        ]
        for job in jobs:
            job.result()
    assert {path: path.read_bytes() for path in original} == original
    assert all(p.stat().st_mtime_ns == mtime for p, mtime in times.items())
    require_verified_part_set(part_set)


@pytest.mark.parametrize("level", [None, 9])
def test_zstd_parts_match_the_full_write_and_repair_only_damaged_files(tmp_path: Path, level: int | None) -> None:
    from benchbox.utils.native_datagen import NativeLibraryRequest, write_native_tables

    directory, full = tmp_path / "parts", tmp_path / "full"
    codec = {"codec": "zstd", "level": level or 3}
    write_native_tables(NativeLibraryRequest("tpch", 0.01, compression=codec), full, parts=2)
    for spec in ("2/2", "1/2"):
        generate_part_slice("tpch", 0.01, directory, parse_part_spec(spec), compression="zstd", compression_level=level)
    manifest = json.loads(verify_part_set(directory).read_bytes())
    data = {path for path in directory.iterdir() if path.suffix == ".zst"}
    digests = {path.name: file_sha256(path) for path in data}
    assert digests == {path.name: file_sha256(path) for path in full.iterdir()}
    assert manifest["compression"] == {"enabled": True, "type": "zstd", "level": level}

    before = {path: path.stat().st_mtime_ns for path in data}
    damaged = directory / "orders.tbl.2.zst"
    for damage in (False, True):
        if damage:
            damaged.write_bytes(b"x" * damaged.stat().st_size)
        generate_part_slice(
            "tpch", 0.01, directory, parse_part_spec("1-2/2"), compression="zstd", compression_level=level
        )
        kept = data - {damaged} if damage else data
        assert {path: path.stat().st_mtime_ns for path in kept} == {path: before[path] for path in kept}
    assert {path.name: file_sha256(path) for path in data} == digests
    verify_part_set(directory)


@pytest.mark.parametrize(
    ("suite", "first", "second"),
    [
        ("amplab", {}, {"compression": "zstd"}),
        ("amplab", {"compression": "zstd"}, {}),
        ("amplab", {"compression": "zstd"}, {"compression": "zstd", "compression_level": 9}),
        ("amplab", {"compression": "zstd"}, {"table_format": "delta", "compression": "zstd"}),
        ("tpch_skew", {}, {"options": {"skew_preset": "heavy"}}),
        ("vector_search", {"options": {"dimensions": 8}}, {}),
        ("tsbs_devops", {"options": {"num_hosts": 3}}, {"options": {"num_hosts": 4}}),
    ],
)
def test_workers_with_different_choices_are_refused_before_writes(
    tmp_path: Path, suite: str, first: dict[str, Any], second: dict[str, Any]
) -> None:
    generate_part_slice(suite, 0.01, tmp_path, parse_part_spec("1/2"), **first)
    before = {path: path.stat().st_mtime_ns for path in tmp_path.rglob("*")}
    with pytest.raises(PartSetError, match="Conflicting part-set identity"):
        generate_part_slice(suite, 0.01, tmp_path, parse_part_spec("2/2"), **second)
    assert {path: path.stat().st_mtime_ns for path in tmp_path.rglob("*")} == before


def test_uncompressed_stamps_are_unchanged_and_altered_codecs_are_refused(part_set: Path) -> None:
    for path in part_stamp_paths(part_set):
        stamp = json.loads(path.read_bytes())
        assert "compression" not in stamp
        stamp["compression"] = {"enabled": True, "type": "gzip", "level": None}
        path.write_text(json.dumps(stamp), encoding="utf-8")
    with pytest.raises(PartSetError, match="uncompressed or with zstd, not gzip"):
        verify_part_set(part_set)


@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
def test_wide_vector_parts_use_the_requested_width_and_row_group_cap(tmp_path: Path, table_format: str) -> None:
    import pyarrow.parquet as pq

    from benchbox.utils.native_datagen import vector_row_group_layout

    pytest.importorskip("deltalake" if table_format == "delta" else "pyiceberg")
    generate_part_slice(
        "vector_search",
        0.01,
        tmp_path,
        parse_part_spec("1-2/2"),
        options={"dimensions": 4096},
        table_format=table_format,
    )
    manifest = json.loads(verify_part_set(tmp_path).read_bytes())
    assert manifest["native_options"] == {"dimensions": 4096}
    files = sorted(tmp_path.glob("vectors/data-*/*.parquet"))
    assert len(files) == 2
    for path in files:
        parquet = pq.ParquetFile(path)
        rows = parquet.metadata.num_rows
        assert rows and len(parquet.read(["embedding"])["embedding"][0].as_py()) == 4096
        vector_row_group_layout(rows, parquet.metadata.num_row_groups, 4096)


@pytest.mark.parametrize("field,value", [("part", 2), ("file", "../escape"), ("range", [0, 2]), ("table", "wrong")])
def test_wrong_assignment_rejected_outside_frozen_cases(tmp_path: Path, field: str, value: Any) -> None:
    generate_part_slice("tpch", 0.01, tmp_path, parse_part_spec("1-3/3"))
    _edit_stamp(tmp_path, "part-1-of-3", lambda stamp: stamp["files"][0].update({field: value}))
    with pytest.raises(PartSetError, match="boundary|unexpected"):
        verify_part_set(tmp_path)
    assert not (tmp_path / MANIFEST_FILENAME).exists()


@pytest.mark.parametrize("payload", [None, [], {"stamp_version": 1}, {"selected_parts": ["x"]}])
def test_malformed_stamp_is_actionable(part_set: Path, payload: Any) -> None:
    part_stamp_paths(part_set)[0].write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(PartSetError, match=r"part-1-of-4.json is unreadable"):
        verify_part_set(part_set)


def test_switch_does_not_seal_an_unverified_candidate(part_set: Path) -> None:
    from benchbox.core.part_replace import replace_part_set
    from benchbox.utils.datagen_manifest import file_sha256

    staged = part_set.with_name("incoming")
    generate_part_slice("tpch", 0.01, staged, parse_part_spec("1-3/3"))
    old_hash = file_sha256(verify_part_set(part_set))
    with pytest.raises(PartSetError, match="--verify-parts"):
        replace_part_set(part_set, staged, expected_manifest_sha256=old_hash, readers_stopped=True)
    assert not (staged / MANIFEST_FILENAME).exists()
    assert file_sha256(part_set / MANIFEST_FILENAME) == old_hash


@pytest.mark.parametrize("action", ["complete", "rollback"])
def test_recovery_checks_real_parts_and_preserves_manifest(
    part_set: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    from benchbox.core import part_replace
    from benchbox.utils.datagen_manifest import file_sha256

    staged = part_set.with_name("incoming")
    generate_part_slice("tpch", 0.01, staged, parse_part_spec("1-3/3"))
    old_hash = file_sha256(verify_part_set(part_set))
    new_hash = file_sha256(verify_part_set(staged))
    rename = part_replace._move

    def interrupt(source: Path, destination: Path) -> None:
        if source == staged:
            raise OSError("offline switch interrupted")
        rename(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(part_replace, "_move", interrupt)
        with pytest.raises(OSError, match="offline switch"):
            part_replace.replace_part_set(part_set, staged, expected_manifest_sha256=old_hash, readers_stopped=True)
    with pytest.raises(PartSetError, match="recover"):
        generate_part_slice("tpch", 0.01, part_set, parse_part_spec("2/4"))
    result = part_replace.recover_part_replace(part_set, action, readers_stopped=True)
    other = result.backup if action == "complete" else staged
    assert other is not None
    require_verified_part_set(part_set)
    require_verified_part_set(other)
    assert file_sha256(verify_part_set(part_set)) == (new_hash if action == "complete" else old_hash)
    assert file_sha256(verify_part_set(other)) == (old_hash if action == "complete" else new_hash)


def test_load_trusts_local_contents_but_verify_parts_hashes_them(
    part_set: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    verify_part_set(part_set)
    victim = part_set / "lineitem.tbl.2"
    raw = victim.read_bytes()
    victim.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    original = Path.open

    def checked(path, *args, **kwargs):
        if ".tbl" in path.name:
            pytest.fail(f"Unexpected data file read: {path}")
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", checked)
        patch.setattr("benchbox.utils.datagen_manifest.file_sha256", lambda p: pytest.fail(f"hashed {p}"))
        assert require_verified_part_set(part_set)
    with pytest.raises(PartSetError, match="content mismatch"):
        verify_part_set(part_set)


@pytest.mark.parametrize("damage", ["truncated", "missing", "symlink"])
def test_load_refuses_a_file_that_is_not_the_recorded_size(part_set: Path, damage: str) -> None:
    verify_part_set(part_set)
    victim = part_set / "lineitem.tbl.2"
    raw = victim.read_bytes()
    victim.unlink()
    if damage == "truncated":
        victim.write_bytes(raw[:-1])
    elif damage == "symlink":
        outside = part_set.parent / "outside.tbl"
        outside.write_bytes(raw)
        victim.symlink_to(outside)
    with pytest.raises(PartSetError, match="lineitem.tbl.2"):
        require_verified_part_set(part_set)


def test_load_accepts_a_copied_verified_set_with_new_file_times(part_set: Path) -> None:
    verify_part_set(part_set)
    copy = part_set.with_name("copied")
    shutil.copytree(part_set, copy, copy_function=shutil.copyfile)
    for path in copy.iterdir():
        os.utime(path, ns=(0, 0))
    require_verified_part_set(copy)


def test_load_judges_the_manifest_the_caller_already_parsed(part_set: Path) -> None:
    manifest = json.loads(verify_part_set(part_set).read_bytes())
    assert verified_part_set_in(part_set, manifest=manifest)
    manifest["tables"].pop("orders")
    with pytest.raises(PartSetError, match="no longer matches"):
        verified_part_set_in(part_set, manifest=manifest)
    with pytest.raises(PartSetError, match="no longer matches"):
        require_verified_part_set(part_set, manifest=manifest)


def test_load_refuses_manifest_without_every_part(part_set: Path) -> None:
    path = verify_part_set(part_set)
    manifest = json.loads(path.read_bytes())
    manifest["tables"].pop("orders")
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(PartSetError, match="no longer matches"):
        require_verified_part_set(part_set)


def test_missing_all_stamps_never_looks_like_a_cache(part_set: Path) -> None:
    verify_part_set(part_set)
    for path in part_stamp_paths(part_set):
        path.unlink()
    with pytest.raises(PartSetError, match="no verified full manifest"):
        require_verified_part_set(part_set)


def test_reject_conflicting_request_before_writing(part_set: Path) -> None:
    before = {p.name: p.stat().st_mtime_ns for p in part_set.iterdir()}
    with pytest.raises(PartSetError, match="Conflicting"):
        generate_part_slice("tpch", 0.01, part_set, parse_part_spec("1/3"))
    assert {p.name: p.stat().st_mtime_ns for p in part_set.iterdir()} == before


def test_rerunning_a_part_replaces_only_its_own_files(part_set: Path) -> None:
    other = part_set / "lineitem.tbl.4"
    kept = other.stat().st_mtime_ns
    (part_set / "lineitem.tbl.3").write_text("stale", encoding="utf-8")
    generate_part_slice("tpch", 0.01, part_set, parse_part_spec("3/4"))
    assert other.stat().st_mtime_ns == kept
    assert (part_set / "lineitem.tbl.3").stat().st_size > len("stale")
    verify_part_set(part_set)


def test_verify_accepts_a_complete_set_and_writes_a_loadable_manifest(part_set: Path) -> None:
    with pytest.raises(PartSetError, match="no verified full manifest"):
        require_verified_part_set(part_set)
    manifest_path = verify_part_set(part_set)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest_path == part_set / MANIFEST_FILENAME
    assert {table: len(data["formats"]["tbl"]) for table, data in manifest["tables"].items()} == {
        "nation": 1,
        "region": 1,
        **dict.fromkeys(("part", "supplier", "partsupp", "customer", "orders", "lineitem"), PARTS),
    }
    assert sum(entry["row_count"] for entry in manifest["tables"]["lineitem"]["formats"]["tbl"]) == 60175
    require_verified_part_set(part_set)


def test_a_changed_stamp_after_verification_requires_verifying_again(part_set: Path) -> None:
    verify_part_set(part_set)
    require_verified_part_set(part_set)
    _edit_stamp(part_set, "part-4-of-4", lambda stamp: stamp["files"].pop())
    with pytest.raises(PartSetError, match="no verified full manifest"):
        require_verified_part_set(part_set)


def test_a_stamp_rewritten_during_verification_is_refused_and_not_trusted(
    part_set: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import benchbox.core.native_parts as native_parts

    original = native_parts._boundary_problems

    def rewrite_during_verify(module: Any, reference: dict[str, Any]) -> list[str]:
        _edit_stamp(part_set, "part-4-of-4", lambda stamp: stamp.update(note="rewritten"))
        return original(module, reference)

    monkeypatch.setattr(native_parts, "_boundary_problems", rewrite_during_verify)
    with pytest.raises(PartSetError, match="part stamps changed while verifying"):
        verify_part_set(part_set)
    assert not (part_set / MANIFEST_FILENAME).exists()
    with pytest.raises(PartSetError, match="no verified full manifest"):
        require_verified_part_set(part_set)


def test_directories_without_part_stamps_are_not_guarded(tmp_path: Path) -> None:
    require_verified_part_set(tmp_path)
    require_verified_part_set(tmp_path / "absent")


def test_verify_rejects_a_missing_part(part_set: Path) -> None:
    next(path for path in part_stamp_paths(part_set) if "part-3-of-4" in path.name).unlink()
    with pytest.raises(PartSetError, match=r"part 3 of 4 is missing"):
        verify_part_set(part_set)
    assert not (part_set / MANIFEST_FILENAME).exists()


def test_verify_rejects_a_missing_data_file(part_set: Path) -> None:
    (part_set / "orders.tbl.2").unlink()
    with pytest.raises(PartSetError, match=r"orders\.tbl\.2 listed by .* is missing"):
        verify_part_set(part_set)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("generator_backend_version", "0.0.1"),
        ("seed", 7),
        ("options", {"dimension_mode": "wide"}),
        ("parts", 8),
    ],
)
def test_verify_rejects_stamps_that_disagree(part_set: Path, field: str, value: Any) -> None:
    _edit_stamp(part_set, "part-3-of-4", lambda stamp: stamp.update({field: value}))
    with pytest.raises(PartSetError, match=f"stamps disagree on {field}"):
        verify_part_set(part_set)


def test_verify_rejects_a_row_sum_mismatch(part_set: Path) -> None:
    def change(stamp: dict[str, Any]) -> None:
        next(entry for entry in stamp["files"] if entry["table"] == "lineitem")["rows"] += 1

    _edit_stamp(part_set, "part-3-of-4", change)
    with pytest.raises(PartSetError, match=r"lineitem parts sum to 60176 rows but the library defines 60175"):
        verify_part_set(part_set)


def test_verify_rejects_a_boundary_case_mismatch(part_set: Path) -> None:
    for path in part_stamp_paths(part_set):
        stamp = json.loads(path.read_text(encoding="utf-8"))
        stamp["boundary_case"] = {"case": "parts/4/0.01", "digest": "0" * 64}
        path.write_text(json.dumps(stamp), encoding="utf-8")
    with pytest.raises(PartSetError, match=r"boundary case parts/4/0\.01 differs"):
        verify_part_set(part_set)


def test_verify_without_stamps_fails(tmp_path: Path) -> None:
    with pytest.raises(PartSetError, match="No datagen part stamps"):
        verify_part_set(tmp_path)


def test_verify_rejects_a_same_size_corrupted_file(part_set: Path) -> None:
    target = part_set / "lineitem.tbl.2"
    data = bytearray(target.read_bytes())
    data[10] = ord("X") if data[10] != ord("X") else ord("Y")
    target.write_bytes(bytes(data))
    with pytest.raises(PartSetError, match=r"content mismatch: .*lineitem\.tbl\.2"):
        verify_part_set(part_set)


def test_verify_rejects_files_swapped_between_parts(part_set: Path) -> None:
    first, second = part_set / "lineitem.tbl.2", part_set / "lineitem.tbl.3"
    first_data, second_data = first.read_bytes(), second.read_bytes()
    first.write_bytes(second_data)
    second.write_bytes(first_data)
    with pytest.raises(
        PartSetError, match=r"content mismatch: .*lineitem\.tbl\.[23]|lineitem\.tbl\.[23] has \d+ bytes"
    ):
        verify_part_set(part_set)


def test_manifest_digests_are_the_stamped_digests(part_set: Path) -> None:
    stamped = {
        entry["file"]: entry["sha256"]
        for path in part_stamp_paths(part_set)
        for entry in json.loads(path.read_text(encoding="utf-8"))["files"]
    }
    manifest = json.loads(verify_part_set(part_set).read_text(encoding="utf-8"))
    recorded = {
        entry["path"]: entry["sha256"] for data in manifest["tables"].values() for entry in data["formats"]["tbl"]
    }
    assert recorded == stamped
