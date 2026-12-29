from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.core.manifest.io import write_manifest
from benchbox.core.manifest.models import ManifestV2
from benchbox.core.runner.conversion import FormatConversionOrchestrator
from benchbox.utils import generation_marker
from benchbox.utils.datagen_backend import DatagenBackendError
from benchbox.utils.datagen_manifest import (
    MANIFEST_FILENAME,
    REPLACED_FILES_FILENAME,
    DataGenerationManifest,
    write_generated_manifest,
)
from benchbox.utils.format_converters import ConversionOptions
from benchbox.utils.native_datagen import read_parquet_writer
from benchbox.utils.organized_publication import STAGING_PREFIX

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]

USER_BYTES = b"written by the user"
ORDERS = {"name": "orders", "columns": [{"name": "id", "type": "BIGINT"}, {"name": "note", "type": "VARCHAR(20)"}]}

CHILD = """
import os, sys
from pathlib import Path
from benchbox.utils import organized_publication
from tests.unit.utils.test_never_replaces_user_files import WRITERS

root, writer, placed = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])
place, done = organized_publication._place_staged_file, []

def stop(source, target, **kwargs):
    if len(done) == placed:
        os._exit(9)
    place(source, target, **kwargs)
    done.append(target)

organized_publication._place_staged_file = stop
WRITERS[writer][0](root)
"""


@pytest.mark.skipif(os.name == "nt", reason="POSIX rename flags")
@pytest.mark.parametrize("failure", ["unsupported", "full"])
def test_publish_without_exclusive_rename(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    import errno

    from benchbox.utils import organized_publication as publication

    code = errno.ENOTSUP if failure == "unsupported" else errno.ENOSPC

    def reject(*args):
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(publication, "_rename_exclusive", reject)
    member = tmp_path / "orders/part.parquet"
    name = member.relative_to(tmp_path).as_posix()

    def publish(payload: bytes) -> None:
        with publication.publishing_files(tmp_path, {"orders": [name]}) as work:
            (work / "orders").mkdir()
            (work / name).write_bytes(payload)

    if failure == "full":
        with pytest.raises(OSError) as error:
            publish(b"first")
        assert error.value.errno == errno.ENOSPC
        assert not member.exists()
        return
    publish(b"first")
    assert member.read_bytes() == b"first"
    publish(b"second")
    assert member.read_bytes() == b"second"
    source = tmp_path / "source"
    source.write_bytes(b"other")
    assert not publication._move_exclusive(source, member)
    assert source.read_bytes() == b"other"
    assert member.read_bytes() == b"second"


REPLACE = """
import os, sys
from pathlib import Path
from benchbox.utils import organized_publication as publication

root, name, when = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
move = publication._move_exclusive

def stop(source, target, **kwargs):
    moved = move(source, target, **kwargs)
    if moved and target.name == when:
        os._exit(9)
    return moved

publication._move_exclusive = stop
with publication.publishing_files(root, {"orders": [name]}) as work:
    file = work / name
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(b"new")
"""


@pytest.mark.parametrize("name", ["orders.parquet", "orders/key=1/part.parquet"])
@pytest.mark.parametrize("installed", [False, True])
@pytest.mark.parametrize("shared", [False, True])
def test_retry_recovers_an_interrupted_staged_replacement(
    tmp_path: Path, name: str, installed: bool, shared: bool
) -> None:
    from benchbox.utils import organized_publication as publication

    if shared:
        sibling = tmp_path / "tpch_sf001"
        sibling.mkdir()
        (sibling / "orders.tbl").write_bytes(b"source")
        tmp_path = tmp_path / "derived"
        tmp_path.mkdir()
        manifest = {"tables": {"orders": [{"path": "../tpch_sf001/orders.tbl"}]}}
        (tmp_path / MANIFEST_FILENAME).write_text(json.dumps(manifest), encoding="utf-8")
    target = tmp_path / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"original")
    when = target.name if installed else "member"
    killed = subprocess.run([sys.executable, "-c", REPLACE, str(tmp_path), name, when], timeout=180, check=False)
    assert killed.returncode == 9
    assert target.exists() == installed
    with publication.publishing_files(tmp_path, {"orders": [name]}) as work:
        assert target.read_bytes() == (b"new" if installed else b"original")
        assert not list(tmp_path.glob(".benchbox-retiring-*"))
        staged = work / name
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_bytes(b"retry")
    assert target.read_bytes() == b"retry"
    assert not list(tmp_path.rglob(".benchbox-retiring-*"))
    if shared:
        assert (tmp_path.parent / "tpch_sf001/orders.tbl").read_bytes() == b"source"


