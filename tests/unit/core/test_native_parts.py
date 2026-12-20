from __future__ import annotations

import json
import shutil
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
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME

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


def test_concurrent_part_runs_keep_each_others_files_and_the_full_manifest(tmp_path: Path) -> None:
    directory = tmp_path / "tpch"
    directory.mkdir()
    full_manifest = directory / MANIFEST_FILENAME
    full_manifest.write_text('{"sentinel": true}\n', encoding="utf-8")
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
    assert full_manifest.read_text(encoding="utf-8") == '{"sentinel": true}\n'
    assert len(part_stamp_paths(directory)) == 2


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
    with pytest.raises(PartSetError, match=r"lineitem\.tbl\.2 content mismatch"):
        verify_part_set(part_set)


def test_verify_rejects_files_swapped_between_parts(part_set: Path) -> None:
    first, second = part_set / "lineitem.tbl.2", part_set / "lineitem.tbl.3"
    first_data, second_data = first.read_bytes(), second.read_bytes()
    first.write_bytes(second_data)
    second.write_bytes(first_data)
    with pytest.raises(PartSetError, match=r"lineitem\.tbl\.[23] (content mismatch|has \d+ bytes)"):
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
