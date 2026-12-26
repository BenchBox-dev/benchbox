from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.core.exceptions import ConfigurationError
from benchbox.platforms import athena, azure_synapse, bigquery, clickhouse_cloud, redshift
from benchbox.platforms.base.data_loading import DataSourceResolver, parquet_loader_files
from benchbox.platforms.datafusion import DataFusionAdapter
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.platforms.hardcharger import HardchargerAdapter
from benchbox.platforms.motherduck import MotherDuckAdapter
from benchbox.platforms.polars_platform import PolarsAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

REPEATED = r"'orders'.*orders\.parquet.*more than once"


class _Benchmark:
    name = "bench"
    scale_factor = 1

    def __init__(self, paths: list[Any]) -> None:
        self.tables = {"orders": paths}

    def get_schema(self) -> dict[str, Any]:
        return {"orders": {"columns": [{"name": "id", "type": "INTEGER"}]}}

    def get_create_tables_sql(self, **_: Any) -> str:
        return "CREATE TABLE orders (id INTEGER)"


def _parquet(path: Path, rows: int = 2) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table({"id": pa.array(range(rows), pa.int32())}), path)
    return path


def _text(path: Path, text: str = "7\n") -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def _open_locally(engine: str, table_mode: str, benchmark: _Benchmark, directory: Path) -> tuple[Any, Any]:
    if engine == "duckdb":
        adapter = DuckDBAdapter(database_path=":memory:")
        connection = duckdb.connect()
        if table_mode == "native":
            connection.execute(benchmark.get_create_tables_sql())
    else:
        work = str(directory / "work")
        name, _, data_format = engine.partition("-")
        adapter = (
            PolarsAdapter(working_dir=work)
            if name == "polars"
            else DataFusionAdapter(working_dir=work, data_format=data_format or "parquet")
        )
        connection = adapter.create_connection()
        adapter.create_schema(benchmark, connection)
    adapter.table_mode = table_mode
    return adapter, connection


def _load_locally(engine: str, table_mode: str, paths: list[Path], directory: Path) -> dict[str, int]:
    benchmark = _Benchmark(paths)
    adapter, connection = _open_locally(engine, table_mode, benchmark, directory)
    load = adapter.load_data if table_mode == "native" else adapter.create_external_tables
    return load(benchmark, connection, directory)[0]


ENGINES = pytest.mark.parametrize("engine", ["duckdb", "polars", "datafusion"])
LOCAL_READERS = pytest.mark.parametrize("engine", ["duckdb", "polars", "datafusion", "datafusion-csv"])
MODES = pytest.mark.parametrize("table_mode", ["native", "external"])


@ENGINES
@MODES
def test_a_repeated_path_is_refused(tmp_path: Path, engine: str, table_mode: str) -> None:
    source = _parquet(tmp_path / "orders.parquet")
    (tmp_path / "a").mkdir()
    respelled = tmp_path / "a" / ".." / "orders.parquet"

    with pytest.raises(ValueError, match=REPEATED):
        _load_locally(engine, table_mode, [source, respelled], tmp_path)


@ENGINES
@MODES
def test_shards_and_equal_names_in_different_folders_load(tmp_path: Path, engine: str, table_mode: str) -> None:
    paths = [
        _parquet(tmp_path / "orders_1.parquet", 1),
        _parquet(tmp_path / "orders_2.parquet", 0),
        _parquet(tmp_path / "a" / "part-0.parquet", 2),
        _parquet(tmp_path / "b" / "part-0.parquet", 4),
    ]

    assert _load_locally(engine, table_mode, paths, tmp_path) == {"orders": 7}


