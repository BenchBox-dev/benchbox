from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn
from benchbox.core.tpch.generator import TPCHDataGenerator
from benchbox.utils.datagen_backend import BoundDatagenBackend
from benchbox.utils.datagen_manifest import get_table_files, load_manifest

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _manifest_lineitem_counts(output_dir: Path) -> list[int]:
    payload = json.loads((output_dir / "_datagen_manifest.json").read_text(encoding="utf-8"))
    return [entry["row_count"] for entry in payload["tables"]["lineitem"]["formats"]["tbl"]]


def _write_rows(path: Path, row_count: int) -> None:
    path.write_text("".join(f"row-{index}|\n" for index in range(row_count)), encoding="utf-8")


@pytest.mark.parametrize("output_format", ["delta", "iceberg"])
def test_legacy_manifest_records_organized_table_directory(
    tmp_path: Path, output_format: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if output_format == "delta":
        pytest.importorskip("deltalake")
        recount_method = "deltalake.DeltaTable.to_pyarrow_dataset"
    else:
        pytest.importorskip("pyiceberg")
        pytest.importorskip("sqlalchemy")
        recount_method = "benchbox.utils.iceberg_layout.resolve_iceberg_metadata_file"

    config = DataOrganizationConfig(sort_columns=[SortColumn("r_regionkey")], output_format=output_format)
    generator = TPCHDataGenerator(scale_factor=0.01, output_dir=tmp_path, quiet=True, data_organization=config)
    generator.datagen_binding = BoundDatagenBackend("legacy", None)
    source = tmp_path / "region.tbl"
    source.write_text("4|EUROPE|old\n", encoding="utf-8")
    previous_paths = generator._organize_legacy_tables(tmp_path, {"region": source})

    def reject_recount(*args, **kwargs):
        pytest.fail("Manifest must use the rows handed to the lake writer")

    source.write_text("2|ASIA|test\n1|AFRICA|test\n", encoding="utf-8")
    with monkeypatch.context() as patch_context:
        patch_context.setattr(recount_method, reject_recount)
        paths = generator._organize_legacy_tables(tmp_path, {"region": source})

    manifest = load_manifest(tmp_path / "_datagen_manifest.json")
    (entry,) = get_table_files(manifest, "region", output_format)
    stored = tmp_path / entry["path"]
    assert entry["format"] == output_format
    assert entry["is_directory"] is True
    assert entry["row_count"] == 2
    assert entry["size_bytes"] == sum(path.stat().st_size for path in stored.rglob("*") if path.is_file())
    assert manifest["data_organization"]["format"] == output_format
    assert manifest["data_organization"]["tables"]["region"]["sort"] == [SortColumn("r_regionkey").to_dict()]
    assert generator.manifest_matches_datagen_identity(manifest)
    assert generator._paths_from_manifest(tmp_path, manifest) == paths

    if output_format == "iceberg":
        from pyiceberg.table import StaticTable

        from benchbox.utils.iceberg_layout import resolve_iceberg_metadata_file

        assert paths["region"] != previous_paths["region"]
        assert isinstance(previous := previous_paths["region"], Path)
        previous_metadata = resolve_iceberg_metadata_file(previous)
        current_metadata = resolve_iceberg_metadata_file(stored)
        assert previous_metadata is not None and current_metadata is not None
        assert StaticTable.from_metadata(str(previous_metadata)).scan().count() == 1
        assert StaticTable.from_metadata(str(current_metadata)).scan().count() == 2
        entry["path"] = "region"
        assert not generator.manifest_matches_datagen_identity(manifest)


def test_manifest_records_uneven_rows_for_explicit_shards(tmp_path: Path) -> None:
    generator = TPCHDataGenerator(
        scale_factor=0.01,
        output_dir=tmp_path,
        parallel=2,
        compression_type="none",
        quiet=True,
    )
    shard_paths = [tmp_path / "lineitem.tbl.1", tmp_path / "lineitem.tbl.2"]
    _write_rows(shard_paths[0], 3)
    _write_rows(shard_paths[1], 4)

    generator._write_manifest(tmp_path, {"lineitem": shard_paths})

    assert _manifest_lineitem_counts(tmp_path) == [3, 4]
    payload = json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))
    assert payload["row_counts_source"] == "measured"


@pytest.mark.parametrize("compression_type", ["gzip", "zstd"])
def test_manifest_records_uneven_rows_for_legacy_compressed_shards(tmp_path: Path, compression_type: str) -> None:
    generator = TPCHDataGenerator(
        scale_factor=0.01,
        output_dir=tmp_path,
        parallel=2,
        compression_type=compression_type,
        compress_data=True,
        quiet=True,
    )
    raw_paths = [tmp_path / "lineitem.tbl.1", tmp_path / "lineitem.tbl.2"]
    _write_rows(raw_paths[0], 2)
    _write_rows(raw_paths[1], 5)
    shard_paths = [generator.compress_existing_file(path, remove_original=True) for path in raw_paths]

    generator._write_manifest(tmp_path, {"lineitem": shard_paths[0]})

    assert _manifest_lineitem_counts(tmp_path) == [2, 5]


