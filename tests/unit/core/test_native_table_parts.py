from __future__ import annotations

import json
import os
import shutil
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from threading import Event
from typing import Any

import pytest

pytest.importorskip("benchbox_datagen", reason="benchbox-datagen is not installed")
pytest.importorskip("deltalake")
pytest.importorskip("pyiceberg")

import benchbox_datagen
import pyarrow as pa

from benchbox.core import native_table_parts
from benchbox.core.native_parts import (
    PartSetError,
    PartUsageError,
    generate_part_slice,
    parse_part_spec,
    part_stamp_paths,
    require_verified_part_set,
    verify_part_set,
)
from benchbox.core.native_table_parts import TABLE_COMMITS_FILENAME
from benchbox.core.part_replace import replace_part_set
from benchbox.core.runner.conversion import FormatConversionOrchestrator
from benchbox.utils.datagen_backend import DatagenBackendError
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, file_sha256
from benchbox.utils.iceberg_layout import resolve_iceberg_metadata_file

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.data_generation,
]

SCALE = 0.001
PARTS = 3


@pytest.fixture(params=["delta", "iceberg"])
def table_format(request: pytest.FixtureRequest) -> str:
    return request.param


def _generate(directory: Path, spec: str, table_format: str, **kwargs: Any) -> Path:
    return generate_part_slice("tpch", SCALE, directory, parse_part_spec(spec), table_format=table_format, **kwargs)


def _build(directory: Path, table_format: str) -> Path:
    for spec in ("2/3", "3/3", "1/3"):
        _generate(directory, spec, table_format)
    return directory


def _read(directory: Path, table: str, table_format: str, version: int | None = None) -> pa.Table:
    if table_format == "delta":
        from deltalake import DeltaTable

        return pa.table(DeltaTable(directory / table, version=version).to_pyarrow_table())
    from pyiceberg.table import StaticTable

    metadata = resolve_iceberg_metadata_file(directory / table)
    if version is not None:
        metadata = directory / table / "metadata" / f"v{version + 1}.metadata.json"
    return StaticTable.from_metadata(str(metadata)).scan().to_arrow()


def _rows(table: pa.Table) -> Counter[tuple[Any, ...]]:
    return Counter(tuple(row[name] for name in sorted(row)) for row in table.to_pylist())


def _source(table: str) -> Counter[tuple[Any, ...]]:
    return _rows(pa.RecordBatchReader.from_stream(benchbox_datagen.generate_table("tpch", table, SCALE)).read_all())


def _files(directory: Path, table: str) -> list[Path]:
    entries = [e for p in part_stamp_paths(directory) for e in json.loads(p.read_text(encoding="utf-8"))["files"]]
    return [directory / e["file"] for e in sorted(entries, key=lambda e: e["part"]) if e["table"] == table]


def _versions(directory: Path) -> dict[str, int]:
    return {
        table: commit["version"]
        for table, commit in json.loads((directory / TABLE_COMMITS_FILENAME).read_text(encoding="utf-8")).items()
    }


def _mtimes(directory: Path) -> dict[Path, int]:
    return {path: path.stat().st_mtime_ns for path in directory.rglob("*") if path.is_file()}


def test_workers_never_commit_and_the_verified_set_reads_back_exactly(tmp_path: Path, table_format: str) -> None:
    directory = _build(tmp_path / "tpch", table_format)
    assert not list(directory.rglob("_delta_log")) and not list(directory.rglob("metadata"))
    with pytest.raises(PartSetError, match="verify-parts"):
        require_verified_part_set(directory)
    manifest = json.loads(verify_part_set(directory).read_text(encoding="utf-8"))
    require_verified_part_set(directory)
    assert len(_files(directory, "lineitem")) == PARTS and len(_files(directory, "nation")) == 1
    assert set(manifest["tables"]) == set(benchbox_datagen.table_names("tpch"))
    for table, recorded in manifest["tables"].items():
        (entry,) = recorded["formats"][table_format]
        actual = _read(directory, table, table_format)
        assert entry["path"] == table and entry["row_count"] == actual.num_rows
        assert _rows(actual) == _source(table)


