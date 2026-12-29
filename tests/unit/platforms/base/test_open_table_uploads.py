from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tests.unit.platforms._object_store import ObjectStore
from tests.unit.platforms._open_tables import write_open_table

pa = pytest.importorskip("pyarrow")
deltalake = pytest.importorskip("deltalake")
pytest.importorskip("pyiceberg")

from pyiceberg.catalog.sql import SqlCatalog
from pyiceberg.io.pyarrow import PyArrowFileIO
from pyiceberg.manifest import read_manifest_list

from benchbox.core.exceptions import ConfigurationError
from benchbox.platforms.base.cloud_spark.external_tables import SparkTableRegistrationMixin
from benchbox.platforms.base.cloud_spark.staging import CloudProvider, LocalStaging, StagingConfig
from benchbox.platforms.base.dataset_upload import table_source_files, upload_benchmark_tables
from benchbox.utils.iceberg_layout import local_iceberg_location, open_iceberg_directory
from benchbox.utils.open_table_files import delta_row_count, live_table_files

pytestmark = [pytest.mark.unit, pytest.mark.medium]

BENCHMARK = SimpleNamespace(name="tpch", scale_factor=1)
NOISE = ("unused.parquet", ".benchbox-table.json", "notes.txt")
MIRROR: dict[str, Path] = {}


class MirrorFileIO(PyArrowFileIO):
    def new_input(self, location: str):
        for prefix, directory in MIRROR.items():
            if location.startswith(prefix):
                location = str(directory / location[len(prefix) :])
        return super().new_input(location)


class CountingStaging(LocalStaging):
    def __init__(self, root: Path):
        super().__init__(StagingConfig(uri=f"file://{root}", provider=CloudProvider.LOCAL, bucket="", prefix=str(root)))
        self.uploads: list[str] = []

    def upload_file(self, local_path: Path, remote_path: str) -> str:
        self.uploads.append(remote_path)
        return super().upload_file(local_path, remote_path)


def _ids(*values: int):
    return pa.table({"id": pa.array(values, type=pa.int64())})


def _add_noise(table_dir: Path, data_dir: Path) -> None:
    data_dir.mkdir(exist_ok=True)
    for name in NOISE:
        (data_dir / name).write_bytes(b"stray")
    (table_dir / "metadata").mkdir(exist_ok=True)
    (table_dir / "metadata" / "notes.txt").write_bytes(b"stray")


def _delta(root: Path) -> tuple[Path, set[str]]:
    folder = root / "orders"
    deltalake.write_deltalake(str(folder), _ids(1, 2, 3))
    deltalake.write_deltalake(str(folder), _ids(4, 5), mode="overwrite")
    log = ["_delta_log/00000000000000000000.json", "_delta_log/00000000000000000001.json"]
    live = {Path(uri).relative_to(folder.resolve()).as_posix() for uri in deltalake.DeltaTable(str(folder)).file_uris()}
    (folder / "_delta_log" / "notes.txt").write_bytes(b"stray")
    _add_noise(folder, folder)
    return folder, live | set(log)


def _iceberg(root: Path) -> tuple[Path, set[str]]:
    folder, _ = write_open_table(root / "orders", "iceberg", rows=[[1, 2, 3], [4, 5]])
    live = {
        task.file.file_path.removeprefix(f"{local_iceberg_location(folder)}/")
        for task in open_iceberg_directory(folder).scan().plan_files()
    }
    _add_noise(folder, folder / "data")
    return folder, live


def _uploaded(directory: Path) -> set[str]:
    return {path.relative_to(directory).as_posix() for path in directory.rglob("*") if path.is_file()}


def _assert_iceberg_members(members: set[str], live: set[str]) -> None:
    assert {name for name in members if not name.startswith("metadata/")} == live
    metadata = sorted(name for name in members if name.startswith("metadata/"))
    assert [name.endswith(".metadata.json") for name in metadata].count(True) == 1
    assert all(name.endswith(".metadata.json") or name.startswith("metadata/reloc-") for name in metadata)


