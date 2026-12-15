import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from benchbox.core.validation.engines import DataValidationEngine
from benchbox.utils.data_validation import BenchmarkDataValidator
from benchbox.utils.datagen_manifest import compute_entry_size, get_table_files
from benchbox.utils.datagen_version import current_datagen_stamp
from benchbox.utils.table_inventory import source_paths, table_inventory

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


def test_validator_builds_manifest_from_scan(tmp_path: Path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    f = data_dir / "sample.tbl"
    f.write_text("1|a\n2|b\n3|c\n")

    v = BenchmarkDataValidator("ssb", scale_factor=0.01)
    res = v.validate_data_directory(data_dir)

    assert res.valid is True
    mp = data_dir / "_datagen_manifest.json"
    assert mp.exists()
    manifest = json.loads(mp.read_text(encoding="utf-8"))
    assert manifest.get("benchmark") == "ssb"
    assert "tables" in manifest and len(manifest["tables"]) >= 1

    res2 = v.validate_data_directory(data_dir)
    assert res2.valid is False
    assert any("stale" in issue for issue in res2.issues)


class TestComputeEntrySize:
    def test_regular_file(self, tmp_path: Path):
        f = tmp_path / "data.parquet"
        f.write_bytes(b"x" * 1234)
        assert compute_entry_size(f) == 1234
        assert compute_entry_size(f) == f.stat().st_size

    def test_directory_with_files(self, tmp_path: Path):
        d = tmp_path / "lineitem"
        d.mkdir()
        (d / "part-0.parquet").write_bytes(b"a" * 100)
        (d / "part-1.parquet").write_bytes(b"b" * 200)
        assert compute_entry_size(d) == 300

    def test_directory_with_nested_subdirectories(self, tmp_path: Path):
        d = tmp_path / "delta_table"
        d.mkdir()
        (d / "data.parquet").write_bytes(b"x" * 500)
        log_dir = d / "_delta_log"
        log_dir.mkdir()
        (log_dir / "00000.json").write_bytes(b"y" * 50)
        assert compute_entry_size(d) == 550

    def test_empty_directory(self, tmp_path: Path):
        d = tmp_path / "empty"
        d.mkdir()
        assert compute_entry_size(d) == 0

    def test_nonexistent_path_raises(self, tmp_path: Path):
        with pytest.raises(FileNotFoundError):
            compute_entry_size(tmp_path / "does_not_exist")


class TestDataValidationDirectoryEntries:
    def _create_directory_manifest(self, data_dir: Path, table_name: str = "lineitem") -> dict:
        table_dir = data_dir / table_name
        table_dir.mkdir(parents=True)
        (table_dir / "part-0.parquet").write_bytes(b"a" * 100)
        (table_dir / "part-1.parquet").write_bytes(b"b" * 200)

        total_size = sum(f.stat().st_size for f in table_dir.rglob("*") if f.is_file())

        manifest = {
            "version": 2,
            "benchmark": "ssb",
            "scale_factor": 0.01,
            **current_datagen_stamp("ssb"),
            "format_preference": ["delta"],
            "tables": {
                table_name: {
                    "formats": {
                        "delta": [
                            {
                                "path": table_name,
                                "size_bytes": total_size,
                                "row_count": 1000,
                            }
                        ]
                    }
                }
            },
        }

        manifest_path = data_dir / "_datagen_manifest.json"
        manifest_path.write_text(json.dumps(manifest))
        return manifest

    def test_directory_entry_validates(self, tmp_path: Path):
        data_dir = tmp_path / "data"
        self._create_directory_manifest(data_dir)

        v = BenchmarkDataValidator("ssb", scale_factor=0.01)
        res = v.validate_data_directory(data_dir)

        assert res.valid is True

    def test_directory_entry_detects_size_change(self, tmp_path: Path):
        data_dir = tmp_path / "data"
        self._create_directory_manifest(data_dir)

        (data_dir / "lineitem" / "extra.parquet").write_bytes(b"c" * 500)

        v = BenchmarkDataValidator("ssb", scale_factor=0.01)
        res = v.validate_data_directory(data_dir)

        assert res.valid is False


@pytest.mark.parametrize("digest_location", ["metadata_map", "metadata_sha256", "legacy_checksum"])
def test_same_size_parquet_replacement_rejected_at_all_boundaries(tmp_path: Path, digest_location: str) -> None:
    path = tmp_path / "sample.parquet"
    path.write_bytes(b"old data")
    raw = tmp_path / "sample.tbl"
    raw.write_bytes(b"sample\n")
    sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
    entry: dict[str, Any] = {"path": path.name, "size_bytes": path.stat().st_size, "row_count": 1}
    if digest_location == "metadata_map":
        entry["metadata"] = {"parquet_sha256": {".": sha256}}
    elif digest_location == "metadata_sha256":
        entry["metadata"] = {"sha256": sha256}
    else:
        entry["checksum"] = sha256
    manifest = {
        "benchmark": "inventory_benchmark",
        "scale_factor": 1.0,
        **current_datagen_stamp("inventory_benchmark"),
        "format_preference": ["TBL", "PARQUET"],
        "tables": {
            "sample": {
                "formats": {
                    "tbl": [{"path": raw.name, "size_bytes": raw.stat().st_size, "row_count": 1}],
                    "PARQUET": [entry],
                }
            }
            if digest_location != "legacy_checksum"
            else [entry],
        },
    }
    manifest_path = tmp_path / "_datagen_manifest.json"
    encoded = json.dumps(manifest)
    manifest_path.write_text(encoded)
    validator = BenchmarkDataValidator("inventory_benchmark")

    assert table_inventory(tmp_path, manifest, "sample", requested="parquet").value == path
    assert validator.validate_data_directory(tmp_path).valid
    assert DataValidationEngine().validate_generated_data(manifest_path).is_valid

    path.write_bytes(b"new data")
    with pytest.raises(ValueError, match="checksum mismatch|content differs"):
        table_inventory(tmp_path, manifest, "sample", requested="parquet")
    reuse = validator.validate_data_directory(tmp_path)
    assert not reuse.valid
    assert any(path.name in issue for issue in reuse.issues)
    generated = DataValidationEngine().validate_generated_data(manifest_path)
    assert not generated.is_valid
    assert any(path.name in error for error in generated.errors)
    assert manifest_path.read_text(encoding="utf-8") == encoded


@pytest.mark.parametrize("receipt_only", [False, True])
@pytest.mark.parametrize("replacement", ["bytes", "partition"])
def test_partition_inventory_rejects_same_size_replacement(
    tmp_path: Path, receipt_only: bool, replacement: str
) -> None:
    directory = tmp_path / "sample"
    shard = directory / "key=1" / "part.parquet"
    shard.parent.mkdir(parents=True)
    shard.write_bytes(b"old data")
    checksums = {"key=1/part.parquet": hashlib.sha256(shard.read_bytes()).hexdigest()}
    if receipt_only:
        (directory / "_benchbox_parquet_checksums.json").write_text(json.dumps(checksums))
    entry = {
        "path": directory.name,
        "is_directory": True,
        "size_bytes": compute_entry_size(directory),
        "row_count": 1,
        "metadata": {} if receipt_only else {"parquet_sha256": checksums},
    }
    manifest = {
        "benchmark": "inventory_benchmark",
        "scale_factor": 1.0,
        **current_datagen_stamp("inventory_benchmark"),
        "tables": {"sample": {"formats": {"parquet": [entry]}}},
    }
    path = tmp_path / "_datagen_manifest.json"
    path.write_text(json.dumps(manifest))
    validator = BenchmarkDataValidator("inventory_benchmark")
    assert table_inventory(tmp_path, manifest, "sample", allow_directories=True).value == directory
    assert DataValidationEngine().validate_generated_data(path, manifest=manifest).is_valid
    assert validator.validate_data_directory(tmp_path).valid

    if replacement == "bytes":
        shard.write_bytes(b"new data")
    else:
        shard.rename(shard.with_name("different.parquet"))
    with pytest.raises(ValueError, match="checksum mismatch|inventory differs"):
        table_inventory(tmp_path, manifest, "sample", allow_directories=True)
    assert not DataValidationEngine().validate_generated_data(path, manifest=manifest).is_valid
    assert not validator.validate_data_directory(tmp_path).valid


def test_format_selection_normalizes_keys_and_preferences(tmp_path: Path) -> None:
    path = tmp_path / "sample.parquet"
    path.touch()
    parquet = {"path": path.name, "size_bytes": 0}
    csv = {"path": "sample.csv", "size_bytes": 0}
    manifest = {
        "format_preference": ["PaRqUeT", "CsV"],
        "tables": {"sample": {"formats": {"CSV": [csv], "PARQUET": [parquet]}}},
    }

    assert get_table_files(manifest, "sample") == [parquet]
    assert get_table_files(manifest, "sample", "cSv") == [csv]
    selected = table_inventory(tmp_path, manifest, "sample", supported={"PARQUET", "CSV"})
    assert selected.format == "parquet"
    assert selected.value == path


def test_format_alias_collision_fails_at_selection_and_validation(tmp_path: Path) -> None:
    path = tmp_path / "sample.parquet"
    path.write_bytes(b"sample\n")
    entry = {"path": path.name, "size_bytes": 7, "row_count": 1}
    manifest = {
        "benchmark": "inventory_benchmark",
        "scale_factor": 1.0,
        **current_datagen_stamp("inventory_benchmark"),
        "tables": {"sample": {"formats": {"parquet": [entry], "PARQUET": [entry]}}},
    }
    manifest_path = tmp_path / "_datagen_manifest.json"
    manifest_path.write_text(json.dumps(manifest))

    with pytest.raises(ValueError, match="Ambiguous manifest format"):
        table_inventory(tmp_path, manifest, "sample")
    with pytest.raises(ValueError, match="Ambiguous manifest format"):
        get_table_files(manifest, "sample", "parquet")
    assert not DataValidationEngine().validate_generated_data(manifest_path).is_valid
    assert not BenchmarkDataValidator("inventory_benchmark").validate_data_directory(tmp_path).valid


def test_legacy_directory_entry_preserves_explicit_delta_format(tmp_path: Path) -> None:
    directory = tmp_path / "sample"
    directory.mkdir()
    entry = {"path": directory.name, "size_bytes": 0, "is_directory": True, "format": "DELTA"}
    manifest = {"tables": {"sample": [entry]}}

    selected = table_inventory(tmp_path, manifest, "sample", requested="DELTA", allow_directories=True)
    assert selected.format == "delta"
    assert selected.value == directory
    assert get_table_files(manifest, "sample", "delta") == [entry]

    manifest["tables"]["sample"].append({"path": "sample.parquet"})
    with pytest.raises(ValueError, match="incompatible formats"):
        table_inventory(tmp_path, manifest, "sample", allow_directories=True)


@pytest.mark.parametrize("entry_kind", ["child_file", "hardlink_directory"])
def test_overlapping_parquet_shards_fail_at_selection_and_validation(tmp_path: Path, entry_kind: str) -> None:
    shard = tmp_path / "sample" / "key=0" / "part.parquet"
    shard.parent.mkdir(parents=True)
    shard.write_bytes(b"sample\n")
    first = tmp_path / "sample"
    if entry_kind == "hardlink_directory":
        second = tmp_path / "alias"
        second.mkdir()
        (second / "part.parquet").hardlink_to(shard)
    else:
        second = shard
    entries = [
        {"path": path.relative_to(tmp_path).as_posix(), "is_directory": path.is_dir(), "size_bytes": 7, "row_count": 1}
        for path in (first, second)
    ]
    manifest = {
        "benchmark": "inventory_benchmark",
        "scale_factor": 1.0,
        **current_datagen_stamp("inventory_benchmark"),
        "tables": {"sample": {"formats": {"parquet": entries}}},
    }
    manifest_path = tmp_path / "_datagen_manifest.json"
    manifest_path.write_text(json.dumps(manifest))

    with pytest.raises(ValueError, match="duplicate source file"):
        source_paths([first, second], check_files=False)
    with pytest.raises(ValueError, match="duplicate source file"):
        table_inventory(tmp_path, manifest, "sample", allow_directories=True)
    generated = DataValidationEngine().validate_generated_data(manifest_path)
    assert any("duplicate source file" in error for error in generated.errors)
    reuse = BenchmarkDataValidator("inventory_benchmark").validate_data_directory(tmp_path)
    assert not reuse.valid
    assert any("duplicate source file" in issue for issue in reuse.issues)


def test_scan_does_not_replace_a_committed_manifest(tmp_path: Path) -> None:
    (tmp_path / "sample.tbl").write_text("1|a\n")
    path = tmp_path / "_datagen_manifest.json"
    committed = json.dumps({"benchmark": "other", "scale_factor": 1.0, "tables": {}})
    path.write_text(committed)

    assert not BenchmarkDataValidator("ssb", scale_factor=0.01).validate_data_directory(tmp_path).valid
    assert path.read_text(encoding="utf-8") == committed


def test_invalid_scan_does_not_publish(tmp_path: Path) -> None:
    (tmp_path / "sample.tbl").touch()

    assert not BenchmarkDataValidator("ssb", scale_factor=0.01).validate_data_directory(tmp_path).valid
    assert not (tmp_path / "_datagen_manifest.json").exists()


def test_valid_scan_can_run_without_publishing(tmp_path: Path) -> None:
    (tmp_path / "sample.tbl").write_text("1|a\n")

    regenerate, result = BenchmarkDataValidator("ssb", scale_factor=0.01).should_regenerate_data(
        tmp_path, write_scan_manifest=False
    )
    assert not regenerate
    assert result.valid
    assert not (tmp_path / "_datagen_manifest.json").exists()