GENERATE = """
import sys
from pathlib import Path
from tests.unit.utils.test_never_replaces_user_files import _ssb

_ssb(Path(sys.argv[1]), sys.argv[2] or None)
"""

CONVERT = """
import sys
from pathlib import Path
from tests.unit.utils.test_never_replaces_user_files import _convert

_convert(Path(sys.argv[1]), sys.argv[2])
"""


def _dataset(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    source = root / "orders.tbl"
    source.write_text("".join(f"{row}|n{row}|\n" for row in range(50)), encoding="utf-8")
    entry = {"path": source.name, "size_bytes": source.stat().st_size, "row_count": 50}
    manifest = {
        "version": 2,
        "benchmark": "custom",
        "scale_factor": 0.01,
        "tables": {"orders": {"formats": {"tbl": [entry]}}},
        "format_preference": ["tbl"],
    }
    (root / MANIFEST_FILENAME).write_text(json.dumps(manifest), encoding="utf-8")


def _convert(root: Path, table_format: str, output_dir: Path | None = None) -> None:
    if not (root / MANIFEST_FILENAME).exists():
        _dataset(root)
    FormatConversionOrchestrator().convert_benchmark_tables(
        root / MANIFEST_FILENAME, root, table_format, {"orders": ORDERS}, ConversionOptions(output_dir=output_dir)
    )


def _vortex(root: Path) -> None:
    pytest.importorskip("vortex")
    _convert(root, "vortex")


def _ssb(root: Path, table_format: str | None = None) -> None:
    from benchbox.ssb import SSB
    from benchbox.utils.native_datagen import bind_native_output

    benchmark = SSB(scale_factor=0.01, output_dir=root)
    if table_format:
        bind_native_output(benchmark, table_format, "zstd")
    benchmark.generate_data()


def _obt(root: Path) -> None:
    from benchbox.core.tpcds_obt.benchmark import TPCDSOBTBenchmark

    TPCDSOBTBenchmark(scale_factor=0.01, output_dir=root, force_regenerate=True).generate_data()


def _vault(root: Path, **options: object) -> None:
    from benchbox.core.datavault.benchmark import DataVaultBenchmark

    DataVaultBenchmark(scale_factor=0.01, output_dir=root, force_regenerate=True, **options).generate_data()


def _primitives(root: Path) -> None:
    from benchbox.core.transaction_primitives.generator import TransactionPrimitivesDataGenerator

    TransactionPrimitivesDataGenerator(scale_factor=0.01, output_dir=root, force_regenerate=True).generate()


WRITERS: dict[str, tuple[Callable[[Path], None], str]] = {
    "parquet conversion": (lambda root: _convert(root, "parquet"), "orders.parquet"),
    "vortex conversion": (_vortex, "orders.vortex"),
    "native text": (_ssb, "lineorder.tbl"),
    "native text part": (_ssb, "lineorder.tbl.7"),
    "native parquet": (lambda root: _ssb(root, "parquet"), "lineorder.parquet"),
    "obt": (_obt, "tpcds_sales_returns_obt.parquet"),
    "data vault": (_vault, "hub_customer.tbl"),
    "compressed data vault": (
        lambda root: _vault(root, compress_data=True, compression_type="gzip"),
        "hub_customer.tbl.gz",
    ),
    "primitives": (_primitives, "orders_stage.tbl"),
}


def _leftovers(root: Path) -> list[str]:
    return [path.name for path in root.iterdir() if path.name.startswith(STAGING_PREFIX)]


def _broken(root: Path) -> list[str]:
    tables = json.loads((root / MANIFEST_FILENAME).read_text(encoding="utf-8"))["tables"].values()
    entries = [entry for table in tables for files in table["formats"].values() for entry in files]
    return [entry["path"] for entry in entries if (root / entry["path"]).stat().st_size != entry["size_bytes"]]


@pytest.mark.parametrize("writer", WRITERS)
def test_a_user_file_under_a_target_name_stops_the_run_and_keeps_its_bytes(writer: str, tmp_path: Path) -> None:
    write, name = WRITERS[writer]
    root = tmp_path / "data"
    if "conversion" in writer:
        _dataset(root)
    root.mkdir(exist_ok=True)
    (root / name).write_bytes(USER_BYTES)

    with pytest.raises(DatagenBackendError, match=name):
        write(root)

    assert (root / name).read_bytes() == USER_BYTES
    assert _leftovers(root) == []


def test_files_listed_by_the_older_generator_are_replaced(tmp_path: Path) -> None:
    listed = ["date.tbl", "date_1_4.tbl"]
    for name in (*listed, "date_notes.txt"):
        (tmp_path / name).write_text("old", encoding="utf-8")
    entries = [{"path": name, "size_bytes": 3, "row_count": 1} for name in listed]
    (tmp_path / MANIFEST_FILENAME).write_text(json.dumps({"tables": {"date": entries}}), encoding="utf-8")

    _ssb(tmp_path)

    assert sorted(path.name for path in tmp_path.glob("date*")) == ["date.tbl", "date_notes.txt"]
    assert (tmp_path / "date.tbl").read_text(encoding="utf-8") != "old"


@pytest.mark.parametrize("writer", ["parquet conversion", "native text", "native parquet", "obt", "primitives"])
def test_writing_again_replaces_what_benchbox_wrote(writer: str, tmp_path: Path) -> None:
    write, name = WRITERS[writer]
    root = tmp_path / "data"

    write(root)
    write(root)

    assert (root / name).is_file()
    assert _broken(root) == []
    assert not (root / REPLACED_FILES_FILENAME).exists()


@pytest.mark.parametrize("writer", ["parquet conversion", "native text", "native parquet", "obt", "data vault"])
def test_a_dataset_folder_may_be_a_symlink(writer: str, tmp_path: Path) -> None:
    write, name = WRITERS[writer]
    folder, link = tmp_path / "volume" / "data", tmp_path / "data"
    folder.mkdir(parents=True)
    link.symlink_to(folder, target_is_directory=True)

    write(link)
    write(link)

    assert (folder / name).is_file()
    assert _broken(folder) == []


def _deny_files_in(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    allowed = Path.open

    def denied(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path.parent == folder:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return allowed(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", denied)


@pytest.mark.parametrize("writer", ["parquet conversion", "native text", "native parquet"])
def test_the_folder_above_the_dataset_may_be_read_only(
    writer: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write, name = WRITERS[writer]
    root = tmp_path / "mount" / "data"
    root.mkdir(parents=True)
    _deny_files_in(root.parent, monkeypatch)

    write(root)
    write(root)

    assert [path.name for path in root.parent.iterdir()] == ["data"]
    assert (root / name).is_file()
    assert _broken(root) == []


def test_a_lock_this_user_cannot_open_is_not_replaced_by_another(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "data"
    root.mkdir()
    (tmp_path / ".data.generation.lock").touch()
    _deny_files_in(tmp_path, monkeypatch)

    with pytest.raises(PermissionError), generation_marker.dataset_lock(root):
        pass


@pytest.mark.parametrize("placed", [0, 1, 3])
@pytest.mark.parametrize("writer", ["parquet conversion", "native text", "native parquet", "data vault"])
def test_a_killed_run_recovers_without_adopting_a_later_user_file(writer: str, placed: int, tmp_path: Path) -> None:
    write, name = WRITERS[writer]
    root = tmp_path / "data"
    if "conversion" in writer:
        _dataset(root)
        if placed:
            pytest.skip("this conversion places one file")
    killed = subprocess.run([sys.executable, "-c", CHILD, str(root), writer, str(placed)], timeout=180, check=False)
    assert killed.returncode == 9
    target = root / name
    if not target.exists():
        target.write_bytes(USER_BYTES)
        with pytest.raises(DatagenBackendError, match=name):
            write(root)
        assert target.read_bytes() == USER_BYTES
        target.unlink()

    write(root)

    assert _broken(root) == []
    assert _leftovers(root) == []


@pytest.mark.parametrize(
    "formats",
    [(None, None), (None, "parquet"), ("parquet", None)],
    ids=["same", "text then Parquet", "Parquet then text"],
)
def test_two_processes_share_one_folder(formats: tuple[str | None, str | None], tmp_path: Path) -> None:
    root = tmp_path / "data"
    runs = [subprocess.Popen([sys.executable, "-c", GENERATE, str(root), name or ""]) for name in formats]

    assert [run.wait(timeout=180) for run in runs] == [0, 0]
    assert _broken(root) == []
    _ssb(root)
    assert _broken(root) == []


@pytest.mark.parametrize("table_format", ["parquet", "vortex"])
def test_an_export_keeps_a_user_file_named_like_one_in_the_source_folder(table_format: str, tmp_path: Path) -> None:
    source, target = tmp_path / "data", tmp_path / "export"
    if table_format == "vortex":
        pytest.importorskip("vortex")
    _convert(source, table_format)
    target.mkdir()
    user_file = target / f"orders.{table_format}"
    user_file.write_bytes(USER_BYTES)

    with pytest.raises(DatagenBackendError, match="Refusing to replace"):
        _convert(source, table_format, output_dir=target)
    assert user_file.read_bytes() == USER_BYTES

    user_file.unlink()
    for _ in range(2):
        _convert(source, table_format, output_dir=target)
    assert user_file.is_file()


def test_two_conversions_share_one_dataset(tmp_path: Path) -> None:
    root = tmp_path / "data"
    _dataset(root)
    runs = [subprocess.Popen([sys.executable, "-c", CONVERT, str(root), name]) for name in ("parquet", "delta")]

    assert [run.wait(timeout=180) for run in runs] == [0, 0]
    formats = json.loads((root / MANIFEST_FILENAME).read_text(encoding="utf-8"))["tables"]["orders"]["formats"]
    assert {"tbl", "parquet", "delta"} <= formats.keys()


def test_an_export_waits_for_the_run_that_writes_its_target_folder(tmp_path: Path) -> None:
    source, target = tmp_path / "data", tmp_path / "export"
    _dataset(source)
    target.mkdir()
    export = threading.Thread(target=_convert, args=(source, "parquet", target))

    with generation_marker.dataset_lock(target):
        export.start()
        export.join(timeout=0.5)
        assert export.is_alive()
        assert not (target / "orders.parquet").exists()
    export.join(timeout=30)

    assert (target / "orders.parquet").is_file()


def test_an_independent_thread_waits_but_a_nested_call_does_not(tmp_path: Path) -> None:
    entered, order = threading.Event(), []

    def second() -> None:
        entered.wait(timeout=30)
        with generation_marker.track_generation(tmp_path):
            order.append("second")

    thread = threading.Thread(target=second)
    thread.start()
    with generation_marker.track_generation(tmp_path), generation_marker.track_generation(tmp_path):
        entered.set()
        thread.join(timeout=0.5)
        order.append("first")
    thread.join(timeout=30)

    assert order == ["first", "second"]
    assert not generation_marker.generation_in_progress(tmp_path)


def test_a_killed_conversion_leaves_its_source_data_usable(tmp_path: Path) -> None:
    root = tmp_path / "data"
    _dataset(root)

    subprocess.run([sys.executable, "-c", CHILD, str(root), "parquet conversion", "0"], timeout=180, check=False)

    assert not generation_marker.generation_in_progress(root)
    assert _broken(root) == []


def test_an_interrupted_manifest_write_keeps_the_old_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = DataGenerationManifest(output_dir=tmp_path, benchmark="ssb", scale_factor=0.01)
    manifest.write()
    before = (tmp_path / MANIFEST_FILENAME).read_bytes()

    def interrupted(self: Path, target: Path) -> Path:
        raise KeyboardInterrupt

    monkeypatch.setattr(Path, "replace", interrupted)
    with pytest.raises(KeyboardInterrupt):
        manifest.write()

    assert (tmp_path / MANIFEST_FILENAME).read_bytes() == before


def _generator_manifest(root: Path) -> None:
    DataGenerationManifest(output_dir=root, benchmark="ssb", scale_factor=0.01).write()


def _versioned_manifest(root: Path) -> None:
    write_manifest(ManifestV2(version=2, benchmark="ssb", scale_factor=0.01, tables={}), root / MANIFEST_FILENAME)


def _generated_manifest(root: Path) -> None:
    write_generated_manifest({"benchmark": "ssb", "scale_factor": 0.01, "tables": {}}, root)


MANIFEST_WRITERS: dict[str, Callable[[Path], None]] = {
    "generator manifest": _generator_manifest,
    "versioned manifest": _versioned_manifest,
    "generated manifest": _generated_manifest,
}


@pytest.mark.parametrize("writer", MANIFEST_WRITERS)
@pytest.mark.parametrize("name", [f".{MANIFEST_FILENAME}.writing", MANIFEST_FILENAME])
@pytest.mark.parametrize("link", [os.symlink, os.link], ids=["symlink", "hard link"])
def test_writing_a_manifest_never_writes_into_another_file(
    writer: str, name: str, link: Callable[[Path, Path], None], tmp_path: Path
) -> None:
    root, outside = tmp_path / "data", tmp_path / "outside"
    root.mkdir()
    outside.write_bytes(USER_BYTES)
    link(outside, root / name)

    MANIFEST_WRITERS[writer](root)

    assert outside.read_bytes() == USER_BYTES
    manifest = root / MANIFEST_FILENAME
    assert not manifest.is_symlink()
    assert json.loads(manifest.read_text(encoding="utf-8"))["benchmark"] == "ssb"
    if name != MANIFEST_FILENAME:
        assert (root / name).read_bytes() == USER_BYTES


@pytest.mark.parametrize("writer", MANIFEST_WRITERS)
def test_a_user_file_beside_the_manifest_survives(writer: str, tmp_path: Path) -> None:
    beside = tmp_path / f".{MANIFEST_FILENAME}.writing"
    beside.write_bytes(USER_BYTES)

    MANIFEST_WRITERS[writer](tmp_path)

    assert beside.read_bytes() == USER_BYTES
    assert sorted(path.name for path in tmp_path.iterdir()) == sorted([beside.name, MANIFEST_FILENAME])


@pytest.mark.parametrize("writer", MANIFEST_WRITERS)
def test_an_interrupted_write_leaves_the_old_manifest_and_nothing_else(
    writer: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    MANIFEST_WRITERS[writer](tmp_path)
    before = (tmp_path / MANIFEST_FILENAME).read_bytes()

    def interrupted(data: Any, stream: Any, **options: Any) -> None:
        stream.write('{"half":')
        raise KeyboardInterrupt

    monkeypatch.setattr(json, "dump", interrupted)
    with pytest.raises(KeyboardInterrupt):
        MANIFEST_WRITERS[writer](tmp_path)

    assert (tmp_path / MANIFEST_FILENAME).read_bytes() == before
    assert [path.name for path in tmp_path.iterdir()] == [MANIFEST_FILENAME]


@pytest.mark.parametrize("writer", ["parquet conversion", "native parquet"])
def test_an_edited_copy_of_a_benchbox_parquet_file_is_not_replaced(writer: str, tmp_path: Path) -> None:
    write, name = WRITERS[writer]
    built, root = tmp_path / "built", tmp_path / "data"
    write(built)
    root.mkdir()
    if "conversion" in writer:
        _dataset(root)
    source = pq.read_table(built / name)
    edited = source.append_column("note_added_by_user", pa.array(["mine"] * source.num_rows))
    footer = pq.read_metadata(built / name).metadata
    kept = {key: value for key, value in footer.items() if key != b"ARROW:schema"}
    pq.write_table(edited.replace_schema_metadata(kept), root / name)
    assert read_parquet_writer(root / name) == read_parquet_writer(built / name)
    before = (root / name).read_bytes()

    with pytest.raises(DatagenBackendError, match=name):
        write(root)

    assert (root / name).read_bytes() == before


def test_converting_again_into_another_folder_replaces_the_earlier_output(tmp_path: Path) -> None:
    root, export = tmp_path / "data", tmp_path / "export"

    _convert(root, "parquet", export)
    _convert(root, "parquet", export)

    assert pq.read_table(export / "orders.parquet").num_rows == 50
