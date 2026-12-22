from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

ClientError = pytest.importorskip("botocore.exceptions").ClientError


@pytest.fixture(autouse=True)
def _dependencies(monkeypatch):
    for module in ("athena", "azure_synapse"):
        monkeypatch.setattr(f"benchbox.platforms.{module}.check_platform_dependencies", lambda *_, **__: (True, []))
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(name, "test")


class Store:
    exceptions = SimpleNamespace(ClientError=ClientError)

    def __init__(self):
        self.keys: set[str] = set()
        self.uploads: list[str] = []

    def put(self, key):
        self.keys.add(key)
        self.uploads.append(key)

    def upload_file(self, filename, bucket, key, ExtraArgs=None):
        self.put(f"{bucket}/{key}")

    def head_object(self, Bucket, Key):
        if f"{Bucket}/{Key}" not in self.keys:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")

    def bucket(self, name):
        return SimpleNamespace(client=self, blob=lambda key: self._blob(f"{name}/{key}"))

    def get_blob_client(self, key):
        return self._blob(f"box/{key}")

    def _blob(self, key):
        return SimpleNamespace(
            upload_from_filename=lambda _path: self.put(key),
            upload_blob=lambda _data, overwrite: self.put(key),
            exists=lambda: key in self.keys,
        )


class AthenaCursor:
    def __init__(self):
        self.tables: dict[str, str] = {}
        self.executed: list[str] = []
        self.rows: list[tuple] = []

    def execute(self, sql):
        self.executed.append(sql)
        self.rows = [(1,)]
        if "information_schema" in sql:
            self.rows = [(name, "BASE TABLE") for name in self.tables]
        elif sql.startswith("SHOW CREATE TABLE"):
            self.rows = [(line,) for line in self.tables[sql.split()[-1]].splitlines()]
        elif sql.startswith("DROP TABLE"):
            self.tables.pop(sql.split()[-1])
        elif sql.startswith("CREATE"):
            self.tables.setdefault("orders", sql)

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0]

    def close(self):
        pass


def _benchmark(paths, scale):
    return SimpleNamespace(name="tpch", scale_factor=scale, tables={"orders": [str(path) for path in paths]})


def _athena(store, tmp_path):
    from benchbox.platforms.athena import AthenaAdapter

    adapter = AthenaAdapter(s3_bucket="stage", s3_prefix="bench", database="db", table_mode="external")
    cursor = AthenaCursor()

    def run(paths, scale):
        with (
            patch.object(adapter, "_get_s3_client", return_value=store),
            patch.object(adapter, "_create_schema_with_tuning", return_value="CREATE TABLE orders (id BIGINT);"),
        ):
            adapter.create_external_tables(_benchmark(paths, scale), Mock(cursor=lambda: cursor), tmp_path)
        return cursor.tables["orders"]

    return run


def _synapse(store, tmp_path):
    from benchbox.platforms.azure_synapse import AzureSynapseAdapter

    adapter = AzureSynapseAdapter(
        server="s.sql.azuresynapse.net",
        username="u",
        password="p",
        storage_account="account",
        container="box",
        storage_path="bench",
        table_mode="external",
    )

    def run(paths, scale):
        cursor = MagicMock()
        cursor.fetchone.return_value = (1,)
        with (
            patch.object(adapter, "_blob_container_client", return_value=store),
            patch.object(adapter, "_build_external_column_definitions", return_value="id BIGINT"),
        ):
            adapter.create_external_tables(_benchmark(paths, scale), Mock(cursor=lambda: cursor), tmp_path)
        return "\n".join(call.args[0] for call in cursor.execute.call_args_list)

    return run


def _bigquery(store, tmp_path):
    from benchbox.platforms.bigquery import BigQueryAdapter

    adapter = BigQueryAdapter(project_id="p", dataset_id="d", storage_bucket="stage", storage_prefix="bench")

    def run(paths, scale):
        connection = Mock()
        with (
            patch.object(adapter, "_create_storage_bucket", return_value=store.bucket("stage")),
            patch.object(adapter, "refuse_to_replace_real_tables"),
            patch.object(adapter, "_get_table_row_count", return_value=1),
        ):
            adapter.create_external_tables(_benchmark(paths, scale), connection, tmp_path)
        return "\n".join(call.args[0] for call in connection.query.call_args_list)

    return run


