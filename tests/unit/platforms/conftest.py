from __future__ import annotations

from pathlib import Path

import pytest

from benchbox.platforms.base.cloud_spark.staging import CloudSparkStaging, LocalStaging
from benchbox.platforms.base.dataset_upload import StoredFile


@pytest.fixture
def remembered_uploads(monkeypatch: pytest.MonkeyPatch) -> None:
    stored: dict[str, dict[str, StoredFile]] = {}

    def remember(cls):
        upload = cls.upload_file

        def upload_file(self, local_path, remote_path):
            stored.setdefault(self.config.uri, {})[remote_path] = StoredFile(Path(local_path).stat().st_size)
            return upload(self, local_path, remote_path)

        def list_stored_files(self, prefix=""):
            return {path: file for path, file in stored.get(self.config.uri, {}).items() if path.startswith(prefix)}

        monkeypatch.setattr(cls, "upload_file", upload_file)
        monkeypatch.setattr(cls, "list_stored_files", list_stored_files)

    for cls in CloudSparkStaging.__subclasses__():
        if not issubclass(cls, LocalStaging):
            remember(cls)
