from __future__ import annotations

import contextlib
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from tests.unit.platforms._object_store import ObjectStore

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.fixture(autouse=True)
def _dependencies(monkeypatch):
    for module in ("athena", "azure_synapse"):
        monkeypatch.setattr(f"benchbox.platforms.{module}.check_platform_dependencies", lambda *_, **__: (True, []))
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(name, "test")


class AthenaCursor:
    def __init__(self):
        self.tables: dict[str, str] = {}
        self.executed: list[str] = []
        self.rows: list[tuple] = []

    def execute(self, sql):
        self.executed.append(sql)
        self.rows = [(1,)]
        if "information_schema" in sql:
            self.rows = [
                (name, "VIEW" if ddl.startswith("CREATE VIEW") else "BASE TABLE") for name, ddl in self.tables.items()
            ]
        elif sql == "SHOW TABLES":
            self.rows = [(name,) for name in self.tables]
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
    tables = paths if isinstance(paths, dict) else {"orders": paths}
    return SimpleNamespace(
        name="tpch",
        scale_factor=scale,
        tables={table: [str(path) for path in files] for table, files in tables.items()},
    )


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
        connection.list_tables.return_value = []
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
        adapter.table_mode = "external"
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
                patch.object(adapter, "_refuse_unreplaceable_views"),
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
    return fingerprint, {key.split(folder)[1] for key in store.objects if folder in key}


@pytest.mark.parametrize("platform", PLATFORMS)
def test_each_dataset_is_uploaded_once_and_read_alone(platform, tmp_path):
    store = ObjectStore()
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
    ("platform", "scheme", "opening"),
    [
        ("bigquery", "gs", "'gs://"),
        ("clickhouse-s3", "s3", "s3('s3://"),
        ("clickhouse-gcs", "gs", "gcs('https://storage.googleapis.com/"),
    ],
)
def test_supplied_cloud_uris_are_read_in_place(platform, scheme, opening, tmp_path):
    store = ObjectStore()
    tables = {name: [f"{scheme}://mine/data/{name}.parquet"] for name in ("orders", "lineitem")}

    sql = PLATFORMS[platform](store, tmp_path)(tables, 1)

    for name in tables:
        assert f"{opening}mine/data/{name}.parquet'" in sql
    assert "*" not in sql.replace("SELECT *", "").replace("COUNT(*)", "")
    assert not store.uploads


@pytest.mark.parametrize(
    ("platform", "scheme", "opening"),
    [("clickhouse-s3", "s3", "s3('s3://"), ("clickhouse-gcs", "gs", "gcs('https://storage.googleapis.com/")],
)
def test_clickhouse_reads_exactly_the_supplied_files(platform, scheme, opening, tmp_path):
    uris = [f"{scheme}://mine/data/a/part.parquet", f"{scheme}://mine/data/b/c/part.parquet"]

    sql = PLATFORMS[platform](ObjectStore(), tmp_path)(uris, 1)

    assert f"{opening}mine/data/{{a/part.parquet,b/c/part.parquet}}'" in sql


@pytest.mark.parametrize(
    ("uris", "message"),
    [
        (["s3://mine/a,1.parquet", "s3://mine/b.parquet"], "brace or comma"),
        (["s3://mine/{a}.parquet", "s3://mine/b.parquet"], "brace or comma"),
        (["s3://one/a.parquet", "s3://two/b.parquet"], "one bucket"),
    ],
)
def test_clickhouse_refuses_uri_lists_it_cannot_express(uris, message, tmp_path):
    with pytest.raises(ValueError, match=message):
        PLATFORMS["clickhouse-s3"](ObjectStore(), tmp_path)(uris, 1)


