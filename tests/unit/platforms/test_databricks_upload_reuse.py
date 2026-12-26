from __future__ import annotations

import hashlib
import json
import os
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import create_autospec, patch

import pytest

from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, DataGenerationManifest

pytest.importorskip("databricks.sdk")

from databricks.sdk.errors import NotFound, PermissionDenied
from databricks.sdk.service.files import DownloadResponse, FilesAPI, GetMetadataResponse

pytestmark = [pytest.mark.unit, pytest.mark.fast]

VOLUME = "dbfs:/Volumes/cat/sch/vol"
ROOT = "/Volumes/cat/sch/vol"


class Volume:
    def __init__(self) -> None:
        self.store: dict[str, bytes] = {}
        self.uploads: list[str] = []
        self.downloads: list[str] = []
        self.files = create_autospec(FilesAPI, instance=True)
        self.files.upload.side_effect = self._upload
        self.files.download.side_effect = self._download
        self.files.get_metadata.side_effect = self._get_metadata
        self.files.delete.side_effect = self._delete

    def _delete(self, file_path):
        if file_path not in self.store:
            raise NotFound(file_path)
        del self.store[file_path]

    def _upload(self, file_path, contents, *, overwrite=None):
        self.uploads.append(file_path)
        self.store[file_path] = contents.read()

    def _download(self, file_path):
        self.downloads.append(file_path)
        if file_path not in self.store:
            raise NotFound(file_path)
        return DownloadResponse(contents=BytesIO(self.store[file_path]))

    def _get_metadata(self, file_path):
        if file_path not in self.store:
            raise NotFound(file_path)
        return GetMetadataResponse(content_length=len(self.store[file_path]))


@pytest.fixture
def volume():
    return Volume()


@pytest.fixture
def adapter(volume):
    with patch("benchbox.platforms.databricks.adapter.databricks_sql"):
        from benchbox.platforms.databricks import DatabricksAdapter

        built = DatabricksAdapter(
            server_hostname="test.cloud.databricks.com",
            http_path="/sql/1.0/warehouses/abc",
            access_token="token",
        )
    with patch.object(built, "_get_workspace_client", return_value=SimpleNamespace(files=volume.files)):
        yield built


def write_dataset(data_dir: Path, files: dict[str, dict[str, dict[str, bytes]]]) -> None:
    data_dir.mkdir(exist_ok=True)
    manifest = DataGenerationManifest(output_dir=data_dir, benchmark="tpch", scale_factor=0.01, stamp=False)
    for table, formats in files.items():
        for fmt, entries in formats.items():
            for name, content in entries.items():
                (data_dir / name).write_bytes(content)
                manifest.add_entry(table, data_dir / name, row_count=1, format=fmt)
    manifest.write()


def load(adapter, data_dir: Path):
    tables = adapter._resolve_databricks_data_files(SimpleNamespace(tables=None), data_dir).tables
    return adapter._upload_to_uc_volume(tables, VOLUME, data_dir)


def dataset() -> dict[str, dict[str, dict[str, bytes]]]:
    return {
        "orders": {"tbl": {"orders.tbl": b"o" * 10}},
        "lineitem": {"tbl": {"lineitem.tbl.1": b"a" * 5, "lineitem.tbl.2": b"b" * 6}},
    }


def test_unchanged_version_2_dataset_is_reused_without_downloading_data(adapter, volume, tmp_path):
    write_dataset(tmp_path, dataset())
    first = load(adapter, tmp_path)
    volume.uploads.clear()
    volume.downloads.clear()

    assert load(adapter, tmp_path) == first
    assert volume.uploads == []
    assert volume.downloads == [f"{ROOT}/{MANIFEST_FILENAME}"]


def test_reuse_returns_the_files_of_the_uploaded_format(adapter, volume, tmp_path):
    write_dataset(
        tmp_path,
        {"orders": {"tbl": {"orders.tbl": b"o" * 10}, "parquet": {"orders.parquet": b"p" * 4}}},
    )
    first = load(adapter, tmp_path)
    volume.uploads.clear()

    assert load(adapter, tmp_path) == first
    assert volume.uploads == []


