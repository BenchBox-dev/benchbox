from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("benchbox_datagen", reason="benchbox-datagen is not installed")
pytest.importorskip("deltalake")
pytest.importorskip("pyiceberg")

import benchbox_datagen
import pyarrow as pa

from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn
from benchbox.core.tpch.generator import TPCHDataGenerator
from benchbox.utils import native_datagen
from benchbox.utils.datagen_backend import BoundDatagenBackend
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, file_sha256, verify_file_digests
from benchbox.utils.iceberg_layout import resolve_iceberg_metadata_file

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.data_generation,
]

SCALE = 0.01


@pytest.fixture(params=["delta", "iceberg"])
def table_format(request: pytest.FixtureRequest) -> str:
    return request.param


def _generator(output_dir: Path, table_format: str, **config: Any) -> TPCHDataGenerator:
    generator = TPCHDataGenerator(
        scale_factor=SCALE,
        output_dir=output_dir,
        data_organization=DataOrganizationConfig(
            output_format=table_format,
            parts=3,
            table_configs={"orders": [SortColumn("o_orderdate"), SortColumn("o_orderkey")]},
            **config,
        ),
    )
    generator.datagen_binding = BoundDatagenBackend("native", benchbox_datagen.__version__)
    generator.validator.table_expectations.clear()
    return generator


def _manifest(output_dir: Path) -> dict[str, Any]:
    return json.loads((output_dir / MANIFEST_FILENAME).read_text(encoding="utf-8"))


def _live_files(output_dir: Path, table_format: str) -> list[Path]:
    (entry,) = _manifest(output_dir)["tables"]["orders"]["formats"][table_format]
    return [output_dir / entry["path"] / file["path"] for file in entry["metadata"]["files"]]


def _read(root: Path, table_format: str, version: int | None = None) -> pa.Table:
    if table_format == "delta":
        from deltalake import DeltaTable

        return DeltaTable(str(root), version=version).to_pyarrow_table()
    from pyiceberg.table import StaticTable

    table = StaticTable.from_metadata(str(resolve_iceberg_metadata_file(root)))
    return table.scan(snapshot_id=None if version is None else version + 1).to_arrow()


def _keys(table: pa.Table) -> list[int]:
    return sorted(table["o_orderkey"].to_pylist())


def _corrupt(path: Path) -> None:
    raw, stat = bytearray(path.read_bytes()), path.stat()
    raw[len(raw) // 2] ^= 1
    path.write_bytes(raw)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_a_damaged_file_is_replaced_in_a_new_version_and_healthy_files_stay(
    tmp_path: Path, table_format: str, damage: str
) -> None:
    root = _generator(tmp_path, table_format).generate()["orders"]
    expected = _keys(_read(root, table_format))
    first, victim, last = _live_files(tmp_path, table_format)
    healthy = {path: path.stat().st_mtime_ns for path in (first, last)}
    if damage == "missing":
        victim.unlink()
    else:
        _corrupt(victim)
    assert not _generator(tmp_path, table_format).manifest_matches_datagen_identity(_manifest(tmp_path))

    repaired = _generator(tmp_path, table_format)
    assert repaired.generate()["orders"] == root
    live = _live_files(tmp_path, table_format)
    assert [live[0], live[2]] == [first, last] and live[1] != victim
    assert {path: path.stat().st_mtime_ns for path in healthy} == healthy
    (entry,) = _manifest(tmp_path)["tables"]["orders"]["formats"][table_format]
    assert entry["metadata"]["table_version"] == 1
    assert _keys(_read(root, table_format)) == expected
    assert repaired.manifest_matches_datagen_identity(_manifest(tmp_path))
    assert [path.name for path in (tmp_path / "organized" / table_format).iterdir()] == [root.parent.name]


def test_an_interrupted_repair_still_keeps_the_healthy_files(
    tmp_path: Path, table_format: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _generator(tmp_path, table_format).generate()["orders"]
    first, victim, last = _live_files(tmp_path, table_format)
    victim.unlink()

    def stop(*args: Any, **kwargs: Any) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(native_datagen, "_write_open_table", stop)
        with pytest.raises(KeyboardInterrupt):
            _generator(tmp_path, table_format).generate()
    assert _generator(tmp_path, table_format).generate()["orders"] == root
    live = _live_files(tmp_path, table_format)
    assert [live[0], live[2]] == [first, last]


def test_a_retouched_neighbour_does_not_block_a_repair(tmp_path: Path, table_format: str) -> None:
    root = _generator(tmp_path, table_format).generate()["orders"]
    first, victim, last = _live_files(tmp_path, table_format)
    os.utime(last, ns=(1, 1))
    assert _generator(tmp_path, table_format).manifest_matches_datagen_identity(_manifest(tmp_path))
    victim.unlink()
    assert _generator(tmp_path, table_format).generate()["orders"] == root
    live = _live_files(tmp_path, table_format)
    assert live[0] == first and live[1] != victim and live[2] != last
    assert _keys(_read(root, table_format, version=1)) == _keys(_read(root, table_format))


def test_changed_table_metadata_or_layout_starts_a_new_table(tmp_path: Path, table_format: str) -> None:
    root = _generator(tmp_path, table_format).generate()["orders"]
    metadata = next(root.glob("_delta_log/*.json" if table_format == "delta" else "metadata/snap-*.avro"))
    metadata.write_bytes(metadata.read_bytes() + b"\n")
    second = _generator(tmp_path, table_format).generate()["orders"]
    assert second != root
    third = _generator(tmp_path, table_format, compression="snappy").generate()["orders"]
    assert third not in (root, second)
    assert _keys(_read(third, table_format)) == _keys(_read(second, table_format))


def test_a_copied_iceberg_dataset_is_not_read_from_its_old_location(tmp_path: Path) -> None:
    original = tmp_path / "first copy"
    _generator(original, "iceberg").generate()
    assert _generator(original, "iceberg").manifest_matches_datagen_identity(_manifest(original))
    moved = tmp_path / "second copy"
    shutil.copytree(original, moved)
    assert not _generator(moved, "iceberg").manifest_matches_datagen_identity(_manifest(moved))
    root = _generator(moved, "iceberg").generate()["orders"]
    shutil.rmtree(original)
    assert _read(root, "iceberg").num_rows == 15000


def test_generation_does_not_reopen_the_data_files_it_wrote(
    tmp_path: Path, table_format: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def metadata_only(path: Path) -> str:
        assert Path(path).suffix != ".parquet", f"reopened {path}"
        return file_sha256(path)

    with monkeypatch.context() as patch:
        patch.setattr("benchbox.utils.datagen_manifest.file_sha256", metadata_only)
        _generator(tmp_path, table_format).generate()
    manifest = _manifest(tmp_path)
    verify_file_digests(manifest, tmp_path)
    _corrupt(_live_files(tmp_path, table_format)[0])
    with pytest.raises(ValueError, match="changed since generation"):
        verify_file_digests(manifest, tmp_path)
