from __future__ import annotations

from pathlib import Path

import pytest

from benchbox.platforms.base.cloud_spark.staging import CloudSparkStaging, LocalStaging


@pytest.fixture
def remembered_uploads(monkeypatch: pytest.MonkeyPatch) -> None:
    sizes: dict[str, dict[str, int]] = {}

    def remember(cls):
        upload = cls.upload_file

        def upload_file(self, local_path, remote_path):
            sizes.setdefault(self.config.uri, {})[remote_path] = Path(local_path).stat().st_size
            return upload(self, local_path, remote_path)

        def list_sizes(self, prefix=""):
            return {path: size for path, size in sizes.get(self.config.uri, {}).items() if path.startswith(prefix)}

        monkeypatch.setattr(cls, "upload_file", upload_file)
        monkeypatch.setattr(cls, "list_sizes", list_sizes)

    for cls in CloudSparkStaging.__subclasses__():
        if not issubclass(cls, LocalStaging):
            remember(cls)