def test_version_1_dataset_is_reused(adapter, volume, tmp_path):
    (tmp_path / "orders.tbl").write_bytes(b"o" * 10)
    manifest = {
        "benchmark": "tpch",
        "scale_factor": 0.01,
        "tables": {"orders": [{"path": "orders.tbl", "size_bytes": 10}]},
    }
    (tmp_path / MANIFEST_FILENAME).write_text(json.dumps(manifest), encoding="utf-8")
    first = load(adapter, tmp_path)
    volume.uploads.clear()

    assert load(adapter, tmp_path) == first
    assert volume.uploads == []


def renamed(data: dict) -> None:
    data["orders"] = {"tbl": {"orders_v2.tbl": b"o" * 10}}


def resized(data: dict) -> None:
    data["orders"] = {"tbl": {"orders.tbl": b"o" * 11}}


def same_size_other_content(data: dict) -> None:
    data["orders"] = {"tbl": {"orders.tbl": b"x" * 10}}


@pytest.mark.parametrize("change", [renamed, resized, same_size_other_content])
def test_changed_dataset_is_uploaded_again(adapter, volume, tmp_path, change):
    data = dataset()
    write_dataset(tmp_path, data)
    load(adapter, tmp_path)
    volume.uploads.clear()

    change(data)
    write_dataset(tmp_path, data)
    load(adapter, tmp_path)

    assert f"{ROOT}/{next(iter(data['orders']['tbl']))}" in volume.uploads


def drop_remote_file(volume: Volume) -> None:
    del volume.store[f"{ROOT}/orders.tbl"]


def truncate_remote_file(volume: Volume) -> None:
    volume.store[f"{ROOT}/orders.tbl"] = b"o"


def deny_metadata(volume: Volume) -> None:
    volume.files.get_metadata.side_effect = PermissionError("denied")


def omit_content_length(volume: Volume) -> None:
    volume.files.get_metadata.side_effect = lambda file_path: GetMetadataResponse()


def break_manifest(volume: Volume) -> None:
    volume.store[f"{ROOT}/{MANIFEST_FILENAME}"] = b"{{{"


@pytest.mark.parametrize(
    "damage", [drop_remote_file, truncate_remote_file, deny_metadata, omit_content_length, break_manifest]
)
def test_missing_or_unreadable_remote_data_is_uploaded_again(adapter, volume, tmp_path, damage):
    write_dataset(tmp_path, dataset())
    load(adapter, tmp_path)
    volume.uploads.clear()

    damage(volume)
    load(adapter, tmp_path)

    assert f"{ROOT}/orders.tbl" in volume.uploads


def test_interrupted_upload_does_not_leave_the_older_dataset_reusable(adapter, volume, tmp_path):
    write_dataset(tmp_path, dataset())
    load(adapter, tmp_path)
    changed = dataset()
    changed["orders"] = {"tbl": {"orders.tbl": b"x" * 10}}
    changed["lineitem"] = {"tbl": {"lineitem.tbl.1": b"c" * 5, "lineitem.tbl.2": b"d" * 6}}
    write_dataset(tmp_path, changed)

    def interrupt(file_path, contents, *, overwrite=None):
        if file_path.endswith("lineitem.tbl.1"):
            raise ConnectionError("interrupted")
        volume._upload(file_path, contents, overwrite=overwrite)

    volume.files.upload.side_effect = interrupt
    with pytest.raises(RuntimeError, match="interrupted"):
        load(adapter, tmp_path)
    assert volume.store[f"{ROOT}/orders.tbl"] == b"x" * 10
    volume.files.upload.side_effect = volume._upload

    write_dataset(tmp_path, dataset())
    load(adapter, tmp_path)

    assert volume.store[f"{ROOT}/orders.tbl"] == b"o" * 10


def test_failed_manifest_delete_writes_no_data(adapter, volume, tmp_path):
    write_dataset(tmp_path, dataset())
    volume.files.delete.side_effect = PermissionDenied("denied")

    with pytest.raises(RuntimeError, match="denied"):
        load(adapter, tmp_path)

    assert volume.uploads == []