def test_clickhouse_relocates_local_iceberg_metadata(tmp_path):
    pytest.importorskip("pyiceberg", reason="relocation needs pyiceberg")
    pa = pytest.importorskip("pyarrow", reason="relocation needs pyarrow")
    from pyiceberg.catalog.sql import SqlCatalog
    from pyiceberg.schema import Schema
    from pyiceberg.types import LongType, NestedField

    from benchbox.utils.iceberg_layout import local_iceberg_location

    source = tmp_path / "source" / "orders"
    catalog = SqlCatalog("reloc", uri=f"sqlite:///{tmp_path}/cat.db", warehouse=str(tmp_path))
    try:
        catalog.create_namespace_if_not_exists("ns")
        table = catalog.create_table(
            "ns.orders",
            schema=Schema(NestedField(1, "id", LongType())),
            location=local_iceberg_location(source),
            properties={"format-version": "2"},
        )
        table.overwrite(pa.table({"id": [1, 2]}))
    finally:
        catalog.engine.dispose()

    metadata = []

    class ContentStore(ObjectStore):
        def upload_file(self, filename, bucket, key, ExtraArgs=None):
            if key.endswith(".metadata.json"):
                metadata.append(Path(filename).read_text(encoding="utf-8"))
            super().upload_file(filename, bucket, key)

    sql = PLATFORMS["clickhouse-s3"](ContentStore(), tmp_path)([source], 1)

    [location] = set(re.findall(r"iceberg\('(s3://stage/bench/datasets/[0-9a-f]{16}/orders)/'", sql))
    [uploaded] = metadata
    assert f'"location":"{location}"' in uploaded.replace(": ", ":")
    assert str(source) not in uploaded


def _athena_adapter(tables):
    from benchbox.platforms.athena import AthenaAdapter

    adapter = AthenaAdapter(s3_bucket="stage", s3_prefix="bench", database="db", table_mode="external")
    cursor = AthenaCursor()
    cursor.tables.update(tables)
    return adapter, cursor


def test_athena_redefines_its_external_table_on_every_run(tmp_path):
    store = ObjectStore()
    adapter, cursor = _athena_adapter({})
    paths = _files(tmp_path / "source", "a.parquet")
    with patch.object(adapter, "_get_s3_client", return_value=store):
        for columns in ("id BIGINT", "id DOUBLE"):
            with patch.object(adapter, "_create_schema_with_tuning", return_value=f"CREATE TABLE orders ({columns});"):
                adapter.create_external_tables(_benchmark(paths, 1), Mock(cursor=lambda: cursor), tmp_path)

    assert "DOUBLE" in cursor.tables["orders"]
    assert cursor.executed.count("DROP TABLE IF EXISTS orders") == 1


@pytest.mark.parametrize("keyword", ["CREATE TABLE", "CREATE EXTERNAL TABLE"])
def test_athena_never_drops_an_iceberg_table(keyword, tmp_path):
    ddl = f"{keyword} db.orders (id bigint)\nLOCATION 's3://mine/orders'\nTBLPROPERTIES ('table_type'='iceberg')"
    store = ObjectStore()
    adapter, cursor = _athena_adapter({"orders": ddl})
    with (
        patch.object(adapter, "_get_s3_client", return_value=store),
        pytest.raises(RuntimeError, match="will not replace the existing table"),
    ):
        adapter.create_external_tables(
            _benchmark(_files(tmp_path / "source", "a.parquet"), 1), Mock(cursor=lambda: cursor), tmp_path
        )

    assert cursor.tables == {"orders": ddl}
    assert not store.uploads


def test_athena_never_reads_a_view_with_a_benchmark_table_name(tmp_path):
    store = ObjectStore()
    adapter, cursor = _athena_adapter({"orders": "CREATE VIEW orders AS SELECT 99 id"})
    with (
        patch.object(adapter, "_get_s3_client", return_value=store),
        pytest.raises(RuntimeError, match="existing view.*orders"),
    ):
        adapter.create_external_tables(
            _benchmark(_files(tmp_path / "source", "a.parquet"), 1), Mock(cursor=lambda: cursor), tmp_path
        )

    assert not [sql for sql in cursor.executed if sql.startswith(("DROP", "CREATE", "SELECT COUNT"))]
    assert not store.uploads


def _athena_external_ddl(location):
    return f"CREATE EXTERNAL TABLE db.orders (id bigint)\nLOCATION\n  '{location}'"