def _dataset_upload(staging: CountingStaging, folder: Path) -> Path:
    file_format, files, directory = table_source_files("orders", [folder])
    locations, _, _ = upload_benchmark_tables(
        staging,
        BENCHMARK,
        root_uri=staging.config.uri,
        file_format=file_format,
        platform_name="test",
        tables={"orders": files},
        manifest_dir=None,
        force=False,
        iceberg_directories={"orders": directory},
    )
    return Path(locations["orders"].removeprefix("file://"))


def _spark_upload(staging: CountingStaging, folder: Path) -> Path:
    class Spark(SparkTableRegistrationMixin):
        platform_name = "test-spark"
        force_upload = False
        _staging = staging

        def register_spark_tables(self, connection, table_uris, file_format):
            return {}

        def _lookup_spark_tables(self, connection, database, tables):
            return {}

    uris, _ = Spark().stage_and_register_tables(
        BENCHMARK, None, folder.parent, ["orders"], "parquet", "delta", data_files={"orders": [str(folder)]}
    )
    return Path(uris["orders"].removeprefix("file://"))


def _clickhouse_upload(store: ObjectStore, folder: Path, data_dir: Path) -> str:
    from benchbox.platforms.clickhouse_cloud import ClickHouseCloudAdapter

    adapter = ClickHouseCloudAdapter(host="h", password="p", s3_staging_url="s3://stage/bench/")
    adapter.table_mode = "external"
    connection = MagicMock()
    connection.execute.return_value = [(1,)]
    benchmark = SimpleNamespace(name="tpch", scale_factor=1, tables={"orders": [str(folder)]})
    with (
        patch.dict("sys.modules", {"boto3": SimpleNamespace(client=lambda *_, **__: store)}),
        patch.object(adapter, "_existing_file_views", return_value=({}, set())),
    ):
        adapter.create_external_tables(benchmark, connection, data_dir)
    return "\n".join(call.args[0] for call in connection.execute.call_args_list)


@pytest.mark.parametrize("name", ["my dir %zz #1", "a%20b"])
def test_delta_files_under_a_percent_encoded_root(name, tmp_path):
    deltalake.write_deltalake(str(tmp_path / "a b"), pa.table({"p": ["x y%41/z"], "id": [1]}), partition_by=["p"])
    folder = tmp_path / name
    shutil.copytree(tmp_path / "a b", folder)

    if name == "a%20b":
        with pytest.raises(ValueError, match="percent escapes"):
            live_table_files(folder, "delta")
        with pytest.raises(ValueError, match="percent escapes"):
            delta_row_count(folder)
        return

    data = {path.relative_to(folder).as_posix() for path in folder.rglob("*.parquet")}
    assert {relative for _, relative in live_table_files(folder, "delta")} == data | {
        "_delta_log/00000000000000000000.json"
    }


@pytest.mark.parametrize("upload", [_dataset_upload, _spark_upload], ids=["dataset", "spark"])
def test_delta_upload_holds_only_the_current_table(upload, tmp_path):
    folder, expected = _delta(tmp_path / "source")

    copy = upload(CountingStaging(tmp_path / "staging"), folder)

    assert _uploaded(copy) == expected
    rows = deltalake.DeltaTable(str(copy)).to_pyarrow_table().column("id").to_pylist()
    assert sorted(rows) == [4, 5]


def test_iceberg_dataset_upload_holds_only_the_current_snapshot(tmp_path):
    folder, live = _iceberg(tmp_path / "source")

    copy = _dataset_upload(CountingStaging(tmp_path / "staging"), folder)

    _assert_iceberg_members(_uploaded(copy), live)
    table = open_iceberg_directory(copy)
    assert sorted(table.scan().to_arrow().column("id").to_pylist()) == [4, 5]
    manifests = read_manifest_list(table.io.new_input(table.current_snapshot().manifest_list))
    entries = [e for manifest in manifests for e in manifest.fetch_manifest_entry(table.io, discard_deleted=False)]
    assert {entry.status.name for entry in entries} <= {"ADDED", "EXISTING"}


