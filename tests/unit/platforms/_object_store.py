from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace

import pytest

ClientError = pytest.importorskip("botocore.exceptions").ClientError
AZURE_CONTAINER = "box"


class ObjectStore:
    exceptions = SimpleNamespace(ClientError=ClientError)

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.uploads: list[str] = []

    def put(self, key: str, data: bytes) -> None:
        self.objects[key] = data
        self.uploads.append(key)

    def _listing(self, bucket: str, prefix: str) -> list[SimpleNamespace]:
        root = f"{bucket}/"
        return [
            SimpleNamespace(name=key.removeprefix(root), size=len(data))
            for key, data in self.objects.items()
            if key.startswith(f"{root}{prefix}")
        ]

    def upload_file(self, filename, bucket, key, ExtraArgs=None):
        self.put(f"{bucket}/{key}", Path(filename).read_bytes())

    def head_object(self, Bucket, Key):
        if f"{Bucket}/{Key}" not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[f"{Bucket}/{Key}"])}

    def get_paginator(self, name):
        return self

    def paginate(self, Bucket, Prefix):
        yield {}
        for item in self._listing(Bucket, Prefix):
            yield {"Contents": [{"Key": item.name, "Size": item.size}]}

    def bucket(self, name):
        return SimpleNamespace(
            client=self,
            blob=lambda key: self._blob(f"{name}/{key}"),
            list_blobs=lambda prefix: self._listing(name, prefix),
        )

    def get_blob_client(self, key):
        return self._blob(f"{AZURE_CONTAINER}/{key}")

    def list_blobs(self, name_starts_with):
        return self._listing(AZURE_CONTAINER, name_starts_with)

    def _blob(self, key):
        return SimpleNamespace(
            upload_from_filename=lambda path: self.put(key, Path(path).read_bytes()),
            upload_blob=lambda data, overwrite: self.put(key, data.read()),
            exists=lambda: key in self.objects,
            download_as_bytes=lambda: self.objects[key],
            download_blob=lambda: SimpleNamespace(readall=lambda: self.objects[key]),
        )