def _csv(path: Path, *rows: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    return _text(path, "".join(f"{row}\n" for row in rows))


@LOCAL_READERS
@pytest.mark.parametrize("extra", ["missing.parquet", "empty.parquet", "orders.csv", "orders.vortex"])
@pytest.mark.parametrize("parquet_first", [True, False])
def test_local_external_mode_refuses_a_file_it_would_leave_out(
    tmp_path: Path, engine: str, extra: str, parquet_first: bool
) -> None:
    source = _parquet(tmp_path / "orders.parquet")
    (tmp_path / "empty.parquet").touch()
    _csv(tmp_path / "orders.csv", 7)
    _text(tmp_path / "orders.vortex")
    paths = [source, tmp_path / extra]
    left_out = extra if parquet_first or extra in ("missing.parquet", "empty.parquet") else source.name

    with pytest.raises(ConfigurationError, match=rf"'orders'.*{left_out}"):
        _load_locally(engine, "external", paths if parquet_first else paths[::-1], tmp_path)


@LOCAL_READERS
def test_local_external_mode_refuses_delimited_files_with_different_delimiters(tmp_path: Path, engine: str) -> None:
    paths = [_csv(tmp_path / "orders.csv", 1), _csv(tmp_path / "orders.tbl", 2)]

    with pytest.raises(ConfigurationError, match=r"'orders'.*orders\.tbl"):
        _load_locally(engine, "external", paths, tmp_path)


@LOCAL_READERS
@pytest.mark.parametrize("name", ["part-1.csv", "part-1.vortex", "notes.txt", "year=2024/part-1.parquet"])
def test_local_external_mode_refuses_a_folder_holding_a_file_it_would_leave_out(
    tmp_path: Path, engine: str, name: str
) -> None:
    folder = tmp_path / "orders"
    _parquet(folder / "part-0.parquet")
    _csv(folder / name, 7)

    with pytest.raises(ConfigurationError, match=rf"'orders'.*{name.partition('/')[0]}"):
        _load_locally(engine, "external", [folder], tmp_path)


@LOCAL_READERS
def test_local_external_mode_refuses_a_folder_listed_with_its_own_file(tmp_path: Path, engine: str) -> None:
    folder = tmp_path / "orders"
    shard = _parquet(folder / "orders.parquet")

    for paths in ([folder, shard], [shard, folder]):
        with pytest.raises(ValueError, match=REPEATED):
            _load_locally(engine, "external", paths, tmp_path)


@LOCAL_READERS
def test_local_external_mode_reads_every_file_of_a_plain_folder(tmp_path: Path, engine: str) -> None:
    _parquet(tmp_path / "a" / "part-0.parquet", 2)
    _parquet(tmp_path / "a" / "part-1.parquet", 0)
    _csv(tmp_path / "b" / "part-0.csv", 1, 2, 3)
    for sidecar in ("_SUCCESS", ".part-0.parquet.crc"):
        _text(tmp_path / "a" / sidecar)
    extra = _parquet(tmp_path / "c" / "part-0.parquet", 4)

    assert _load_locally(engine, "external", [tmp_path / "a", extra], tmp_path) == {"orders": 6}
    assert _load_locally(engine, "external", [tmp_path / "b"], tmp_path) == {"orders": 3}


@LOCAL_READERS
def test_local_external_mode_refuses_an_empty_folder(tmp_path: Path, engine: str) -> None:
    folder = tmp_path / "orders"
    folder.mkdir()

    with pytest.raises(ConfigurationError, match="'orders'.*holds no data files"):
        _load_locally(engine, "external", [folder], tmp_path)


@LOCAL_READERS
def test_local_external_mode_reads_only_the_listed_delimited_files(tmp_path: Path, engine: str) -> None:
    shards = [_csv(tmp_path / "a" / "orders_1.csv", 1), _csv(tmp_path / "a" / "orders_2.csv", 2)]
    _csv(tmp_path / "a" / "orders_3.csv", 3)
    elsewhere = _csv(tmp_path / "b" / "orders_1.csv", 4, 5)
    bracketed = _csv(tmp_path / "b" / "orders[1].csv", 6)

    assert _load_locally(engine, "external", shards, tmp_path) == {"orders": 2}
    assert _load_locally(engine, "external", [*shards, elsewhere], tmp_path) == {"orders": 4}
    assert _load_locally(engine, "external", [bracketed], tmp_path) == {"orders": 1}


@LOCAL_READERS
def test_local_external_mode_reads_parquet_with_brackets_in_its_name(tmp_path: Path, engine: str) -> None:
    source = _parquet(tmp_path / "orders[1].parquet", 3)

    assert _load_locally(engine, "external", [source], tmp_path) == {"orders": 3}


@pytest.mark.parametrize("engine", ["duckdb", "polars"])
def test_external_parquet_shards_with_a_number_after_the_extension_load(tmp_path: Path, engine: str) -> None:
    shards = [_parquet(tmp_path / f"orders.parquet.{index}", index) for index in (1, 2)]

    assert _load_locally(engine, "external", shards, tmp_path) == {"orders": 3}


@LOCAL_READERS
def test_a_refused_table_stops_the_run_before_any_table_exists(tmp_path: Path, engine: str) -> None:
    good, bad = _parquet(tmp_path / "customer.parquet"), _parquet(tmp_path / "orders.parquet")
    benchmark = _Benchmark([bad, tmp_path / "missing.parquet"])
    benchmark.tables = {"customer": [good], **benchmark.tables}
    adapter, connection = _open_locally(engine, "external", benchmark, tmp_path)

    with pytest.raises(ConfigurationError, match=r"'orders'.*missing\.parquet"):
        adapter.create_external_tables(benchmark, connection, tmp_path)

    if engine == "polars":
        assert connection.get_table("customer") is None
        return
    query = connection.execute if engine == "duckdb" else connection.sql
    with pytest.raises(Exception, match="customer"):
        query("SELECT * FROM customer")


LOCAL_ADAPTERS = {
    "duckdb": lambda _: DuckDBAdapter(database_path=":memory:"),
    "motherduck": lambda _: MotherDuckAdapter(token="token", database="db"),
    "hardcharger": lambda _: HardchargerAdapter(dry_run=True, schema="bench"),
    "polars": lambda directory: PolarsAdapter(working_dir=str(directory)),
    "datafusion": lambda directory: DataFusionAdapter(working_dir=str(directory)),
}


@pytest.mark.parametrize("platform", list(LOCAL_ADAPTERS))
@pytest.mark.parametrize("source", ["mixed folder", "folder and its file", "mixed files", "missing file"])
def test_every_local_adapter_refuses_an_inexact_list_before_using_its_connection(
    tmp_path: Path, platform: str, source: str
) -> None:
    parquet = _parquet(tmp_path / "clean" / "orders.parquet")
    text = _csv(tmp_path / "mixed" / "orders.csv", 1)
    _parquet(text.with_name("orders.parquet"))
    paths = {
        "mixed folder": [text.parent],
        "folder and its file": [parquet.parent, parquet],
        "mixed files": [parquet, text],
        "missing file": [parquet, tmp_path / "missing.parquet"],
    }[source]
    adapter = LOCAL_ADAPTERS[platform](tmp_path / "work")
    adapter.table_mode = "external"
    connection = MagicMock()

    with pytest.raises((ConfigurationError, ValueError), match="'orders'"):
        adapter.create_external_tables(_Benchmark(paths), connection, tmp_path)

    assert not connection.mock_calls


def test_native_mode_reads_an_empty_text_shard(tmp_path: Path) -> None:
    paths = [_text(tmp_path / "orders.tbl.1", "1\n2\n"), _text(tmp_path / "orders.tbl.2", "")]

    assert _load_locally("duckdb", "native", paths, tmp_path) == {"orders": 2}


def test_a_folder_file_matching_two_patterns_is_read_once(tmp_path: Path) -> None:
    folder = tmp_path / "orders"
    folder.mkdir()
    shard = _text(folder / "orders.tbl.csv", "1\n2\n")

    assert _load_locally("duckdb", "native", [folder], tmp_path) == {"orders": 2}
    with pytest.raises(ValueError, match=r"'orders'.*orders\.tbl\.csv.*more than once"):
        _load_locally("duckdb", "native", [folder, shard], tmp_path)


def _write_manifest(directory: Path, paths: list[str]) -> None:
    entries = [{"path": path, "size_bytes": 1, "row_count": 2} for path in paths]
    manifest = {
        "version": 2,
        "benchmark": "bench",
        "scale_factor": 1,
        "format_preference": ["parquet"],
        "tables": {"orders": {"formats": {"parquet": entries}}},
    }
    (directory / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


@pytest.mark.parametrize("platform", ["duckdb", "polars", "motherduck", "snowpark-connect", "bigquery"])
def test_an_edited_manifest_with_a_repeated_path_is_refused(tmp_path: Path, platform: str) -> None:
    _parquet(tmp_path / "orders.parquet")
    resolver = DataSourceResolver(platform_name=platform)
    benchmark = SimpleNamespace(tables={})

    _write_manifest(tmp_path, ["orders.parquet"])
    assert resolver.resolve(benchmark, tmp_path).tables == {"orders": [tmp_path / "orders.parquet"]}

    _write_manifest(tmp_path, ["orders.parquet", "./orders.parquet"])
    with pytest.raises(ValueError, match=REPEATED):
        resolver.resolve(benchmark, tmp_path)


@pytest.mark.parametrize("platform", ["motherduck", "snowpark-connect"])
def test_parquet_loaders_refuse_a_repeated_path(tmp_path: Path, platform: str) -> None:
    _parquet(tmp_path / "orders.parquet")
    _write_manifest(tmp_path, ["orders.parquet", "orders.parquet"])

    with pytest.raises(ValueError, match=REPEATED):
        parquet_loader_files(platform, tmp_path, ["orders"])


class _Cloud:
    def __init__(self) -> None:
        self.uploads: dict[str, list[Path]] = {}
        self.statements: list[str] = []

    def execute(self, sql: str, *_: Any) -> list[tuple[int]]:
        self.statements.append(" ".join(sql.split()))
        return [(1,)]

    def fetchone(self) -> tuple[int]:
        return (1,)

    def cursor(self) -> _Cloud:
        return self

    def close(self) -> None:
        pass

    def list_tables(self, _dataset: Any) -> list[Any]:
        return []

    def dataset(self, *_: Any, **__: Any) -> None:
        return None

    def query(self, sql: str) -> MagicMock:
        self.execute(sql)
        return MagicMock()

    def upload(self, _staging: Any, _benchmark: Any, *, root_uri: str, tables: dict[str, Any], **_: Any) -> Any:
        self.uploads.update({table: [path for path, _ in files] for table, files in tables.items()})
        return {table: f"{root_uri}/0123456789abcdef/{table}/" for table in tables}, {}, True


def _adapter(adapter_class: type, paths: list[Any], **attributes: Any) -> Any:
    adapter = object.__new__(adapter_class)
    defaults = {
        "external_format": None,
        "requested_table_format": None,
        "force_upload": False,
        "table_mode": "external",
        "logger": logging.getLogger(__name__),
        "validate_external_table_requirements": lambda: None,
        "refuse_to_replace_real_tables": lambda *_: None,
        "_resolve_data_files": lambda *_: SimpleNamespace(tables={"orders": paths}),
    }
    adapter.__dict__.update(defaults | attributes)
    return adapter


def _athena(paths: list[Any]) -> Any:
    return _adapter(
        athena.AthenaAdapter,
        paths,
        database="bench",
        s3_bucket="b",
        s3_prefix="p",
        _resolve_data_files=lambda *_: {"orders": paths},
        _refuse_to_replace_managed_athena_tables=lambda *_: set(),
        _get_s3_client=MagicMock(),
        _build_external_table_statements=lambda *_: {"orders": "CREATE EXTERNAL TABLE orders"},
    )


def _synapse(paths: list[Any]) -> Any:
    return _adapter(
        azure_synapse.AzureSynapseAdapter,
        paths,
        schema="dbo",
        container="c",
        storage_path="p",
        _refuse_foreign_external_sources=lambda *_: None,
        _setup_external_table_primitives=lambda cursor: (
            cursor.execute("CREATE EXTERNAL DATA SOURCE s") and ("source", "format")
        ),
        _blob_container_client=MagicMock(),
        _build_external_column_definitions=lambda *_: "[id] INT",
    )


def _redshift(paths: list[Any]) -> Any:
    return _adapter(
        redshift.RedshiftAdapter,
        paths,
        external_table_action="create",
        external_schema="ext",
        s3_bucket="b",
        s3_prefix="p",
        _resolve_data_files=lambda *_: {"orders": paths},
        _get_expected_tables=lambda _: ["orders"],
        _create_s3_client=MagicMock(),
        _managed_glue_database=lambda cursor: cursor.execute("CREATE EXTERNAL SCHEMA ext") and "glue",
        _external_tables=lambda _: {},
        _confirm_registration=lambda *_: None,
        _count_external_tables=lambda *_: {"orders": 1},
        _check_external_rows=lambda *_: ([], []),
        _create_external_table=lambda cursor, *_: cursor.execute("CREATE EXTERNAL TABLE orders"),
        _build_external_column_definitions=lambda *_: "id INT",
    )


def _bigquery(paths: list[Any]) -> Any:
    return _adapter(
        bigquery.BigQueryAdapter,
        paths,
        dataset_id="d",
        project_id="p",
        storage_bucket="b",
        storage_prefix="x",
        biglake_connection=None,
        _resolve_data_files=lambda *_: {"orders": paths},
        _create_storage_bucket=MagicMock(),
        _get_table_row_count=lambda *_: 1,
    )


def _clickhouse(paths: list[Any]) -> Any:
    adapter = clickhouse_cloud.ClickHouseCloudAdapter(host="h", password="p", s3_staging_url="s3://bucket/bench/")
    adapter.table_mode, adapter.s3_region = "external", "us-east-1"
    adapter._refuse_unreplaceable_views = lambda *_: None
    return adapter


CLOUD_ADAPTERS = {
    "athena": (athena, _athena),
    "synapse": (azure_synapse, _synapse),
    "redshift": (redshift, _redshift),
    "bigquery": (bigquery, _bigquery),
    "clickhouse": (clickhouse_cloud, _clickhouse),
}


def _create_in_cloud(monkeypatch: pytest.MonkeyPatch, platform: str, paths: list[Any], directory: Path) -> _Cloud:
    module, build = CLOUD_ADAPTERS[platform]
    cloud = _Cloud()
    monkeypatch.setattr(module, "upload_benchmark_tables", cloud.upload)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "id")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    try:
        build(paths).create_external_tables(_Benchmark(paths), cloud, directory)
    except (ConfigurationError, ValueError):
        assert not cloud.uploads
        assert not cloud.statements
        raise
    return cloud


CLOUD = pytest.mark.parametrize("platform", list(CLOUD_ADAPTERS))


@CLOUD
@pytest.mark.parametrize("extra", ["missing.parquet", "empty.parquet", "orders.tbl"])
def test_cloud_external_mode_refuses_a_file_it_would_leave_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str, extra: str
) -> None:
    source = _parquet(tmp_path / "orders.parquet")
    (tmp_path / "empty.parquet").touch()
    _text(tmp_path / "orders.tbl")

    with pytest.raises(ConfigurationError, match=rf"'orders'.*{extra}"):
        _create_in_cloud(monkeypatch, platform, [source, tmp_path / extra], tmp_path)


