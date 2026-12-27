from __future__ import annotations

import importlib
import io
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import create_autospec

import pytest
from click.testing import CliRunner

from benchbox.cli.app import cli
from benchbox.platforms.base.cloud_spark.staging import CloudSparkStaging

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@dataclass
class Store:
    files: dict[str, bytes] = field(default_factory=dict)
    revisions: dict[str, int] = field(default_factory=dict)
    writes: list[str] = field(default_factory=list)

    def put(self, key: str, data: bytes) -> None:
        self.writes.append(key)
        self.files[key] = data
        self.revisions[key] = len(self.writes)

    def under(self, prefix: str) -> list[str]:
        return sorted(key for key in self.files if key.startswith(prefix))


def _s3(store: Store) -> Any:
    boto3 = pytest.importorskip("boto3")
    client = create_autospec(
        boto3.client("s3", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x"), instance=True
    )
    paginator = client.get_paginator.return_value
    paginator.paginate.side_effect = lambda Bucket, Prefix: [
        {
            "Contents": [
                {"Key": key, "Size": len(store.files[key]), "ETag": f'"{store.revisions[key]}"'}
                for key in store.under(Prefix)
            ]
        }
    ]
    client.get_object.side_effect = lambda Bucket, Key: {"Body": io.BytesIO(store.files[Key])}
    client.upload_file.side_effect = lambda name, bucket, key, ExtraArgs: store.put(key, Path(name).read_bytes())
    client.delete_object.side_effect = lambda Bucket, Key: store.files.pop(Key)
    return client


def _gcs(store: Store) -> Any:
    storage = pytest.importorskip("google.cloud.storage")
    client = create_autospec(storage.Client, instance=True)
    bucket = create_autospec(storage.Bucket, instance=True)
    client.bucket.return_value = bucket

    def listed(prefix: str) -> list[Any]:
        blobs = []
        for key in store.under(prefix):
            blob = storage.Blob(key, bucket=storage.Bucket(client, "box"))
            blob._set_properties(
                {"name": key, "size": str(len(store.files[key])), "generation": str(store.revisions[key])}
            )
            blobs.append(blob)
        return blobs

    def handle(key: str) -> Any:
        blob = create_autospec(storage.Blob, instance=True)
        blob.upload_from_filename.side_effect = lambda name: store.put(key, Path(name).read_bytes())
        blob.download_as_bytes.side_effect = lambda: store.files[key]
        blob.delete.side_effect = lambda: store.files.pop(key)
        return blob

    bucket.list_blobs.side_effect = lambda prefix: listed(prefix)
    bucket.blob.side_effect = handle
    return client


class StorageStreamDownloader:
    def readall(self): ...


class BlobClient:
    def upload_blob(self, data, blob_type="BlockBlob", length=None, metadata=None, **kwargs): ...

    def download_blob(self, offset=None, length=None, *, encoding=None, **kwargs): ...


class ContainerClient:
    def list_blobs(self, name_starts_with=None, include=None, **kwargs): ...

    def get_blob_client(self, blob, snapshot=None, *, version_id=None): ...

    def delete_blob(self, blob, delete_snapshots=None, **kwargs): ...


class BlobProperties:
    def __init__(self, **kwargs):
        self.name = kwargs.get("name")
        self.size = kwargs.get("Content-Length")
        self.etag = kwargs.get("ETag")


class DataLakeFileClient:
    def upload_data(self, data, length=None, overwrite=False, **kwargs): ...

    def download_file(self, offset=None, length=None, **kwargs): ...

    def delete_file(self, **kwargs): ...


class FileSystemClient:
    def get_paths(self, path=None, recursive=True, max_results=None, **kwargs): ...

    def get_file_client(self, file_path): ...


AZURE_STAND_INS = {
    "azure.storage.blob": SimpleNamespace(
        BlobClient=BlobClient,
        BlobProperties=BlobProperties,
        ContainerClient=ContainerClient,
        StorageStreamDownloader=StorageStreamDownloader,
    ),
    "azure.storage.filedatalake": SimpleNamespace(
        DataLakeFileClient=DataLakeFileClient,
        FileSystemClient=FileSystemClient,
        PathProperties=SimpleNamespace,
        StorageErrorCode=SimpleNamespace(PATH_NOT_FOUND="PathNotFound"),
        StorageStreamDownloader=StorageStreamDownloader,
    ),
}


def _azure_sdk(module: str) -> Any:
    try:
        return importlib.import_module(module)
    except ImportError:
        return AZURE_STAND_INS[module]


@pytest.fixture(autouse=True)
def azure_errors(monkeypatch):
    try:
        importlib.import_module("azure.core.exceptions")
    except ImportError:
        module = ModuleType("azure.core.exceptions")
        module.ResourceNotFoundError = type("ResourceNotFoundError", (Exception,), {})
        monkeypatch.setitem(sys.modules, module.__name__, module)


def _azure_download(azure: Any, data: bytes) -> Any:
    download = create_autospec(azure.StorageStreamDownloader, instance=True)
    download.readall.return_value = data
    return download


def _azure_blob(store: Store) -> Any:
    azure = _azure_sdk("azure.storage.blob")
    client = create_autospec(azure.ContainerClient, instance=True)

    def handle(key: str) -> Any:
        blob = create_autospec(azure.BlobClient, instance=True)
        blob.upload_blob.side_effect = lambda data, overwrite: store.put(key, data.read())
        blob.download_blob.side_effect = lambda: _azure_download(azure, store.files[key])
        return blob

    client.list_blobs.side_effect = lambda name_starts_with: [
        azure.BlobProperties(name=key, **{"Content-Length": len(store.files[key]), "ETag": f"0x{store.revisions[key]}"})
        for key in store.under(name_starts_with)
    ]
    client.get_blob_client.side_effect = handle
    client.delete_blob.side_effect = store.files.pop
    return client


def _azure_adls(store: Store) -> Any:
    azure = _azure_sdk("azure.storage.filedatalake")
    from azure.core.exceptions import ResourceNotFoundError

    client = create_autospec(azure.FileSystemClient, instance=True)

    def listed(path: str):
        if not store.under(f"{path}/"):
            error = ResourceNotFoundError("The specified path does not exist.")
            error.error_code = azure.StorageErrorCode.PATH_NOT_FOUND
            raise error
        yield azure.PathProperties(name=path, is_directory=True, content_length=0, etag="0x0")
        for key in store.under(f"{path}/"):
            yield azure.PathProperties(
                name=key, is_directory=False, content_length=len(store.files[key]), etag=f"0x{store.revisions[key]}"
            )

    def handle(key: str) -> Any:
        file = create_autospec(azure.DataLakeFileClient, instance=True)
        file.upload_data.side_effect = lambda data, overwrite: store.put(key, data.read())
        file.download_file.side_effect = lambda: _azure_download(azure, store.files[key])
        file.delete_file.side_effect = lambda: store.files.pop(key)
        return file

    client.get_paths.side_effect = lambda path: listed(path)
    client.get_file_client.side_effect = handle
    return client


def _dbfs(store: Store) -> Any:
    sdk = pytest.importorskip("databricks.sdk")
    from databricks.sdk.errors import NotFound
    from databricks.sdk.mixins.files import DbfsExt
    from databricks.sdk.service.files import FileInfo

    client = create_autospec(sdk.WorkspaceClient, instance=True)
    client.dbfs = create_autospec(DbfsExt, instance=True)

    def listed(path: str, recursive: bool):
        folder = f"{path.rstrip('/')}/"
        if not store.under(folder):
            raise NotFound(f"No file or directory exists on path {path}.")
        for key in store.under(folder):
            yield FileInfo(
                path=key, is_dir=False, file_size=len(store.files[key]), modification_time=store.revisions[key]
            )

    client.dbfs.list.side_effect = listed
    client.dbfs.upload.side_effect = lambda path, src, overwrite: store.put(path, src.read())
    client.dbfs.download.side_effect = lambda path: io.BytesIO(store.files[path])
    client.dbfs.delete.side_effect = lambda path, recursive: store.files.pop(path)
    return client


PROVIDERS: dict[str, tuple[str, Callable[[Store], Any]]] = {
    "s3": ("s3://box/data", _s3),
    "gcs": ("gs://box/data", _gcs),
    "azure-blob": ("wasbs://box@account.blob.core.windows.net/data", _azure_blob),
    "azure-adls": ("abfss://box@account.dfs.core.windows.net/data", _azure_adls),
    "dbfs": ("dbfs:/data", _dbfs),
}


@pytest.fixture(params=PROVIDERS)
def provider(request, monkeypatch, tmp_path) -> tuple[Store, str, Callable[..., str]]:
    root, connect = PROVIDERS[request.param]
    store = Store()
    client = connect(store)
    staging = CloudSparkStaging.from_uri(root)
    monkeypatch.setattr(type(staging), "_get_client", lambda self: client)
    source = tmp_path / "source"
    source.mkdir()
    (source / "orders.csv").write_bytes(b"1,a\n")

    def stage(force: bool = False) -> str:
        uris = staging.stage_dataset(
            ["orders"], source, benchmark="tpch", scale=1.0, file_format="csv", platform_name="test", force=force
        )
        fingerprint = uris["orders"].rstrip("/").split("/")[-2]
        [key] = [key for key in store.files if key.endswith(f"{fingerprint}/orders/orders.csv")]
        return key

    return store, root, stage


def test_a_same_size_change_is_uploaded_again(provider):
    store, _, stage = provider
    key = stage()
    written = len(store.writes)
    stage()
    assert len(store.writes) == written

    store.put(key, b"9,z\n")
    stage()

    assert store.files[key] == b"1,a\n"


def test_cleanup_keeps_a_changed_file_and_deletes_an_unchanged_dataset(provider):
    store, root, stage = provider
    key = stage()
    fingerprint = key.split("/")[-3]
    store.put(key, b"9,z\n")
    before = dict(store.files)

    refused = CliRunner().invoke(cli, ["uploads", root, "--delete", fingerprint, "--yes"])

    assert refused.exit_code == 1, refused.output
    assert "changed after the upload" in refused.output
    assert store.files == before

    stage(force=True)
    deleted = CliRunner().invoke(cli, ["uploads", root, "--delete", fingerprint, "--yes"])

    assert deleted.exit_code == 0, deleted.output
    assert store.files == {}
