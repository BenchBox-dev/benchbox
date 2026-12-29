from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from benchbox.core.primitives import generator_base
from benchbox.core.write_primitives.generator import WritePrimitivesDataGenerator
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, resolve_table_source

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.mark.parametrize("inventory", ["{", "[]", "{}", '{"tables":{}}', "unreadable"])
def test_broken_manifest_never_authorizes_discovered_orders(tmp_path, monkeypatch, inventory):
    generator = WritePrimitivesDataGenerator(scale_factor=0.01, output_dir=tmp_path, quiet=True)
    orders = tmp_path / "orders.tbl"
    orders.write_bytes(b"1|370|O|0.15|1996-01-02|5-LOW|Clerk#000000951|0|comment|\n" * 15_000)
    generator.generate_bulk_load_files()
    assert generator.check_bulk_load_files_exist()
    (tmp_path / MANIFEST_FILENAME).write_text(inventory, encoding="utf-8")
    if inventory == "unreadable":

        def deny_read(path):
            raise PermissionError(path)

        monkeypatch.setattr("benchbox.utils.datagen_manifest.load_manifest", deny_read)
    assert not generator.check_bulk_load_files_exist()
    with pytest.raises((ValueError, PermissionError, FileNotFoundError)):
        generator.generate_bulk_load_files()


def _write_manifest(root, entries, *, legacy, scale=0.01):
    table = entries if legacy else {"formats": {"tbl": entries}}
    (root / MANIFEST_FILENAME).write_text(
        json.dumps({"benchmark": "tpch", "scale_factor": scale, "tables": {"orders": table}}), encoding="utf-8"
    )


@pytest.mark.parametrize("legacy", [False, True])
def test_bulk_orders_refuse_same_size_substitution(tmp_path: Path, legacy: bool, monkeypatch):
    generator = WritePrimitivesDataGenerator(scale_factor=0.01, output_dir=tmp_path, quiet=True)
    orders = tmp_path / "orders.tbl"
    original = b"1|370|O|0.15|1996-01-02|5-LOW|Clerk#000000951|0|comment|\n" * 15_000
    orders.write_bytes(original)
    entry = {"path": orders.name, "size_bytes": len(original), "row_count": 15_000}
    digest = hashlib.sha256(original).hexdigest()
    hashed_orders = 0
    hash_file = generator_base.file_sha256

    def count_hash(path):
        nonlocal hashed_orders
        if path == orders:
            hashed_orders += 1
        return hash_file(path)

    monkeypatch.setattr(generator_base, "file_sha256", count_hash)
    _write_manifest(tmp_path, [{**entry, "sha256": digest}], legacy=legacy)
    generator.generate_bulk_load_files()
    assert generator.check_bulk_load_files_exist()
    assert hashed_orders == 1

    _write_manifest(tmp_path, [{**entry, "sha256": "0" * 64}], legacy=legacy)
    assert not generator.check_bulk_load_files_exist()
    with pytest.raises(ValueError, match="Orders source changed since generation"):
        generator.generate_bulk_load_files()
    assert hashed_orders == 1

    _write_manifest(tmp_path, [{**entry, "sha256": digest}], legacy=legacy)
    orders.write_bytes(original.replace(b"0.15", b"0.17"))
    assert not generator.check_bulk_load_files_exist()
    with pytest.raises(ValueError, match="Orders source changed since generation"):
        generator.generate_bulk_load_files()
    assert hashed_orders == 2


@pytest.mark.parametrize("legacy", [False, True])
def test_capped_orders_cannot_be_relabelled_as_a_larger_scale(tmp_path: Path, legacy: bool):
    generator = WritePrimitivesDataGenerator(scale_factor=10, output_dir=tmp_path, quiet=True)
    orders = tmp_path / "orders.tbl"
    orders.write_bytes(b"1|370|O|0.15|1996-01-02|5-LOW|Clerk#000000951|0|comment|\n")
    entry = {
        "path": orders.name,
        "size_bytes": orders.stat().st_size,
        "sha256": hashlib.sha256(orders.read_bytes()).hexdigest(),
    }
    _write_manifest(tmp_path, [entry], legacy=legacy, scale=1)
    with pytest.raises(ValueError, match="Expected orders scale factor 10"):
        generator.generate_bulk_load_files()
    assert not generator.check_bulk_load_files_exist()


@pytest.mark.parametrize("legacy", [False, True])
def test_recorded_scale_and_size_must_match_for_reuse_and_regeneration(tmp_path: Path, legacy: bool):
    generator = WritePrimitivesDataGenerator(scale_factor=0.01, output_dir=tmp_path, quiet=True)
    orders = tmp_path / "orders.tbl"
    original = b"1|370|O|0.15|1996-01-02|5-LOW|Clerk#000000951|0|comment|\n" * 15_000
    orders.write_bytes(original)
    entry = {"path": orders.name, "row_count": 15_000, "size_bytes": len(original)}
    _write_manifest(tmp_path, [entry], legacy=legacy)
    generator.generate_bulk_load_files()
    assert generator.check_bulk_load_files_exist()

    _write_manifest(tmp_path, [entry], legacy=legacy, scale=1)
    assert not generator.check_bulk_load_files_exist()
    with pytest.raises(ValueError, match="Expected orders scale factor"):
        generator.generate_bulk_load_files()

    _write_manifest(tmp_path, [entry], legacy=legacy)
    orders.write_bytes(original.replace(b"comment", b"longer comment"))
    assert not generator.check_bulk_load_files_exist()
    with pytest.raises(ValueError, match="Orders source size changed"):
        generator.generate_bulk_load_files()


@pytest.mark.parametrize("fmt", ["delta", "iceberg"])
def test_bulk_orders_reject_multiple_table_directories(tmp_path: Path, fmt: str):
    generator = WritePrimitivesDataGenerator(scale_factor=0.01, output_dir=tmp_path, quiet=True)
    directories = [tmp_path / name for name in ("orders_a", "orders_b")]
    for directory in directories:
        directory.mkdir()
    formats = {fmt: [{"path": directory.name} for directory in directories]}
    manifest = {"scale_factor": 0.01, "tables": {"orders": {"formats": formats}}}
    (tmp_path / MANIFEST_FILENAME).write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match=f"Expected one {fmt} directory for table orders, found 2"):
        generator.generate_bulk_load_files()
    assert not generator.check_bulk_load_files_exist()


def test_legacy_orders_without_digest_select_recorded_shards(tmp_path: Path):
    shards = [tmp_path / f"orders.tbl.{part}" for part in (2, 1)]
    for path in shards:
        path.touch()
    (tmp_path / "orders.tbl").touch()
    _write_manifest(tmp_path, [{"path": path.name, "size_bytes": 0, "row_count": 0} for path in shards], legacy=True)
    assert resolve_table_source(tmp_path, "orders") == ("tbl", shards)
    shards[0].unlink()
    assert resolve_table_source(tmp_path, "orders") is None


@pytest.mark.parametrize(
    ("paths", "message"),
    [
        (["orders.tbl", "./orders.tbl"], "more than once"),
        ([""], "Invalid legacy file path"),
        ([1], "Invalid legacy file path"),
        (["../orders.tbl"], "escapes source directory"),
    ],
)
def test_legacy_orders_reject_invalid_paths(tmp_path: Path, paths, message):
    (tmp_path / "orders.tbl").touch()
    _write_manifest(tmp_path, [{"path": path} for path in paths], legacy=True)
    with pytest.raises(ValueError, match=message):
        resolve_table_source(tmp_path, "orders")
