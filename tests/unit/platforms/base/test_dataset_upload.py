from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from benchbox.core.exceptions import ConfigurationError
from benchbox.core.platform_config import get_platform_config
from benchbox.core.schemas import DatabaseConfig
from benchbox.platforms import get_platform_adapter
from benchbox.platforms.base.cloud_spark.staging import CloudProvider, LocalStaging, StagingConfig
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, file_sha256

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


class CountingStaging(LocalStaging):
    def __init__(self, root: Path):
        super().__init__(StagingConfig(uri=f"file://{root}", provider=CloudProvider.LOCAL, bucket="", prefix=str(root)))
        self.uploads: list[str] = []
        self.fail_on: str | None = None

    def upload_file(self, local_path: Path, remote_path: str) -> str:
        if self.fail_on and remote_path.endswith(self.fail_on):
            raise OSError("interrupted")
        self.uploads.append(remote_path)
        return super().upload_file(local_path, remote_path)


def _source(directory: Path, contents: dict[str, str]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    for name, text in contents.items():
        (directory / name).write_text(text, encoding="utf-8")
    return directory


def _stage(staging, source, *, benchmark="tpch", scale=1.0, force=False) -> dict[str, Path]:
    uris = staging.stage_dataset(
        ["lineitem"],
        source,
        benchmark=benchmark,
        scale=scale,
        file_format="tbl",
        platform_name="test-spark",
        force=force,
    )
    return {table: Path(uri.removeprefix("file://")) for table, uri in uris.items()}


def _rows(folder: Path) -> list[str]:
    return sorted(line for path in folder.iterdir() for line in path.read_text(encoding="utf-8").splitlines())


@pytest.mark.parametrize(
    ("files", "identity"),
    [
        ({"lineitem.tbl": "1|\n2|\n3|\n"}, {"scale": 10.0}),
        ({"lineitem.tbl": "7|\n"}, {"benchmark": "ssb"}),
        ({"lineitem.tbl.1": "1|\n", "lineitem.tbl.2": "2|\n"}, {}),
    ],
    ids=["scale", "benchmark", "shard-count"],
)
def test_a_different_dataset_gets_its_own_folder_in_the_same_root(tmp_path, files, identity):
    staging = CountingStaging(tmp_path / "staging")
    first = _stage(staging, _source(tmp_path / "first", {"lineitem.tbl": "1|\n2|\n"}))
    second = _stage(staging, _source(tmp_path / "second", files), **identity)

    assert first["lineitem"] != second["lineitem"]
    assert _rows(first["lineitem"]) == ["1|", "2|"]
    assert _rows(second["lineitem"]) == sorted("".join(files.values()).splitlines())


def test_marker_is_written_last_and_completes_an_interrupted_upload(tmp_path):
    staging = CountingStaging(tmp_path / "staging")
    source = _source(tmp_path / "source", {"lineitem.tbl.1": "1|\n", "lineitem.tbl.2": "2|\n"})
    staging.fail_on = "lineitem.tbl.2"
    with pytest.raises(OSError, match="interrupted"):
        _stage(staging, source)
    assert not list((tmp_path / "staging").rglob("_benchbox.json"))

    staging.fail_on = None
    staging.uploads.clear()
    folder = _stage(staging, source)["lineitem"]

    assert _rows(folder) == ["1|", "2|"]
    assert [path.rsplit("/", 1)[-1] for path in staging.uploads] == [
        "lineitem.tbl.1",
        "lineitem.tbl.2",
        "_benchbox.json",
    ]
    marker = json.loads((folder.parent / "_benchbox.json").read_text(encoding="utf-8"))
    assert marker["fingerprint"] == folder.parent.name
    assert (marker["version"], marker["benchmark"], marker["scale"], marker["format"]) == (1, "tpch", 1.0, "tbl")
    assert marker["created_by"] == "test-spark"
    assert marker["tables"]["lineitem"] == {
        "location": f"file://{folder}/",
        "row_count": None,
        "metadata_location": None,
        "files": ["lineitem.tbl.1", "lineitem.tbl.2"],
    }


def test_complete_upload_is_reused_unless_forced(tmp_path):
    staging = CountingStaging(tmp_path / "staging")
    source = _source(tmp_path / "source", {"lineitem.tbl": "1|\n"})
    first = _stage(staging, source)

    staging.uploads.clear()
    assert _stage(staging, source) == first
    assert staging.uploads == []

    assert _stage(staging, source, force=True) == first
    assert len(staging.uploads) == 2


def test_fingerprint_follows_content_not_location_or_time(tmp_path):
    staging = CountingStaging(tmp_path / "staging")
    original = _source(tmp_path / "one", {"lineitem.tbl": "1|a|\n"})
    moved = _source(tmp_path / "two", {"lineitem.tbl": "1|a|\n"})
    os.utime(moved / "lineitem.tbl", (1, 1))
    first = _stage(staging, original)

    assert _stage(staging, moved) == first
    (moved / "lineitem.tbl").write_text("1|b|\n", encoding="utf-8")
    assert _stage(staging, moved) != first


def test_generation_manifest_supplies_digests_and_row_counts(tmp_path):
    staging = CountingStaging(tmp_path / "staging")
    source = _source(tmp_path / "source", {"lineitem.tbl": "1|\n2|\n"})
    data = source / "lineitem.tbl"
    entry = {"path": data.name, "size_bytes": data.stat().st_size, "row_count": 2, "sha256": file_sha256(data)}
    manifest = {"version": 2, "tables": {"lineitem": {"formats": {"tbl": [entry]}}}}
    (source / MANIFEST_FILENAME).write_text(json.dumps(manifest), encoding="utf-8")

    with patch("benchbox.platforms.base.dataset_upload.file_sha256") as hashing:
        folder = _stage(staging, source)["lineitem"]

    hashing.assert_not_called()
    marker = json.loads((folder.parent / "_benchbox.json").read_text(encoding="utf-8"))
    assert marker["tables"]["lineitem"]["row_count"] == 2
    (source / MANIFEST_FILENAME).unlink()
    assert _stage(staging, source)["lineitem"] == folder


def test_table_without_files_is_refused(tmp_path):
    with pytest.raises(ConfigurationError, match="lineitem"):
        _stage(CountingStaging(tmp_path / "staging"), _source(tmp_path / "source", {}))


def test_force_upload_reaches_the_adapter():
    config = DatabaseConfig(type="duckdb", name="DuckDB", options={"force_upload": True})

    platform_config = get_platform_config(config, None, benchmark_name="tpch", scale_factor=0.01)

    assert get_platform_adapter("duckdb", **platform_config).force_upload is True
    platform_config.pop("force_upload")
    assert get_platform_adapter("duckdb", **platform_config).force_upload is False