@CLOUD
def test_cloud_external_mode_uploads_every_shard_and_a_table_without_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    shards = [_parquet(tmp_path / f"orders_{index}.parquet", index) for index in range(3)]

    assert _create_in_cloud(monkeypatch, platform, shards, tmp_path).uploads == {"orders": shards}
    assert _create_in_cloud(monkeypatch, platform, shards[:1], tmp_path).uploads == {"orders": shards[:1]}


@pytest.mark.parametrize(
    ("kept", "ignored"),
    [
        ("orders.parquet", "s3://data/orders_1.parquet"),
        ("s3://data/orders.parquet", "gs://data/orders_1.parquet"),
        ("s3://data/orders.parquet", "s3://data/orders.csv"),
        ("s3://data/orders/metadata/v1.metadata.json", "s3://data/orders_old/part-0.parquet"),
    ],
)
def test_clickhouse_cloud_refuses_uris_it_would_leave_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kept: str, ignored: str
) -> None:
    source = kept if "://" in kept else _parquet(tmp_path / kept)

    with pytest.raises(ConfigurationError, match=rf"'orders'.*{ignored}"):
        _create_in_cloud(monkeypatch, "clickhouse", [ignored, source], tmp_path)


def test_clickhouse_cloud_reads_an_iceberg_table_listed_with_its_own_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = "s3://data/orders"
    paths = [f"{root}/data/part-0.parquet", f"{root}/metadata/v1.metadata.json"]

    cloud = _create_in_cloud(monkeypatch, "clickhouse", paths, tmp_path)

    assert f"iceberg('{root}/'" in cloud.statements[0]
