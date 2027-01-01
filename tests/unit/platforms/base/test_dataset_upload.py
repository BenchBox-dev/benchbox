from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

import benchbox
from benchbox.core.exceptions import ConfigurationError
from benchbox.core.platform_config import get_platform_config
from benchbox.core.schemas import DatabaseConfig
from benchbox.platforms import get_platform_adapter
from benchbox.platforms.base.cloud_spark.staging import CloudProvider, LocalStaging, StagingConfig
from benchbox.platforms.base.dataset_upload import UploadHooks, is_upload_location, table_source_files, upload_dataset
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, file_sha256
from tests.unit.platforms._open_tables import write_open_table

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
        (directory / name).write_bytes(text.encode())
    return directory


def _stage(staging, source, *, benchmark="tpch", scale=1.0, force=False, file_format="tbl") -> dict[str, Path]:
    uris = staging.stage_dataset(
        ["lineitem"],
        source,
        benchmark=benchmark,
        scale=scale,
        file_format=file_format,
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


def test_the_same_files_in_another_format_get_their_own_folder(tmp_path):
    staging = CountingStaging(tmp_path / "staging")
    source = _source(tmp_path / "source", {"lineitem.tbl": "1|\n"})

    first = _stage(staging, source)
    second = _stage(staging, source, file_format="csv")

    assert first["lineitem"] != second["lineitem"]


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
    lineitem = marker["tables"]["lineitem"]
    assert Path(lineitem.pop("location").removeprefix("file://")) == folder
    assert lineitem.pop("identities").keys() == lineitem["files"].keys()
    assert lineitem == {
        "row_count": None,
        "metadata_location": None,
        "files": {"lineitem.tbl.1": 3, "lineitem.tbl.2": 3},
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


@pytest.mark.parametrize(
    "damage",
    [
        lambda folder: (folder / "lineitem.tbl.1").unlink(),
        lambda folder: (folder / "lineitem.tbl.1").write_text("", encoding="utf-8"),
        lambda folder: (folder.parent / "_benchbox.json").write_text("garbage", encoding="utf-8"),
    ],
    ids=["missing", "truncated", "manifest"],
)
def test_a_damaged_upload_is_repaired_instead_of_reused(tmp_path, damage):
    staging = CountingStaging(tmp_path / "staging")
    source = _source(tmp_path / "source", {"lineitem.tbl.1": "1|\n", "lineitem.tbl.2": "2|\n"})
    folder = _stage(staging, source)["lineitem"]
    damage(folder)

    assert _stage(staging, source)["lineitem"] == folder
    assert _rows(folder) == ["1|", "2|"]


def test_an_interrupted_forced_upload_is_not_reused(tmp_path):
    staging = CountingStaging(tmp_path / "staging")
    source = _source(tmp_path / "source", {"lineitem.tbl.1": "1|\n", "lineitem.tbl.2": "2|\n"})
    folder = _stage(staging, source)["lineitem"]
    (folder / "lineitem.tbl.2").unlink()
    staging.fail_on = "lineitem.tbl.2"
    with pytest.raises(OSError, match="interrupted"):
        _stage(staging, source, force=True)

    staging.fail_on = None
    _stage(staging, source)
    assert _rows(folder) == ["1|", "2|"]


@pytest.mark.parametrize(
    ("force", "interrupted"),
    [(False, False), (True, False), (False, True)],
    ids=["reuse", "forced", "interrupted"],
)
def test_a_stray_file_stops_the_run_before_anything_is_written(tmp_path, force, interrupted):
    staging = CountingStaging(tmp_path / "staging")
    source = _source(tmp_path / "source", {"lineitem.tbl": "1|\n"})
    folder = _stage(staging, source)["lineitem"]
    if interrupted:
        (folder.parent / "_benchbox.json").unlink()
    (folder / "stray.tbl").write_text("9|\n", encoding="utf-8")
    staging.uploads.clear()
    with pytest.raises(ConfigurationError, match=r"did not upload.*stray\.tbl"):
        _stage(staging, source, force=force)
    assert staging.uploads == []


def _replace(path: Path, text: str) -> None:
    written = path.stat().st_mtime_ns + 1_000_000_000
    path.write_bytes(text.encode())
    os.utime(path, ns=(written, written))


def test_a_file_changed_to_the_same_size_is_uploaded_again(tmp_path):
    staging = CountingStaging(tmp_path / "staging")
    source = _source(tmp_path / "source", {"lineitem.tbl": "1|\n"})
    folder = _stage(staging, source)["lineitem"]
    _replace(folder / "lineitem.tbl", "9|\n")

    assert _stage(staging, source)["lineitem"] == folder
    assert _rows(folder) == ["1|"]


def test_a_manifest_without_identities_is_reused_by_size(tmp_path, caplog):
    staging = CountingStaging(tmp_path / "staging")
    source = _source(tmp_path / "source", {"lineitem.tbl": "1|\n"})
    folder = _stage(staging, source)["lineitem"]
    marker = folder.parent / "_benchbox.json"
    manifest = json.loads(marker.read_text(encoding="utf-8"))
    manifest["tables"]["lineitem"].pop("identities", None)
    marker.write_text(json.dumps(manifest), encoding="utf-8")
    _replace(folder / "lineitem.tbl", "1|\n")
    staging.uploads.clear()

    _stage(staging, source)
    assert staging.uploads == []
    assert "compared by size only" in caplog.text

    _replace(folder / "lineitem.tbl", "1|2|\n")
    _stage(staging, source)
    assert _rows(folder) == ["1|"]


def test_relocated_files_are_compared_with_what_was_uploaded(tmp_path):
    staging = CountingStaging(tmp_path / "staging")
    source = _source(tmp_path / "source", {"v1.metadata.json": "local"})

    def relocate(table, uri):
        directory = _source(tmp_path / "relocated", {"v1.metadata.json": uri})
        return [(directory / "v1.metadata.json", "metadata/v1.metadata.json")], f"{uri}metadata/v1.metadata.json"

    def upload():
        uris, uploaded = upload_dataset(
            staging,
            root_uri=staging.config.uri,
            benchmark="tpch",
            scale=1.0,
            file_format="iceberg",
            platform_name="test",
            tables={"lineitem": [(source / "v1.metadata.json", "metadata/v1.metadata.json")]},
            hooks=UploadHooks(relocate=relocate),
        )
        return uris["lineitem"], uploaded

    uri, uploaded = upload()
    assert uploaded
    assert upload() == (uri, False)

    metadata = Path(uri.removeprefix("file://")) / "metadata" / "v1.metadata.json"
    _replace(metadata, "x" * len(uri))
    assert upload() == (uri, True)
    assert metadata.read_text(encoding="utf-8") == uri


def test_a_file_removed_during_upload_never_gets_a_manifest(tmp_path):
    staging = CountingStaging(tmp_path / "staging")
    source = _source(tmp_path / "source", {"lineitem.tbl.1": "1|\n", "lineitem.tbl.2": "2|\n"})
    listing = staging.list_stored_files
    with (
        patch.object(staging, "list_stored_files", lambda prefix="": dict(list(listing(prefix).items())[1:])),
        pytest.raises(RuntimeError, match="changed while"),
    ):
        _stage(staging, source)
    assert not list((tmp_path / "staging").rglob("_benchbox.json"))


def test_files_with_the_same_upload_name_are_refused(tmp_path):
    staging = CountingStaging(tmp_path / "staging")
    files = [(_source(tmp_path / part, {"part-0.parquet": part}) / "part-0.parquet", "part-0.parquet") for part in "ab"]
    with pytest.raises(ConfigurationError, match="same upload name"):
        upload_dataset(
            staging,
            root_uri=staging.config.uri,
            benchmark="tpch",
            scale=1.0,
            file_format="parquet",
            platform_name="test",
            tables={"lineitem": files},
        )
    assert staging.uploads == []


@pytest.mark.parametrize(
    ("location", "root", "owned"),
    [
        ("s3://b/0123456789abcdef/orders/", "s3://b", True),
        ("s3://b/p/0123456789abcdef/orders/part-0.parquet", "s3://b/p/", True),
        ("s3://b/lake/orders/", "s3://b", False),
        ("s3://b/0123456789abcdef/orders_old/", "s3://b", False),
        ("s3://b2/0123456789abcdef/orders/", "s3://b", False),
    ],
)
def test_only_fingerprint_folders_under_the_root_belong_to_benchbox(location, root, owned):
    assert is_upload_location(location, root, "ORDERS") is owned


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
    data.write_bytes(b"7|\n2|\n")
    later = (source / MANIFEST_FILENAME).stat().st_mtime_ns + 1_000_000_000
    os.utime(data, ns=(later, later))
    assert _stage(staging, source)["lineitem"] != folder

    data.write_bytes(b"1|\n2|\n")
    (source / MANIFEST_FILENAME).unlink()
    assert _stage(staging, source)["lineitem"] == folder


def test_table_without_files_is_refused(tmp_path):
    with pytest.raises(ConfigurationError, match="lineitem"):
        _stage(CountingStaging(tmp_path / "staging"), _source(tmp_path / "source", {}))


def _table_folder(path: Path, file_format: str) -> Path:
    if file_format == "delta":
        _source(path / "_delta_log", {"00000000000000000000.json": "{}"})
    else:
        _source(path / "metadata", {"v1.metadata.json": "{}"})
    return _source(path, {"part-0.parquet": "a"})


@pytest.mark.parametrize("file_format", ["delta", "iceberg"])
@pytest.mark.parametrize("folder_first", [True, False])
def test_a_table_folder_beside_other_files_is_refused(tmp_path, file_format, folder_first):
    folder = _table_folder(tmp_path / "orders", file_format)
    extra = _source(tmp_path / "more", {"extra.parquet": "b"}) / "extra.parquet"
    with pytest.raises(ConfigurationError, match=r"'orders'.*extra\.parquet"):
        table_source_files("orders", [folder, extra] if folder_first else [extra, folder])


@pytest.mark.parametrize("second_format", ["delta", "iceberg"])
def test_two_table_folders_for_one_table_are_refused(tmp_path, second_format):
    first = _table_folder(tmp_path / "first", "delta")
    second = _table_folder(tmp_path / "second", second_format)
    with pytest.raises(ConfigurationError, match=r"'orders'.*second"):
        table_source_files("orders", [first, second])


def test_parquet_beside_another_file_type_is_refused(tmp_path):
    source = _source(tmp_path / "source", {"orders.parquet": "a", "orders.tbl": "b"})
    with pytest.raises(ConfigurationError, match=r"'orders'.*orders\.tbl"):
        table_source_files("orders", [source / "orders.parquet", source / "orders.tbl"])


@pytest.mark.parametrize("file_format", ["delta", "iceberg"])
def test_a_table_folder_listed_with_its_own_files_is_read_once(tmp_path, file_format):
    folder, data_file = write_open_table(tmp_path / "orders", file_format)
    found, files, directory = table_source_files("orders", [folder, data_file])
    assert (found, directory) == (file_format, folder)
    names = [name for _, name in files]
    assert names.count(data_file.relative_to(folder).as_posix()) == 1
    assert len(set(names)) == len(names)


def test_parquet_shards_are_all_kept(tmp_path):
    source = _source(tmp_path / "source", {"orders_0.parquet": "a", "orders_1.PARQUET": "b"})
    paths = sorted(source.iterdir())
    assert table_source_files("orders", paths) == ("parquet", [(path, path.name) for path in paths], None)


def test_force_upload_reaches_the_adapter():
    config = DatabaseConfig(type="duckdb", name="DuckDB", options={"force_upload": True})

    platform_config = get_platform_config(config, None, benchmark_name="tpch", scale_factor=0.01)

    assert get_platform_adapter("duckdb", **platform_config).force_upload is True
    platform_config.pop("force_upload")
    assert get_platform_adapter("duckdb", **platform_config).force_upload is False
