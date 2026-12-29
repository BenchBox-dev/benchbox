from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchbox.core.benchmark_loader import get_benchmark_instance, get_core_benchmark_class
from benchbox.core.runner.conversion import FormatConversionOrchestrator
from benchbox.core.runner.runner import _ensure_data_generated
from benchbox.core.schemas import BenchmarkConfig
from benchbox.utils import organized_publication
from benchbox.utils.datagen_backend import DatagenBackendError
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, REPLACED_FILES_FILENAME
from benchbox.utils.format_converters import ConversionOptions, DeltaConverter, DuckLakeConverter, ParquetConverter

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def _generate(root: Path, *, force: bool = False):
    wheel = pytest.importorskip("benchbox_datagen")
    config = BenchmarkConfig(
        name="tpch",
        display_name="TPC-H",
        scale_factor=0.01,
        options={"datagen_backend": "native", "datagen_backend_version": wheel.__version__, "force_regenerate": force},
    )
    benchmark = get_benchmark_instance(config, benchmark_class=get_core_benchmark_class("tpch"), output_dir=root)
    assert _ensure_data_generated(benchmark, config)[0]
    return benchmark.get_schema()["orders"]


def _convert(root: Path, schema: dict, target: str) -> None:
    result = FormatConversionOrchestrator().convert_benchmark_tables(
        root / MANIFEST_FILENAME, root, target, {"orders": schema}
    )
    assert result["orders"].row_count == 15000


def test_interrupted_partition_replacement_is_recoverable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "orders.tbl"
    schema = {"columns": [{"name": "id", "type": "INTEGER"}, {"name": "region", "type": "VARCHAR"}]}
    options = ConversionOptions(partition_cols=["region"], output_dir=tmp_path)
    converter = ParquetConverter()
    source.write_bytes(b"1|west|\n2|east|\n")
    converter.convert([source], "orders", schema, options)
    directory = tmp_path / "orders"
    note = directory / "mine.txt"
    note.write_bytes(b"keep")
    source.write_bytes(b"3|west|\n")
    install = organized_publication._install_member

    def interrupt(src, dst, **kwargs):
        linked = install(src, dst, **kwargs)
        if dst.suffix == ".parquet":
            raise KeyboardInterrupt
        return linked

    with monkeypatch.context() as patch:
        patch.setattr(organized_publication, "_install_member", interrupt)
        with pytest.raises(KeyboardInterrupt):
            converter.convert([source], "orders", schema, options)
    result = converter.convert([source], "orders", schema, options)
    assert result.row_count == 1
    assert [p.parent.name for p in directory.rglob("*.parquet")] == ["region=west"]
    assert note.read_bytes() == b"keep"
    member = next(directory.rglob("*.parquet"))
    assert {p for p in directory.rglob("*") if p.is_file()} == {member, note, directory / ".benchbox-parquet.json"}
    assert not list(directory.glob(".benchbox-retiring-*"))
    member.write_bytes(b"x" * member.stat().st_size)
    with pytest.raises(DatagenBackendError, match=member.name):
        converter.convert([source], "orders", schema, options)


@pytest.mark.parametrize("interrupt", [False, True])
def test_failed_ducklake_conversion_allows_regeneration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupt: bool
) -> None:
    duckdb = pytest.importorskip("duckdb")
    schema = _generate(tmp_path)

    write = DuckLakeConverter._write_ducklake_table

    class Offline:
        @staticmethod
        def connect(database):
            return duckdb.connect(database, config={"enable_external_access": False})

    def fail_write(converter, _driver, directory, *args):
        if interrupt:
            (directory / "metadata.ducklake").write_bytes(b"incomplete")
            raise KeyboardInterrupt
        return write(converter, Offline, directory, *args)

    with monkeypatch.context() as patch:
        patch.setattr(DuckLakeConverter, "_write_ducklake_table", fail_write)
        with pytest.raises(KeyboardInterrupt if interrupt else RuntimeError) as exc:
            _convert(tmp_path, schema, "ducklake")
        if not interrupt:
            assert "Failed to load DuckLake extension" in str(exc.value.__cause__)
    assert not (tmp_path / "orders").exists()
    _generate(tmp_path, force=True)
    assert (tmp_path / MANIFEST_FILENAME).is_file()