def test_verify_digests_checks_table_parts_without_republishing(tmp_path: Path, table_format: str) -> None:
    from click.testing import CliRunner

    from benchbox.cli.app import cli

    directory = _build(tmp_path / "tpch", table_format)
    verify_part_set(directory)
    part = _files(directory, "orders")[0]
    os.utime(part, ns=(1, 1))
    before = _mtimes(directory)
    command = ["datagen", "--verify-digests", str(directory)]
    result = CliRunner().invoke(cli, command)
    assert result.exit_code == 0, result.output
    assert _mtimes(directory) == before
    part.write_bytes(b"x" * part.stat().st_size)
    result = CliRunner().invoke(cli, command)
    assert result.exit_code != 0 and part.name in result.output


def test_table_part_load_trusts_sizes_but_not_missing_receipts(
    tmp_path: Path, table_format: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = _build(tmp_path / "tpch", table_format)
    verify_part_set(directory)
    part = _files(directory, "orders")[0]
    os.utime(part, ns=(1, 1))
    original = Path.open

    def checked(path, *args, **kwargs):
        if path.suffix == ".parquet":
            pytest.fail(f"Unexpected data file read: {path}")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", checked)
    monkeypatch.setattr("benchbox.utils.organized_publication.file_sha256", lambda p: pytest.fail(f"hashed {p}"))
    assert require_verified_part_set(directory)
    (part.parent / ".receipt-sha256").unlink()
    with pytest.raises(PartSetError, match="write receipt"):
        require_verified_part_set(directory)


def test_a_verified_set_is_left_alone_when_nothing_changed(tmp_path: Path, table_format: str) -> None:
    directory = _build(tmp_path / "tpch", table_format)
    verify_part_set(directory)
    before = _mtimes(directory)
    _generate(directory, "1-3/3", table_format)
    verify_part_set(directory)
    assert _mtimes(directory) == before
    assert set(_versions(directory).values()) == {0}


def test_a_part_set_refuses_conversion_to_another_table_format(tmp_path: Path, table_format: str) -> None:
    directory = _build(tmp_path / "tpch", table_format)
    manifest = verify_part_set(directory)
    other = "delta" if table_format == "iceberg" else "iceberg"
    with pytest.raises(DatagenBackendError, match=f"holds {table_format} tables"):
        FormatConversionOrchestrator().convert_benchmark_tables(manifest, directory, other, {})


@pytest.mark.parametrize("sidecar", [".benchbox-owner", ".receipt-sha256"])
def test_rerunning_a_part_replaces_a_receipt_the_library_would_reject(
    tmp_path: Path, table_format: str, sidecar: str
) -> None:
    directory = _build(tmp_path / "tpch", table_format)
    staged = _files(directory, "nation")[0]
    if sidecar == ".benchbox-owner":
        other = _files(_build(tmp_path / "other", table_format), "nation")[0]
        shutil.copy2(other.parents[1] / sidecar, staged.parents[1] / sidecar)
    else:
        (staged.parent / sidecar).unlink()
    _generate(directory, "1-3/3", table_format)
    verify_part_set(directory)
    assert _rows(_read(directory, "nation", table_format)) == _source("nation")


@pytest.mark.parametrize("damage", ["missing", "corrupt", "touched"])
def test_repair_replaces_only_the_damaged_part_and_keeps_history(
    tmp_path: Path, table_format: str, damage: str
) -> None:
    directory = _build(tmp_path / "tpch", table_format)
    verify_part_set(directory)
    victim = _files(directory, "orders")[1]
    raw, stat = victim.read_bytes(), victim.stat()
    if damage == "missing":
        victim.unlink()
    elif damage == "corrupt":
        victim.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
        os.utime(victim, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    else:
        os.utime(victim, ns=(stat.st_atime_ns, stat.st_mtime_ns - 10**10))
    if damage == "missing":
        with pytest.raises(PartSetError):
            require_verified_part_set(directory)
    else:
        require_verified_part_set(directory)
    with pytest.raises(PartSetError, match="failed verification"):
        verify_part_set(directory)
    healthy = {p: t for p, t in _mtimes(directory).items() if p.suffix == ".parquet" and p != victim}
    _generate(directory, "2/3", table_format)
    with pytest.raises(PartSetError):
        require_verified_part_set(directory)
    verify_part_set(directory)
    require_verified_part_set(directory)
    assert {path: path.stat().st_mtime_ns for path in healthy} == healthy
    assert _versions(directory) == {table: int(table == "orders") for table in _versions(directory)}
    assert _rows(_read(directory, "orders", table_format)) == _source("orders")
    if damage == "touched":
        assert _rows(_read(directory, "orders", table_format, version=0)) == _source("orders")


@pytest.mark.parametrize("stop", ["before_commit", "after_commit", "before_manifest"])
def test_an_interrupted_finalizer_resumes_without_a_second_version(
    tmp_path: Path, table_format: str, stop: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = _build(tmp_path / "tpch", table_format)
    commit = native_table_parts._commit

    def interrupted(output_dir: Path, table: str, request: Any) -> None:
        if table == "orders" and stop == "before_commit":
            raise KeyboardInterrupt
        commit(output_dir, table, request)
        if table == "orders" and stop == "after_commit":
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(native_table_parts, "_commit", interrupted)
        if stop == "before_manifest":
            patch.setattr("benchbox.core.native_parts._manifest_document", lambda *a: (_ for _ in ()).throw(OSError))
        with pytest.raises((KeyboardInterrupt, OSError)):
            verify_part_set(directory)
    assert not (directory / MANIFEST_FILENAME).exists()
    verify_part_set(directory)
    require_verified_part_set(directory)
    assert set(_versions(directory).values()) == {0}
    assert _rows(_read(directory, "orders", table_format)) == _source("orders")


def test_repair_after_an_interrupted_first_commit_still_publishes(
    tmp_path: Path, table_format: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = _build(tmp_path / "tpch", table_format)
    with monkeypatch.context() as patch:
        patch.setattr(native_table_parts, "_commit", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            verify_part_set(directory)
    first = next(iter(json.loads((directory / TABLE_COMMITS_FILENAME).read_text(encoding="utf-8"))))
    path = _files(directory, first)[0]
    os.utime(path, ns=(1, 1))
    _generate(directory, "1/3", table_format)
    verify_part_set(directory)
    assert _rows(_read(directory, first, table_format)) == _source(first)


def test_two_repairs_with_an_interrupted_commit_between_them_replace_both_parts(
    tmp_path: Path, table_format: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = _build(tmp_path / "tpch", table_format)
    verify_part_set(directory)
    _files(directory, "orders")[0].unlink()
    _generate(directory, "1/3", table_format)
    with monkeypatch.context() as patch:
        patch.setattr(native_table_parts, "_commit", lambda *_: (_ for _ in ()).throw(KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            verify_part_set(directory)
    _files(directory, "orders")[2].unlink()
    _generate(directory, "3/3", table_format)
    verify_part_set(directory)
    require_verified_part_set(directory)
    assert _rows(_read(directory, "orders", table_format)) == _source("orders")


def test_concurrent_duplicate_workers_agree_on_one_file_per_part(tmp_path: Path, table_format: str) -> None:
    directory = tmp_path / "tpch"
    with ThreadPoolExecutor(3) as pool:
        for job in [pool.submit(_generate, directory, spec, table_format) for spec in ("1-2/3", "2-3/3", "2/3")]:
            job.result()
    verify_part_set(directory)
    assert _rows(_read(directory, "lineitem", table_format)) == _source("lineitem")


def test_concurrent_finalizers_publish_each_table_once(
    tmp_path: Path, table_format: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = _build(tmp_path / "tpch", table_format)
    commit = native_table_parts._commit
    publishing, resume = Event(), Event()

    def held(*args: Any) -> None:
        publishing.set()
        assert resume.wait(60)
        commit(*args)

    monkeypatch.setattr(native_table_parts, "_commit", held)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(verify_part_set, directory)
        assert publishing.wait(60)
        second = pool.submit(verify_part_set, directory)
        wait([second], timeout=10)
        resume.set()
        first.result()
        failure = second.exception()
    if failure is not None:
        assert isinstance(failure, DatagenBackendError)
        assert str(failure) == f"Part publication in progress: {directory}"
        verify_part_set(directory)
    require_verified_part_set(directory)
    tables = benchbox_datagen.table_names("tpch")
    assert _versions(directory) == dict.fromkeys(tables, 0)
    log = "_delta_log/*.json" if table_format == "delta" else "metadata/v*.metadata.json"
    for table in tables:
        assert len(list((directory / table).glob(log))) == 1, table
        assert _rows(_read(directory, table, table_format)) == _source(table)


def test_part_bytes_do_not_depend_on_which_worker_wrote_them(tmp_path: Path, table_format: str) -> None:
    digests = []
    for name, specs in (("one", ["1-3/3"]), ("many", ["3/3", "1/3", "2/3"])):
        for spec in specs:
            _generate(tmp_path / name, spec, table_format)
        entries = [
            entry
            for stamp in part_stamp_paths(tmp_path / name)
            for entry in json.loads(stamp.read_text(encoding="utf-8"))["files"]
        ]
        digests.append(sorted((e["table"], e["part"], e["rows"], e["bytes"], e["sha256"]) for e in entries))
    assert digests[0] == digests[1]


def test_publication_never_opens_the_data_files(
    tmp_path: Path, table_format: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.name == "nt" or os.geteuid() == 0:
        pytest.skip("requires enforced file permissions")
    directory = _build(tmp_path / "tpch", table_format)
    data = list(directory.rglob("*.parquet"))
    commit = native_table_parts.commit_part_tables

    def unreadable(*args: Any) -> None:
        for path in data:
            path.chmod(0)
        try:
            commit(*args)
        finally:
            for path in data:
                path.chmod(0o600)

    monkeypatch.setattr("benchbox.core.native_parts.commit_part_tables", unreadable)
    verify_part_set(directory)
    require_verified_part_set(directory)


def test_metadata_changed_outside_benchbox_is_not_loaded(tmp_path: Path, table_format: str) -> None:
    directory = _build(tmp_path / "tpch", table_format)
    verify_part_set(directory)
    pattern = "*.json" if table_format == "delta" else "*.metadata.json"
    metadata = next((directory / "orders").glob(f"{'_delta_log' if table_format == 'delta' else 'metadata'}/{pattern}"))
    metadata.write_bytes(metadata.read_bytes() + b"\n")
    with pytest.raises(PartSetError):
        require_verified_part_set(directory)
    with pytest.raises(PartSetError, match="orders"):
        verify_part_set(directory)


def test_a_copied_iceberg_set_is_not_loaded_from_the_original(tmp_path: Path) -> None:
    original = _build(tmp_path / "original", "iceberg")
    verify_part_set(original)
    copy = tmp_path / "copy"
    shutil.copytree(original, copy, copy_function=shutil.copy2)
    require_verified_part_set(original)
    with pytest.raises(PartSetError, match="moved or copied"):
        require_verified_part_set(copy)


def test_damage_inside_a_half_finished_publication_is_reported_clearly(tmp_path: Path, table_format: str) -> None:
    _build(tmp_path, table_format)
    verify_part_set(tmp_path)
    log = "_delta_log/00000000000000000000.json" if table_format == "delta" else "metadata/v1.metadata.json"
    (tmp_path / "orders" / log).unlink()
    damaged = _files(tmp_path, "orders")[0]
    damaged.unlink()
    for spec in ("1/3", "2/3", "3/3"):
        _generate(tmp_path, spec, table_format)
    with pytest.raises(PartSetError, match="interrupted.*fresh directory"):
        verify_part_set(tmp_path)


def test_foreign_table_directory_and_mixed_requests_are_refused(tmp_path: Path, table_format: str) -> None:
    foreign = tmp_path / "foreign" / "orders" / "mine.parquet"
    foreign.parent.mkdir(parents=True)
    foreign.write_bytes(b"mine")
    with pytest.raises(PartSetError):
        _generate(tmp_path / "foreign", "1/3", table_format)
    assert list(foreign.parent.iterdir()) == [foreign] and foreign.read_bytes() == b"mine"

    directory = tmp_path / "tpch"
    _generate(directory, "1/3", table_format)
    before = _mtimes(directory)
    other = "iceberg" if table_format == "delta" else "delta"
    for request in ({"table_format": other}, {"table_format": table_format, "compression": "snappy"}, {}):
        with pytest.raises(PartSetError, match="Conflicting"):
            generate_part_slice("tpch", SCALE, directory, parse_part_spec("2/3"), **request)
    with pytest.raises(PartSetError, match="Conflicting"):
        _generate(directory, "2/4", table_format)
    assert _mtimes(directory) == before


def test_a_part_set_begun_with_snappy_needs_snappy_named_to_continue(tmp_path: Path) -> None:
    import pyarrow.parquet as pq

    directory = tmp_path / "tpch"
    _generate(directory, "1/3", "delta", compression="snappy")
    with pytest.raises(PartSetError, match="Conflicting"):
        generate_part_slice("tpch", SCALE, directory, parse_part_spec("2/3"), table_format="delta")

    _generate(directory, "2/3", "delta", compression="snappy")

    codecs = {pq.read_metadata(p).row_group(0).column(0).compression for p in directory.rglob("part-*.parquet")}
    assert codecs == {"SNAPPY"}


def test_an_escaping_or_reassigned_stamp_is_refused(tmp_path: Path, table_format: str) -> None:
    directory = _build(tmp_path / "tpch", table_format)
    stamp = part_stamp_paths(directory)[1]
    original = stamp.read_text(encoding="utf-8")
    victim = _files(directory, "orders")[0].relative_to(directory).as_posix()
    for path in ("../escape/part-00000002.parquet", victim, "lineitem/orders.parquet"):
        record = json.loads(original)
        next(e for e in record["files"] if e["table"] == "orders")["file"] = path
        stamp.write_text(json.dumps(record), encoding="utf-8")
        with pytest.raises(PartSetError, match="owner"):
            verify_part_set(directory)
    assert not (directory / TABLE_COMMITS_FILENAME).exists()


def test_published_tables_cannot_be_moved_by_an_offline_switch(tmp_path: Path, table_format: str) -> None:
    current = _build(tmp_path / "current", table_format)
    verify_part_set(current)
    replacement = _build(tmp_path / "replacement", table_format)
    verify_part_set(replacement)
    before = _mtimes(tmp_path)
    with pytest.raises(PartSetError, match="cannot be moved"):
        replace_part_set(
            current,
            replacement,
            expected_manifest_sha256=file_sha256(current / MANIFEST_FILENAME),
            readers_stopped=True,
        )
    assert {path: before[path] for path in before if path.exists()} == {
        p: t for p, t in _mtimes(tmp_path).items() if p in before
    }
    require_verified_part_set(current)


@pytest.mark.parametrize("codec", ["zstd", "none"])
def test_codec_reaches_every_file(tmp_path: Path, table_format: str, codec: str) -> None:
    import pyarrow.parquet as pq

    directory = tmp_path / "tpch"
    _generate(directory, "1-2/2", table_format, compression=codec)
    verify_part_set(directory)
    codecs = {pq.read_metadata(path).row_group(0).column(0).compression for path in directory.rglob("*.parquet")}
    assert codecs == {"ZSTD" if codec == "zstd" else "UNCOMPRESSED"}


@pytest.mark.parametrize(
    ("name", "kwargs", "message"),
    [
        ("tpch", {"table_format": "vortex"}, "delta or iceberg"),
        ("tpch", {"table_format": "delta", "compression": "lz77"}, "codec"),
        ("tpch", {"table_format": "delta", "requested_backend": "legacy"}, "native"),
        ("coffeeshop", {"table_format": "delta"}, "order_time"),
        ("amplab", {"table_format": "iceberg", "seed": 7}, "not seeded"),
    ],
)
def test_unsupported_requests_leave_no_files(tmp_path: Path, name: str, kwargs: dict[str, Any], message: str) -> None:
    directory = tmp_path / "set"
    with pytest.raises(PartSetError, match=message) as caught:
        generate_part_slice(name, SCALE, directory, parse_part_spec("1/2"), **kwargs)
    assert isinstance(caught.value, PartUsageError)
    assert not directory.exists()


def test_typed_clock_survives_in_iceberg_parts(tmp_path: Path) -> None:
    directory = tmp_path / "coffeeshop"
    generate_part_slice("coffeeshop", SCALE, directory, parse_part_spec("1-2/2"), table_format="iceberg")
    verify_part_set(directory)
    assert _read(directory, "order_lines", "iceberg").schema.field("order_time").type == pa.time64("us")


def test_delimited_stamps_do_not_mention_table_formats(tmp_path: Path) -> None:
    generate_part_slice("tpch", SCALE, tmp_path / "tpch", parse_part_spec("1-2/2"))
    stamp = json.loads(part_stamp_paths(tmp_path / "tpch")[0].read_text(encoding="utf-8"))
    assert not {"table_format", "compression"} & stamp.keys()
    shutil.rmtree(tmp_path / "tpch")
