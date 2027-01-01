from __future__ import annotations

from pathlib import Path

import pytest

from benchbox.core.dataframe import MemoryCheckResult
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


@pytest.fixture
def sufficient_dataframe_memory(monkeypatch: pytest.MonkeyPatch) -> None:

    def _sufficient_memory(
        _benchmark: str, scale_factor: float, platform: str, queries: object = None, **_options: object
    ) -> MemoryCheckResult:
        return MemoryCheckResult(
            is_safe=True,
            message="sufficient memory supplied by test fixture",
            estimated_memory_gb=0.0,
            available_memory_gb=float("inf"),
            scale_factor=scale_factor,
            platform=platform,
        )

    monkeypatch.setattr(
        "benchbox.platforms.dataframe.benchmark_mixin.check_sufficient_memory",
        _sufficient_memory,
    )