@pytest.mark.parametrize(
    "location", ["s3://finance/orders/", "s3://stage/bench2/db/orders/", "s3://stage/bench/finance/orders/"]
)
def test_athena_never_drops_an_external_table_it_did_not_create(location, tmp_path):
    ddl = _athena_external_ddl(location)
    store = ObjectStore()
    adapter, cursor = _athena_adapter({"orders": ddl})
    paths = _files(tmp_path / "source", "a.parquet")
    with (
        patch.object(adapter, "_get_s3_client", return_value=store),
        pytest.raises(RuntimeError, match="will not replace the external table.*orders"),
    ):
        adapter.create_external_tables(_benchmark(paths, 1), Mock(cursor=lambda: cursor), tmp_path)

    assert cursor.tables == {"orders": ddl}
    assert not [sql for sql in cursor.executed if sql.startswith(("DROP", "CREATE"))]
    assert not store.uploads


def test_athena_replaces_external_tables_under_its_staging_area(tmp_path):
    store = ObjectStore()
    ddl = _athena_external_ddl("s3://stage/bench/datasets/0123456789abcdef/orders/")
    adapter, cursor = _athena_adapter({"orders": ddl})
    paths = _files(tmp_path / "source", "a.parquet")
    with (
        patch.object(adapter, "_get_s3_client", return_value=store),
        patch.object(adapter, "_create_schema_with_tuning", return_value="CREATE TABLE orders (id BIGINT);"),
    ):
        adapter.create_external_tables(_benchmark(paths, 1), Mock(cursor=lambda: cursor), tmp_path)

    assert "DROP TABLE IF EXISTS orders" in cursor.executed


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("expected", [["orders"], ["orders", "lineitem"]], ids=["complete", "incomplete"])
def test_external_run_never_drops_a_database_of_someone_elses_tables(force, expected):
    ddl = _athena_external_ddl("s3://finance/orders/")
    adapter, cursor = _athena_adapter({"orders": ddl})
    adapter.table_mode = "external"
    adapter.force_recreate = force
    adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: dict.fromkeys(expected, {}))
    with (
        patch.object(adapter, "check_database_exists", return_value=True),
        patch.object(adapter, "create_connection", return_value=Mock(cursor=lambda: cursor)),
        patch.object(adapter, "drop_database") as drop,
    ):
        adapter.handle_existing_database()

    assert drop.called is force
    assert adapter.database_was_reused is False


def _synapse_existing(location, kind=0):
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
    cursor = MagicMock()
    cursor.fetchone.return_value = (1,)
    foreign = [("orders", "abfss://box@account.dfs.core.windows.net", location)]
    cursor.fetchall.side_effect = lambda: (
        [("orders", kind)] if "sys.views" in cursor.execute.call_args.args[0] else foreign
    )
    return adapter, cursor


def test_synapse_setup_refuses_a_real_table_before_uploading(tmp_path):
    adapter, cursor = _synapse_existing("/bench/orders/", kind=2)
    store = ObjectStore()
    with (
        patch.object(adapter, "_blob_container_client", return_value=store),
        pytest.raises(RuntimeError, match="existing table.*orders"),
    ):
        adapter.create_external_tables(
            _benchmark(_files(tmp_path / "source", "a.parquet"), 1), Mock(cursor=lambda: cursor), tmp_path
        )
    assert not store.uploads


@pytest.mark.parametrize(
    ("location", "owned"),
    [
        ("/bench/datasets/0123456789abcdef/orders/", True),
        ("/bench/orders/", False),
        ("/bench2/orders/", False),
        ("/finance/orders/", False),
    ],
)
def test_synapse_replaces_only_external_tables_under_its_staging_area(location, owned, tmp_path):
    adapter, cursor = _synapse_existing(location)
    store = ObjectStore()
    paths = _files(tmp_path / "source", "a.parquet")
    with (
        patch.object(adapter, "_blob_container_client", return_value=store),
        patch.object(adapter, "_build_external_column_definitions", return_value="id BIGINT"),
        contextlib.nullcontext() if owned else pytest.raises(RuntimeError, match="external table.*orders"),
    ):
        adapter.create_external_tables(_benchmark(paths, 1), Mock(cursor=lambda: cursor), tmp_path)

    statements = [call.args[0] for call in cursor.execute.call_args_list]
    assert any("DROP EXTERNAL TABLE" in sql for sql in statements) is owned
    assert bool(store.uploads) is owned
    assert any("CREATE" in sql for sql in statements) is owned