def _clickhouse(scheme):
    def make(store, tmp_path):
        from benchbox.platforms.clickhouse_cloud import ClickHouseCloudAdapter

        adapter = ClickHouseCloudAdapter(host="h", password="p", **{_STAGING[scheme]: f"{scheme}://stage/bench/"})
        storage = SimpleNamespace(Client=lambda: store)
        modules = {
            "boto3": SimpleNamespace(client=lambda *_, **__: store),
            "google.cloud": SimpleNamespace(storage=storage),
            "google.cloud.storage": storage,
        }

        def run(paths, scale):
            connection = MagicMock()
            connection.execute.return_value = [(1,)]
            with (
                patch.dict("sys.modules", modules),
                patch.object(adapter, "refuse_to_replace_real_tables"),
            ):
                adapter.create_external_tables(_benchmark(paths, scale), connection, tmp_path)
            return "\n".join(call.args[0] for call in connection.execute.call_args_list)

        return run

    return make


_STAGING = {"s3": "s3_staging_url", "gs": "gcs_staging_url"}
PLATFORMS = {
    "athena": _athena,
    "synapse": _synapse,
    "bigquery": _bigquery,
    "clickhouse-s3": _clickhouse("s3"),
    "clickhouse-gcs": _clickhouse("gs"),
}


def _files(directory: Path, *names: str) -> list[Path]:
    directory.mkdir(exist_ok=True)
    paths = [directory / name for name in names]
    for path in paths:
        path.write_text(path.name, encoding="utf-8")
    return paths


def _read_set(store, sql):
    [fingerprint] = set(re.findall(r"datasets/([0-9a-f]{16})/orders/", sql))
    folder = f"/datasets/{fingerprint}/orders/"
    return fingerprint, {key.split(folder)[1] for key in store.keys if folder in key}


@pytest.mark.parametrize("platform", PLATFORMS)
def test_each_dataset_is_uploaded_once_and_read_alone(platform, tmp_path):
    store = Store()
    run = PLATFORMS[platform](store, tmp_path)
    both = _files(tmp_path / "one", "a.parquet", "b.parquet")

    first, names = _read_set(store, run(both, 1))
    assert names == {"a.parquet", "b.parquet"}

    uploaded = len(store.uploads)
    assert _read_set(store, run(both, 1))[0] == first
    assert len(store.uploads) == uploaded

    fewer, names = _read_set(store, run(both[:1], 1))
    assert fewer != first
    assert names == {"a.parquet"}

    renamed, names = _read_set(store, run(_files(tmp_path / "two", "c.parquet"), 1))
    assert renamed not in {first, fewer}
    assert names == {"c.parquet"}

    scaled, names = _read_set(store, run(both, 10))
    assert scaled not in {first, fewer, renamed}
    assert names == {"a.parquet", "b.parquet"}


@pytest.mark.parametrize(
    ("platform", "uri", "expected"),
    [
        ("bigquery", "gs://mine/data/orders.parquet", "'gs://mine/data/orders.parquet'"),
        ("clickhouse-s3", "s3://mine/data/orders.parquet", "s3('s3://mine/data/*.parquet'"),
        ("clickhouse-gcs", "gs://mine/data/orders.parquet", "gcs('https://storage.googleapis.com/mine/data/*.parquet'"),
    ],
)
def test_supplied_cloud_uris_are_read_in_place(platform, uri, expected, tmp_path):
    store = Store()

    assert expected in PLATFORMS[platform](store, tmp_path)([uri], 1)
    assert not store.uploads


def test_synapse_object_names_follow_the_location_and_secret():
    from benchbox.platforms.azure_synapse import AzureSynapseAdapter

    def names(**overrides):
        config = {"container": "box", "storage_account": "account", "storage_sas_token": "sv=secret"} | overrides
        adapter = AzureSynapseAdapter(server="s.sql.azuresynapse.net", username="u", password="p", **config)
        cursor = MagicMock()
        data_source, _ = adapter._setup_external_table_primitives(cursor)
        return data_source, adapter._resolve_external_credential_name(cursor)

    source, credential = names()
    assert names() == (source, credential)
    moved_source, moved_credential = names(container="other")
    assert moved_source != source
    assert moved_credential == credential
    rotated_source, rotated_credential = names(storage_sas_token="sv=rotated")
    assert rotated_source != source
    assert rotated_credential != credential
    assert "secret" not in source + credential