def test_reused_data_refreshes_stale_manifest_counts(tmp_path: Path) -> None:
    generator = TPCHDataGenerator(
        scale_factor=0.01,
        output_dir=tmp_path,
        parallel=2,
        compression_type="none",
        quiet=True,
    )
    shard_paths = [tmp_path / "lineitem.tbl.1", tmp_path / "lineitem.tbl.2"]
    _write_rows(shard_paths[0], 3)
    _write_rows(shard_paths[1], 4)

    stale_manifest = {
        "version": 2,
        "tables": {"lineitem": {"formats": {"tbl": [{"path": path.name, "row_count": 1} for path in shard_paths]}}},
    }
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(stale_manifest), encoding="utf-8")

    with patch.object(generator, "_find_or_build_dbgen", return_value=Path("/tmp/dbgen")):
        with patch.object(generator.validator, "should_regenerate_data", return_value=(False, None)):
            with patch.object(generator, "_collect_existing_table_files", return_value={"lineitem": shard_paths}):
                result = generator._generate_local(tmp_path)

    assert result == {"lineitem": shard_paths}
    assert _manifest_lineitem_counts(tmp_path) == [3, 4]


def test_reused_measured_manifest_does_not_rescan_files(tmp_path: Path) -> None:
    generator = TPCHDataGenerator(
        scale_factor=0.01,
        output_dir=tmp_path,
        parallel=2,
        compression_type="none",
        quiet=True,
    )
    shard_paths = [tmp_path / "lineitem.tbl.1", tmp_path / "lineitem.tbl.2"]
    _write_rows(shard_paths[0], 3)
    _write_rows(shard_paths[1], 4)
    generator._write_manifest(tmp_path, {"lineitem": shard_paths})

    with patch.object(generator, "_find_or_build_dbgen", return_value=Path("/tmp/dbgen")):
        with patch.object(generator.validator, "should_regenerate_data", return_value=(False, None)):
            with patch.object(generator, "_collect_existing_table_files") as collect_existing:
                with patch.object(generator, "_count_file_rows", side_effect=AssertionError("unexpected rescan")):
                    result = generator._generate_local(tmp_path)

    assert result == {"lineitem": shard_paths}
    collect_existing.assert_not_called()


def test_reused_manifest_preserves_organized_paths_and_compression_metadata(tmp_path: Path) -> None:
    generator = TPCHDataGenerator(
        scale_factor=0.01,
        output_dir=tmp_path,
        compression_type="none",
        quiet=True,
    )
    raw_path = tmp_path / "lineitem.tbl"
    parquet_path = tmp_path / "lineitem.parquet"
    _write_rows(raw_path, 5)
    parquet_path.write_bytes(b"organized output")
    original_compression = {"enabled": True, "type": "zstd", "level": 7}
    stale_manifest = {
        "version": 2,
        "benchmark": "tpch",
        "scale_factor": 0.01,
        "formats": ["parquet", "tbl"],
        "format_preference": ["parquet", "tbl"],
        "compression": original_compression,
        "tables": {
            "lineitem": {
                "formats": {
                    "tbl": [{"path": raw_path.name, "row_count": 1}],
                    "parquet": [{"path": parquet_path.name, "row_count": 5, "metadata": {"sorted": True}}],
                }
            }
        },
    }
    manifest_path = tmp_path / "_datagen_manifest.json"
    manifest_path.write_text(json.dumps(stale_manifest), encoding="utf-8")

    with patch.object(generator, "_find_or_build_dbgen", return_value=Path("/tmp/dbgen")):
        with patch.object(generator.validator, "should_regenerate_data", return_value=(False, None)):
            with patch.object(generator, "_collect_existing_table_files") as collect_existing:
                result = generator._generate_local(tmp_path)

    assert result == {"lineitem": parquet_path}
    collect_existing.assert_not_called()
    refreshed = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert refreshed["compression"] == original_compression
    assert refreshed["formats"] == ["parquet", "tbl"]
    assert refreshed["format_preference"] == ["parquet", "tbl"]
    assert refreshed["row_counts_source"] == "measured"
    assert refreshed["tables"]["lineitem"]["formats"]["tbl"][0]["row_count"] == 5
    assert refreshed["tables"]["lineitem"]["formats"]["parquet"][0]["metadata"] == {"sorted": True}


def test_reused_manifest_preserves_compression_metadata_from_compressed_files(tmp_path: Path) -> None:
    writer = TPCHDataGenerator(
        scale_factor=0.01,
        output_dir=tmp_path,
        compression_type="zstd",
        compress_data=True,
        quiet=True,
    )
    raw_path = tmp_path / "lineitem.tbl"
    _write_rows(raw_path, 6)
    compressed_path = writer.compress_existing_file(raw_path, remove_original=True)

    generator = TPCHDataGenerator(
        scale_factor=0.01,
        output_dir=tmp_path,
        compression_type="none",
        quiet=True,
    )
    original_compression = {"enabled": True, "type": "zstd", "level": 4}
    manifest = {
        "version": 2,
        "benchmark": "tpch",
        "scale_factor": 0.01,
        "formats": ["tbl"],
        "format_preference": ["tbl"],
        "compression": original_compression,
        "tables": {"lineitem": {"formats": {"tbl": [{"path": compressed_path.name, "row_count": 1}]}}},
    }
    manifest_path = tmp_path / "_datagen_manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with patch.object(generator, "_find_or_build_dbgen", return_value=Path("/tmp/dbgen")):
        with patch.object(generator.validator, "should_regenerate_data", return_value=(False, None)):
            result = generator._generate_local(tmp_path)

    assert result == {"lineitem": compressed_path}
    refreshed = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert refreshed["compression"] == original_compression
    assert refreshed["row_counts_source"] == "measured"
    assert refreshed["tables"]["lineitem"]["formats"]["tbl"][0]["row_count"] == 6