def test_iceberg_clickhouse_upload_holds_only_the_current_snapshot(tmp_path):
    from pyiceberg.table import StaticTable

    folder, live = _iceberg(tmp_path / "source")
    store = ObjectStore()

    _clickhouse_upload(store, folder, tmp_path)

    [marker] = [key for key in store.objects if key.endswith("_benchbox.json")]
    prefix = f"{marker.rsplit('/', 1)[0]}/orders/"
    copy = tmp_path / "copy"
    for key, data in store.objects.items():
        if key.startswith(prefix):
            target = copy / key.removeprefix(prefix)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
    _assert_iceberg_members(_uploaded(copy), live)
    [metadata] = copy.glob("metadata/*.metadata.json")
    MIRROR.clear()
    MIRROR[f"s3://{prefix}"] = copy
    table = StaticTable.from_metadata(str(metadata), {"py-io-impl": f"{__name__}.MirrorFileIO"})
    assert sorted(table.scan().to_arrow().column("id").to_pylist()) == [4, 5]


@pytest.mark.parametrize(
    ("build", "path"),
    [(_delta, "dataset"), (_delta, "spark"), (_iceberg, "dataset"), (_iceberg, "clickhouse")],
    ids=["delta-dataset", "delta-spark", "iceberg-dataset", "iceberg-clickhouse"],
)
@pytest.mark.parametrize("link", ["notes-link", "_delta_log/link", "metadata/link"])
def test_a_link_leaving_the_table_folder_is_refused(build, path, link, tmp_path):
    folder, _ = build(tmp_path / "source")
    outside = tmp_path / "secret.txt"
    outside.write_text("secret")
    target = folder / link
    target.parent.mkdir(exist_ok=True)
    target.symlink_to(outside)
    store, staging = ObjectStore(), CountingStaging(tmp_path / "staging")
    uploads = {
        "dataset": lambda: _dataset_upload(staging, folder),
        "spark": lambda: _spark_upload(staging, folder),
        "clickhouse": lambda: _clickhouse_upload(store, folder, tmp_path),
    }

    with pytest.raises(ValueError, match=str(target.name)):
        uploads[path]()

    assert not staging.uploads
    assert not store.uploads


def test_managed_spark_refuses_iceberg_before_upload(tmp_path):
    folder, _ = _iceberg(tmp_path / "source")
    staging = CountingStaging(tmp_path / "staging")

    with pytest.raises(ConfigurationError, match="Iceberg tables are not supported"):
        _spark_upload(staging, folder)

    assert not staging.uploads


def test_clickhouse_cloud_refuses_delta_before_upload(tmp_path):
    folder, _ = _delta(tmp_path / "source")
    store = ObjectStore()

    with pytest.raises(ValueError, match="requires Iceberg directories or Parquet"):
        _clickhouse_upload(store, folder, tmp_path)

    assert not store.uploads


@pytest.mark.parametrize("build", [_delta, _iceberg], ids=["delta", "iceberg"])
def test_a_missing_live_file_is_refused(build, tmp_path):
    folder, live = build(tmp_path / "source")
    (folder / next(name for name in sorted(live) if name.endswith(".parquet") and "_delta_log" not in name)).unlink()

    with pytest.raises(ValueError, match="does not contain"):
        table_source_files("orders", [folder])


def test_iceberg_refuses_an_absolute_manifest_list_disguised_as_a_member(tmp_path):
    folder, _ = _iceberg(tmp_path / "source")
    metadata = max((folder / "metadata").glob("*.metadata.json"))
    doc = json.loads(metadata.read_bytes())
    snapshot = next(s for s in doc["snapshots"] if s["snapshot-id"] == doc["current-snapshot-id"])
    outside = tmp_path / "outside.avro"
    outside.write_bytes(b"not a manifest")
    snapshot["manifest-list"] = f"{doc['location']}/{outside}"
    metadata.write_text(json.dumps(doc), encoding="utf-8")

    with pytest.raises(ValueError, match="does not contain"):
        table_source_files("orders", [folder])


def test_datafusion_names_missing_iceberg_metadata(tmp_path):
    pytest.importorskip("datafusion")
    from benchbox.platforms.datafusion import DataFusionAdapter

    folder = tmp_path / "orders"
    (folder / "metadata").mkdir(parents=True)

    with pytest.raises(FileNotFoundError, match=f"No Iceberg metadata found under .*{folder.name}"):
        DataFusionAdapter(working_dir=str(tmp_path / "work"))._load_table_iceberg(MagicMock(), "orders", folder)