def test_first_upload_without_a_remote_manifest_succeeds(adapter, volume, tmp_path):
    write_dataset(tmp_path, dataset())

    assert load(adapter, tmp_path)

    assert volume.uploads[-1] == f"{ROOT}/{MANIFEST_FILENAME}"


def test_manifest_lists_only_uploaded_files_so_another_format_is_not_trusted(adapter, volume, tmp_path):
    write_dataset(tmp_path, {"orders": {"parquet": {"orders.parquet": b"1" * 8}}})
    load(adapter, tmp_path)
    write_dataset(tmp_path, {"orders": {"tbl": {"orders.tbl": b"t" * 10}, "parquet": {"orders.parquet": b"2" * 8}}})
    adapter._upload_to_uc_volume({"orders": tmp_path / "orders.tbl"}, VOLUME, tmp_path)

    uploaded = json.loads(volume.store[f"{ROOT}/{MANIFEST_FILENAME}"])
    assert uploaded["version"] == 2
    assert list(uploaded["tables"]["orders"]["formats"]) == ["tbl"]

    adapter._upload_to_uc_volume({"orders": tmp_path / "orders.parquet"}, VOLUME, tmp_path)

    assert volume.store[f"{ROOT}/orders.parquet"] == b"2" * 8


@pytest.mark.parametrize("version", [1, 2])
def test_entries_without_a_digest_are_compared_by_file_content(adapter, volume, tmp_path, version):
    def write(content: bytes) -> None:
        (tmp_path / "orders.tbl").write_bytes(content)
        entries = [{"path": "orders.tbl", "size_bytes": len(content), "checksum": "not-a-digest"}]
        tables = {"orders": entries if version == 1 else {"formats": {"tbl": entries}}}
        manifest = {"version": version, "benchmark": "tpch", "scale_factor": 0.01, "tables": tables}
        (tmp_path / MANIFEST_FILENAME).write_text(json.dumps(manifest), encoding="utf-8")

    def upload() -> None:
        adapter._upload_to_uc_volume({"orders": tmp_path / "orders.tbl"}, VOLUME, tmp_path)

    write(b"o" * 10)
    upload()
    volume.uploads.clear()
    upload()
    assert volume.uploads == []

    write(b"x" * 10)
    upload()
    assert volume.store[f"{ROOT}/orders.tbl"] == b"x" * 10


def test_remote_manifest_without_digests_is_not_reused(adapter, volume, tmp_path):
    write_dataset(tmp_path, dataset())
    load(adapter, tmp_path)
    remote = json.loads(volume.store[f"{ROOT}/{MANIFEST_FILENAME}"])
    for table in remote["tables"].values():
        for entries in table["formats"].values():
            for entry in entries:
                del entry["sha256"]
    volume.store[f"{ROOT}/{MANIFEST_FILENAME}"] = json.dumps(remote).encode()
    volume.uploads.clear()

    load(adapter, tmp_path)

    assert f"{ROOT}/orders.tbl" in volume.uploads


def test_chunk_that_vanishes_mid_upload_stops_the_load(adapter, volume, tmp_path):
    write_dataset(tmp_path, dataset())

    def remove_next_chunk(file_path, contents, *, overwrite=None):
        volume._upload(file_path, contents, overwrite=overwrite)
        if file_path.endswith("lineitem.tbl.1"):
            (tmp_path / "lineitem.tbl.2").unlink()

    volume.files.upload.side_effect = remove_next_chunk

    with pytest.raises(RuntimeError, match="lineitem.tbl.2"):
        adapter._upload_to_uc_volume({"lineitem": tmp_path / "lineitem.tbl.1"}, VOLUME, tmp_path)

    assert f"{ROOT}/{MANIFEST_FILENAME}" not in volume.store


def test_unchanged_dataset_is_reused_without_hashing_data_files(adapter, volume, tmp_path):
    write_dataset(tmp_path, dataset())
    load(adapter, tmp_path)
    volume.uploads.clear()
    volume.downloads.clear()

    with patch("benchbox.platforms.databricks.adapter.file_sha256") as hashed:
        load(adapter, tmp_path)

    hashed.assert_not_called()
    assert volume.uploads == []
    assert volume.downloads == [f"{ROOT}/{MANIFEST_FILENAME}"]