@pytest.mark.parametrize("changed", [False, True])
def test_retry_recovers_a_receipt_interrupted_before_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: bool
) -> None:
    import os
    from contextlib import ExitStack
    from types import SimpleNamespace

    pytest.importorskip("deltalake")
    schema = _generate(tmp_path)
    _convert(tmp_path, schema, "delta")
    folder = tmp_path / "orders"
    receipt = folder / ".benchbox-delta.json"
    install = organized_publication._install_member

    def interrupt(src, dst, **kwargs):
        if dst.name == receipt.name:
            raise KeyboardInterrupt
        return install(src, dst, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(organized_publication, "_install_member", interrupt)
        with pytest.raises(KeyboardInterrupt):
            _convert(tmp_path, schema, "delta")
    assert not receipt.exists() and list(folder.glob("_delta_log/*.json"))
    saved = next(folder.glob(".benchbox-retiring-*/member"))
    manifest = json.loads((tmp_path / MANIFEST_FILENAME).read_bytes())
    with pytest.raises(DatagenBackendError, match="Interrupted conversion"):
        organized_publication.hold_external_generations(SimpleNamespace(), {"orders": folder})
    with ExitStack() as locks:
        assert organized_publication._lock_generation(locks, folder, exclusive=False)
        with pytest.raises(DatagenBackendError, match="in use"):
            organized_publication.owned_table_paths(tmp_path, manifest)
        with (
            pytest.raises(DatagenBackendError, match="in use"),
            organized_publication.converting_table(folder, "iceberg"),
        ):
            pytest.fail("recovery cannot run with a reader")
        assert saved.is_file() and not receipt.exists()
    if changed:
        info = saved.stat()
        content = b"x" * info.st_size
        saved.write_bytes(content)
        os.utime(saved, ns=(info.st_atime_ns, info.st_mtime_ns))
        with pytest.raises(DatagenBackendError):
            organized_publication.owned_table_paths(tmp_path, manifest)
        assert saved.read_bytes() == content and not receipt.exists()
        return
    owned = organized_publication.owned_table_paths(tmp_path, manifest)
    assert "orders/.benchbox-delta.json" in owned["orders"]
    _convert(tmp_path, schema, "delta")
    assert receipt.is_file() and not list(folder.glob(".benchbox-retiring-*"))


def test_interrupted_stale_move_recovers_before_conversion_and_regeneration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("pyiceberg")
    schema = _generate(tmp_path)
    _convert(tmp_path, schema, "iceberg")
    folder = tmp_path / "orders"
    old = set(folder.rglob("*.parquet"))
    check = organized_publication._matches_moved

    def interrupt(path, stamp):
        if path.name == "member" and stamp[-1] in old_hashes:
            raise KeyboardInterrupt
        return check(path, stamp)

    old_hashes = {organized_publication.file_sha256(path) for path in old}
    with monkeypatch.context() as patch:
        patch.setattr(organized_publication, "_matches_moved", interrupt)
        with pytest.raises(KeyboardInterrupt):
            _convert(tmp_path, schema, "iceberg")
    assert old and list(folder.glob(".benchbox-retiring-*/member"))
    _convert(tmp_path, schema, "iceberg")
    assert not list(folder.glob(".benchbox-retiring-*"))
    assert set(folder.rglob("*.parquet")).isdisjoint(old)
    _generate(tmp_path, force=True)
    assert not folder.exists()


def test_regeneration_preserves_unlisted_file_in_legacy_folder(tmp_path: Path) -> None:
    pytest.importorskip("deltalake")
    schema = _generate(tmp_path)
    note = tmp_path / "orders" / "mine.txt"
    note.parent.mkdir()
    note.write_bytes(b"my contents")
    _convert(tmp_path, schema, "delta")
    path = tmp_path / MANIFEST_FILENAME
    data = json.loads(path.read_bytes())
    entry = data["tables"]["orders"]["formats"]["delta"][0]
    entry.pop("metadata", None)
    (note.parent / ".benchbox-delta.json").unlink(missing_ok=True)
    entry["size_bytes"] = sum(p.stat().st_size for p in note.parent.rglob("*") if p.is_file())
    path.write_text(json.dumps(data), encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(DatagenBackendError, match="Refusing to replace"):
        _generate(tmp_path, force=True)
    assert path.read_bytes() == before
    assert note.exists() and note.read_bytes() == b"my contents"


def test_iceberg_keeps_existing_user_metadata(tmp_path: Path) -> None:
    pytest.importorskip("pyiceberg")
    schema = _generate(tmp_path)
    folder = tmp_path / "orders" / "metadata"
    folder.mkdir(parents=True)
    original = {"version-hint.text": b"8", "v1.metadata.json": b'{"created-by":"user"}'}
    for name, content in original.items():
        (folder / name).write_bytes(content)
    with pytest.raises(DatagenBackendError, match="version-hint.text|v1.metadata.json"):
        _convert(tmp_path, schema, "iceberg")
    assert {name: (folder / name).read_bytes() for name in original} == original


@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
def test_changed_member_is_not_reclaimed_on_format_switch(tmp_path: Path, table_format: str) -> None:
    pytest.importorskip({"delta": "deltalake", "iceberg": "pyiceberg"}[table_format])
    schema = _generate(tmp_path)
    _convert(tmp_path, schema, table_format)
    member = next((tmp_path / "orders").rglob("*.parquet"))
    contents = b"x" * member.stat().st_size
    member.write_bytes(contents)
    with pytest.raises(DatagenBackendError, match=member.name):
        _generate(tmp_path, force=True)
    assert member.read_bytes() == contents


def test_iceberg_does_not_republish_over_changed_pointer(tmp_path: Path) -> None:
    pytest.importorskip("pyiceberg")
    schema = _generate(tmp_path)
    _convert(tmp_path, schema, "iceberg")
    metadata = tmp_path / "orders" / "metadata" / "v1.metadata.json"
    contents = b"x" * metadata.stat().st_size
    metadata.write_bytes(contents)
    with pytest.raises(DatagenBackendError, match="v1.metadata.json"):
        _convert(tmp_path, schema, "iceberg")
    assert metadata.read_bytes() == contents


@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
@pytest.mark.parametrize("rerun", [False, True])
def test_retry_after_interruption_writing_ownership_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, table_format: str, rerun: bool
) -> None:
    pytest.importorskip({"delta": "deltalake", "iceberg": "pyiceberg"}[table_format])
    schema = _generate(tmp_path)
    if rerun:
        _convert(tmp_path, schema, table_format)

    def stop(*_args, **_kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(organized_publication, "publish_json", stop)
        with pytest.raises(KeyboardInterrupt):
            _convert(tmp_path, schema, table_format)
    _convert(tmp_path, schema, table_format)
    assert (tmp_path / "orders").is_dir()
    _generate(tmp_path, force=True)
    assert not (tmp_path / "orders").exists()


def test_retry_after_partial_retirement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("deltalake")
    schema = _generate(tmp_path)
    _convert(tmp_path, schema, "delta")
    unlink = Path.unlink

    def stop(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if tmp_path / "orders" in path.parents:
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", stop)
        with pytest.raises(KeyboardInterrupt):
            _generate(tmp_path, force=True)
    _generate(tmp_path, force=True)
    assert not (tmp_path / "orders").exists()


def test_concurrent_file_is_not_claimed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("deltalake")
    schema = _generate(tmp_path)
    note = tmp_path / "orders" / "mine.txt"
    verify = DeltaConverter._verify_inline_row_count

    def add_note(*args, **kwargs):
        note.parent.mkdir(exist_ok=True)
        note.write_bytes(b"keep")
        return verify(*args, **kwargs)

    monkeypatch.setattr(DeltaConverter, "_verify_inline_row_count", add_note)
    _convert(tmp_path, schema, "delta")
    with pytest.raises(DatagenBackendError, match="mine.txt"):
        _generate(tmp_path, force=True)
    assert note.read_bytes() == b"keep"


def test_retry_after_conversion_failure_preserves_new_user_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("deltalake")
    schema = _generate(tmp_path)

    def stop(*_args, **_kwargs):
        raise ValueError("row count mismatch")

    with monkeypatch.context() as patch:
        patch.setattr(DeltaConverter, "_verify_inline_row_count", stop)
        with pytest.raises(RuntimeError, match="Conversion failed for table orders"):
            _convert(tmp_path, schema, "delta")
    note = tmp_path / "orders" / "added-after-failure.txt"
    note.parent.mkdir(exist_ok=True)
    note.write_bytes(b"my contents")
    (tmp_path / REPLACED_FILES_FILENAME).write_text(json.dumps({"orders": ["orders/**"]}))
    _convert(tmp_path, schema, "delta")
    assert note.read_bytes() == b"my contents"
    with pytest.raises(DatagenBackendError, match="added-after-failure.txt"):
        _generate(tmp_path, force=True)
    assert note.read_bytes() == b"my contents"