@pytest.mark.parametrize(
    ("existing", "supplied", "owned"),
    [
        ("gs://stage/bench/datasets/0123456789abcdef/orders/a.parquet", None, True),
        ("gs://stage/bench/orders/a.parquet", None, False),
        ("gs://stage/bench2/orders/a.parquet", None, False),
        ("gs://finance/orders/a.parquet", None, False),
        ("gs://mine/orders.parquet", "gs://mine/orders.parquet", True),
    ],
)
def test_bigquery_replaces_only_external_tables_it_created(existing, supplied, owned, tmp_path):
    from benchbox.platforms.bigquery import BigQueryAdapter

    adapter = BigQueryAdapter(project_id="p", dataset_id="d", storage_bucket="stage", storage_prefix="bench")
    store = ObjectStore()
    connection = Mock()
    connection.list_tables.return_value = [SimpleNamespace(table_id="ORDERS", table_type="EXTERNAL", reference="r")]
    connection.get_table.return_value.external_data_configuration.source_uris = [existing]
    paths = [supplied] if supplied else _files(tmp_path / "source", "a.parquet")
    with (
        patch.object(adapter, "_create_storage_bucket", return_value=store.bucket("stage")),
        patch.object(adapter, "refuse_to_replace_real_tables"),
        patch.object(adapter, "_get_table_row_count", return_value=1),
        contextlib.nullcontext() if owned else pytest.raises(RuntimeError, match="external table.*ORDERS"),
    ):
        adapter.create_external_tables(_benchmark(paths, 1), connection, tmp_path)

    assert connection.query.called is owned
    if not owned:
        assert not store.uploads


_CLICKHOUSE_UPLOAD = "stage/bench/datasets/0123456789abcdef/orders"


@pytest.mark.parametrize(
    ("query", "scheme", "owned"),
    [
        (f"SELECT * FROM s3('s3://{_CLICKHOUSE_UPLOAD}/*.parquet', 'k', '[HIDDEN]', 'Parquet')", "s3", True),
        (
            f"SELECT * FROM gcs('https://storage.googleapis.com/{_CLICKHOUSE_UPLOAD}/*.parquet', '', '', 'Parquet')",
            "gs",
            True,
        ),
        (f"SELECT * FROM iceberg('s3://{_CLICKHOUSE_UPLOAD}/', '', '')", "s3", True),
        ("SELECT * FROM s3('s3://supplied/x (1)/*.parquet', '', '', 'Parquet')", "s3", True),
        ("SELECT * FROM s3('s3://finance/orders/*.parquet', '', '', 'Parquet')", "s3", False),
        ("SELECT id FROM finance.orders", "s3", False),
        (f"SELECT * FROM s3('s3://{_CLICKHOUSE_UPLOAD}/*.parquet', '', '', 'Parquet') WHERE (id > 0)", "s3", False),
    ],
)
def test_clickhouse_replaces_only_views_of_its_uploads_or_the_supplied_files(query, scheme, owned):
    from benchbox.platforms.clickhouse_cloud import ClickHouseCloudAdapter

    adapter = ClickHouseCloudAdapter(host="h", password="p", s3_staging_url="s3://stage/bench/")
    adapter.table_mode = "external"
    connection = MagicMock()
    connection.execute.side_effect = lambda sql: [("orders", query)] if "as_select" in sql else [("orders", "View")]

    with contextlib.nullcontext() if owned else pytest.raises(RuntimeError, match="view.*orders"):
        adapter._refuse_unreplaceable_views(
            connection, {"orders": "s3://supplied/x (1)/*.parquet"}, f"{scheme}://stage/bench/datasets"
        )


def test_athena_reports_tables_a_native_run_must_not_drop():
    adapter, cursor = _athena_adapter({})
    [native] = adapter._external_table_ddl("CREATE TABLE orders (id BIGINT);")
    cursor.tables = {
        "orders": native,
        "lineitem": "CREATE EXTERNAL TABLE db.lineitem (id bigint)\nLOCATION\n  's3://mine/lineitem'",
        "part": "CREATE TABLE db.part (id bigint)\nTBLPROPERTIES ('table_type'='iceberg')",
    }

    kinds = adapter.relation_kinds(Mock(cursor=lambda: cursor), {"orders", "lineitem", "part"})

    assert kinds == {"orders": "table", "lineitem": "external table", "part": "iceberg table"}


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