def test_file_changed_at_the_same_size_after_generation_is_uploaded_with_its_digest(adapter, volume, tmp_path):
    write_dataset(tmp_path, dataset())
    load(adapter, tmp_path)
    volume.uploads.clear()
    changed = tmp_path / "orders.tbl"
    changed.write_bytes(b"x" * 10)
    written = (tmp_path / MANIFEST_FILENAME).stat().st_mtime_ns
    os.utime(changed, ns=(written + 10**9, written + 10**9))

    load(adapter, tmp_path)

    assert volume.store[f"{ROOT}/orders.tbl"] == b"x" * 10
    uploaded = json.loads(volume.store[f"{ROOT}/{MANIFEST_FILENAME}"])
    assert uploaded["tables"]["orders"]["formats"]["tbl"][0]["sha256"] == hashlib.sha256(b"x" * 10).hexdigest()


def during_first_upload(volume: Volume, action) -> None:
    def upload(file_path, contents, *, overwrite=None):
        if not volume.uploads:
            action()
        volume._upload(file_path, contents, overwrite=overwrite)

    volume.files.upload.side_effect = upload


@pytest.mark.parametrize(
    ("lineitem", "vanishing"),
    [
        (["lineitem.tbl"], "lineitem.tbl"),
        (["lineitem.tbl.1"], "lineitem.tbl.2"),
        (["lineitem.tbl.1", "lineitem.tbl.2"], "lineitem.tbl.2"),
    ],
    ids=["single-file", "sharded", "multi-file"],
)
def test_manifest_never_lists_a_file_that_was_not_sent(adapter, volume, tmp_path, lineitem, vanishing):
    names = ["lineitem.tbl"] if vanishing == "lineitem.tbl" else ["lineitem.tbl.1", "lineitem.tbl.2"]
    write_dataset(
        tmp_path,
        {"orders": {"tbl": {"orders.tbl": b"o" * 10}}, "lineitem": {"tbl": dict.fromkeys(names, b"l" * 5)}},
    )
    paths = [tmp_path / name for name in lineitem]
    tables = {"orders": tmp_path / "orders.tbl", "lineitem": paths[0] if len(paths) == 1 else paths}
    during_first_upload(volume, (tmp_path / vanishing).unlink)

    with pytest.raises(RuntimeError, match="not writing an upload manifest"):
        adapter._upload_to_uc_volume(tables, VOLUME, tmp_path)

    assert f"{ROOT}/{MANIFEST_FILENAME}" not in volume.store


def test_file_changed_after_its_digest_was_taken_leaves_no_manifest(adapter, volume, tmp_path):
    write_dataset(tmp_path, dataset())
    changed = tmp_path / "lineitem.tbl.2"

    def rewrite() -> None:
        before = changed.stat().st_mtime_ns
        changed.write_bytes(b"x" * 6)
        os.utime(changed, ns=(before + 10**9, before + 10**9))

    during_first_upload(volume, rewrite)

    with pytest.raises(RuntimeError, match="lineitem.tbl.2"):
        load(adapter, tmp_path)

    assert f"{ROOT}/{MANIFEST_FILENAME}" not in volume.store


def test_workspace_client_uses_the_adapter_credentials(monkeypatch, expect_network_block):
    monkeypatch.setenv("DATABRICKS_HOST", "https://other.cloud.databricks.com")
    monkeypatch.setenv("DATABRICKS_TOKEN", "other-token")
    with patch("benchbox.platforms.databricks.adapter.databricks_sql"):
        from benchbox.platforms.databricks import DatabricksAdapter

        built = DatabricksAdapter(
            server_hostname="test.cloud.databricks.com",
            http_path="/sql/1.0/warehouses/abc",
            access_token="token",
        )

    with expect_network_block("test.cloud.databricks.com"):
        client = built._get_workspace_client()

    assert client.config.host == "https://test.cloud.databricks.com"
    assert client.config.token == "token"
