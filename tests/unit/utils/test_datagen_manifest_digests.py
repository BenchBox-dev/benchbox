from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from benchbox.core.manifest.io import load_manifest, upgrade_v1_to_v2, write_manifest
from benchbox.utils.datagen_manifest import (
    DataGenerationManifest,
    recorded_sha256,
    stamp_file_digests,
    verify_file_digests,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _written(tmp_path: Path) -> dict:
    (tmp_path / "orders.tbl.gz").write_bytes(b"compressed bytes")
    (tmp_path / "nation.tbl").write_bytes(b"0|ALGERIA|\n")
    manifest = DataGenerationManifest(output_dir=tmp_path, benchmark="tpch", scale_factor=0.01, stamp=False)
    manifest.add_entry("orders", tmp_path / "orders.tbl.gz", row_count=1)
    manifest.add_entry("nation", tmp_path / "nation.tbl", row_count=1)
    return json.loads(manifest.write().read_text(encoding="utf-8"))


def test_write_records_digest_of_on_disk_bytes(tmp_path: Path) -> None:
    data = _written(tmp_path)
    (orders,) = data["tables"]["orders"]["formats"]["tbl"]
    assert orders["sha256"] == _sha(b"compressed bytes")
    verify_file_digests(data, tmp_path)


def test_verification_detects_changed_files_in_selected_tables(tmp_path: Path) -> None:
    data = _written(tmp_path)
    (tmp_path / "orders.tbl.gz").write_bytes(b"compressed bytez")
    verify_file_digests(data, tmp_path, ["nation"])
    with pytest.raises(ValueError, match="changed since generation"):
        verify_file_digests(data, tmp_path, ["orders"])


def test_verification_refuses_unrecorded_missing_and_escaping_files(tmp_path: Path) -> None:
    data = _written(tmp_path)
    (tmp_path / "nation.tbl").unlink()
    with pytest.raises(ValueError, match="regular file"):
        verify_file_digests(data, tmp_path, ["nation"])
    with pytest.raises(ValueError, match="no entries"):
        verify_file_digests(data, tmp_path, ["region"])
    escaping = {"tables": {"t": [{"path": "../outside.tbl", "sha256": _sha(b"")}]}}
    (tmp_path.parent / "outside.tbl").write_bytes(b"")
    with pytest.raises(ValueError, match="regular file"):
        verify_file_digests(escaping, tmp_path)
    with pytest.raises(ValueError, match="no SHA-256"):
        verify_file_digests({"tables": {"t": [{"path": "orders.tbl.gz"}]}}, tmp_path)


def test_entries_owned_by_a_sibling_dataset_are_left_to_its_manifest(tmp_path: Path) -> None:
    source = tmp_path / "tpch_sf001"
    derived = tmp_path / "write_primitives_sf001"
    source.mkdir()
    derived.mkdir()
    (source / "orders.tbl").write_bytes(b"x")
    (derived / "staging.tbl").write_bytes(b"y")
    reused = {"path": "../tpch_sf001/orders.tbl"}
    manifest = {"tables": {"orders": [reused], "staging": [{"path": "staging.tbl"}]}}
    stamp_file_digests(manifest, derived)
    assert "sha256" not in reused
    assert manifest["tables"]["staging"][0]["sha256"] == _sha(b"y")
    with pytest.raises(ValueError, match="no SHA-256"):
        verify_file_digests(manifest, derived, ["orders"])


def test_partitioned_directory_contents_are_digested_and_verified(tmp_path: Path) -> None:
    partition = tmp_path / "store_sales" / "ss_sold_date_sk=1"
    partition.mkdir(parents=True)
    (partition / "part-0.dat").write_bytes(b"x")
    (tmp_path / "item.dat").write_bytes(b"y")
    manifest = {"tables": {"store_sales": [{"path": "store_sales"}], "item": [{"path": "item.dat"}]}}
    stamp_file_digests(manifest, tmp_path)
    (entry,) = manifest["tables"]["store_sales"]
    assert entry["is_directory"] is True
    assert entry["sha256"] == _sha(f"ss_sold_date_sk=1/part-0.dat\0{_sha(b'x')}\n".encode())
    verify_file_digests(manifest, tmp_path)
    for damage in (
        lambda: (partition / "part-0.dat").write_bytes(b"z"),
        lambda: (partition / "part-1.dat").write_bytes(b"x"),
    ):
        damage()
        with pytest.raises(ValueError, match="changed since generation"):
            verify_file_digests(manifest, tmp_path, ["store_sales"])
    (partition / "part-1.dat").unlink()
    (partition / "part-0.dat").write_bytes(b"x")
    verify_file_digests(manifest, tmp_path, ["store_sales"])


def test_unstamped_or_mistyped_directory_entries_fail_verification(tmp_path: Path) -> None:
    (tmp_path / "t").mkdir()
    (tmp_path / "t" / "a.parquet").write_bytes(b"x")
    (tmp_path / "f.tbl").write_bytes(b"y")
    with pytest.raises(ValueError, match="no SHA-256"):
        verify_file_digests({"tables": {"t": [{"path": "t", "is_directory": True}]}}, tmp_path)
    with pytest.raises(ValueError, match="not a directory"):
        verify_file_digests(
            {"tables": {"f": [{"path": "f.tbl", "is_directory": True, "sha256": _sha(b"y")}]}}, tmp_path
        )
    with pytest.raises(ValueError, match="No manifest entries"):
        verify_file_digests({"tables": {"t": {"formats": {"parquet": []}}}}, tmp_path)


def test_verification_refuses_symlinked_files(tmp_path: Path) -> None:
    (tmp_path / "real.tbl").write_bytes(b"x")
    (tmp_path / "t.tbl").symlink_to(tmp_path / "real.tbl")
    with pytest.raises(ValueError, match="regular file"):
        verify_file_digests({"tables": {"t": [{"path": "t.tbl", "sha256": _sha(b"x")}]}}, tmp_path)


@pytest.mark.parametrize(
    "entry",
    [
        {"sha256": "A" * 64},
        {"sha256": "a" * 63},
        {"sha256": 1},
    ],
)
def test_malformed_recorded_digests_are_refused(entry: dict) -> None:
    with pytest.raises(ValueError):
        recorded_sha256({"path": "t.tbl", **entry})


def test_producer_checksums_are_neither_restamped_nor_read_as_file_digests(tmp_path: Path) -> None:
    (tmp_path / "t.tbl").write_bytes(b"x")
    entry = {"path": "t.tbl", "checksum": _sha(b"x")}
    manifest = {"tables": {"t": [entry]}}
    stamp_file_digests(manifest, tmp_path)
    assert entry == {"path": "t.tbl", "checksum": _sha(b"x")}
    with pytest.raises(ValueError, match="no SHA-256"):
        verify_file_digests(manifest, tmp_path)


def test_manifest_io_preserves_digests_through_upgrade_and_rewrite(tmp_path: Path) -> None:
    digest = _sha(b"x")
    source = tmp_path / "v1.json"
    source.write_text(
        json.dumps(
            {
                "benchmark": "tpch",
                "scale_factor": 1,
                "tables": {"t": [{"path": "t.tbl", "size_bytes": 1, "row_count": 1, "sha256": digest}]},
            }
        ),
        encoding="utf-8",
    )
    upgraded = upgrade_v1_to_v2(load_manifest(source))
    target = tmp_path / "v2.json"
    write_manifest(upgraded, target)
    (entry,) = json.loads(target.read_text(encoding="utf-8"))["tables"]["t"]["formats"]["tbl"]
    assert entry["sha256"] == digest
    assert load_manifest(target).tables["t"].formats["tbl"][0].sha256 == digest
