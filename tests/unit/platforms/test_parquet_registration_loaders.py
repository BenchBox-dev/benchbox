from __future__ import annotations

import importlib
import io
import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

import benchbox.platforms.gizmosql as gizmosql_module
import benchbox.platforms.pg_mooncake as pg_mooncake_module
import benchbox.platforms.postgresql as postgresql_module
import benchbox.platforms.questdb as questdb_module
import benchbox.platforms.snowpark_connect as snowpark_module
import benchbox.platforms.timescaledb as timescaledb_module
from benchbox.core.platform_registry import _OPTIONAL_ADAPTERS
from benchbox.core.runner.runner import _resolve_lifecycle_table_format
from benchbox.platforms.base.format_capabilities import (
    PLATFORM_FORMAT_PREFERENCES,
    get_supported_formats,
    normalize_platform_key,
)
from benchbox.utils.datagen_manifest import DataGenerationManifest
from tests.utilities.gizmosql_fakes import FakeDriver, FakeGizmoSQLServer
from tests.utilities.optional_engines import pyspark_skip_reason, pyspark_usable
from tests.utilities.session_isolation import own_environment

pytestmark = [pytest.mark.unit, pytest.mark.medium]

SCHEMA = pa.schema(
    [
        ("id", pa.int64()),
        ("name", pa.string()),
        ("amount", pa.decimal128(15, 2)),
        ("day", pa.date32()),
        ("flag", pa.bool_()),
    ]
)
ROWS = {
    "id": [1, 2, 3, 4],
    "name": ["a,b|c\td", 'say "hi"', "line1\nline2", ""],
    "amount": [Decimal("1.50"), Decimal("-0.01"), None, Decimal("1234567.89")],
    "day": [date(1995, 3, 11), None, date(1970, 1, 1), date(2000, 2, 29)],
    "flag": [True, False, None, True],
}
NAMES = list(ROWS)
RECORDS = list(zip(*ROWS.values(), strict=True))
QUOTED_HEADER = b'"id","name","amount","day","flag"\n'


class Benchmark:
    name = "tpch"

    def __init__(self, paths: list[Path]) -> None:
        self.tables = {"title": paths}

    def get_schema(self) -> dict[str, dict]:
        return {"title": {}}


def _write_parts(directory: Path) -> list[Path]:
    table = pa.table(ROWS, schema=SCHEMA)
    (directory / "title").mkdir()
    paths = [directory / "title" / "part-00000.parquet", directory / "title" / "part-00001.parquet"]
    for path, offset in zip(paths, (0, 2), strict=True):
        pq.write_table(table.slice(offset, 2), path)
    return paths


@pytest.fixture
def title(tmp_path: Path) -> Benchmark:
    return Benchmark(_write_parts(tmp_path))


def _write_manifest(directory: Path, paths: list[Path]) -> None:
    manifest = DataGenerationManifest(output_dir=directory, benchmark="tpch", scale_factor=0.01)
    for path in paths:
        manifest.add_entry("title", path, row_count=2, format="parquet")
    manifest.write()


def _request_parquet(adapter):
    adapter.requested_table_format = "parquet"
    assert "parquet" in get_supported_formats(adapter.platform_name, platform_config=adapter.platform_config)
    return adapter


def test_doris_stream_loads_the_parquet_bytes(title: Benchmark, tmp_path: Path) -> None:
    from benchbox.platforms.doris import DorisAdapter

    adapter = _request_parquet(DorisAdapter(database="test_db"))
    uploads = []

    def put(url, **kwargs):
        body = kwargs["data"]
        uploads.append((kwargs["headers"], body.read() if hasattr(body, "read") else b"".join(body)))
        response = Mock(status_code=200, headers={})
        response.json.return_value = {"Status": "Success", "NumberLoadedRows": 2}
        response.text = json.dumps(response.json.return_value)
        return response

    with patch("benchbox.platforms.doris._requests") as requests:
        requests.put.side_effect = put
        stats, _, _ = adapter.load_data(title, MagicMock(), tmp_path)

    assert stats == {"title": 4}
    assert [headers["format"] for headers, _ in uploads] == ["parquet", "parquet"]
    assert pa.concat_tables(pq.read_table(io.BytesIO(payload)) for _, payload in uploads).to_pydict() == ROWS


def test_starrocks_stream_loads_parquet_rows_as_csv(
    title: Benchmark, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchbox.platforms.starrocks import StarRocksAdapter, _dependencies

    with patch("benchbox.platforms.starrocks.adapter.check_platform_dependencies", return_value=(True, [])):
        adapter = _request_parquet(StarRocksAdapter(host="sr-host", database="bench"))
    uploads = []

    def put(url, **kwargs):
        body = kwargs["data"]
        uploads.append((kwargs["headers"], body.read() if hasattr(body, "read") else b"".join(body)))
        return SimpleNamespace(
            status_code=200, text=json.dumps({"Status": "Success", "NumberLoadedRows": 2}), headers={}
        )

    monkeypatch.setattr(_dependencies, "requests", SimpleNamespace(put=put, ConnectionError=ConnectionError))
    connection = MagicMock()
    connection.cursor.return_value.fetchone.return_value = (2,)

    stats, _, _ = adapter.load_data(title, connection, tmp_path)

    assert stats == {"title": 4}
    assert {headers["columns"] for headers, _ in uploads} == {"`id`,`name`,`amount`,`day`,`flag`"}
    assert b"".join(payload for _, payload in uploads) == (
        b'1,"a,b|c\td",1.50,1995-03-11,true\n2,"say ""hi""",-0.01,,false\n'
        b'3,"line1\nline2",,1970-01-01,\n4,"",1234567.89,2000-02-29,true\n'
    )


def test_singlestore_loads_parquet_rows_as_escaped_text(
    title: Benchmark, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchbox.platforms.singlestore import SingleStoreAdapter

    monkeypatch.setattr("benchbox.platforms.singlestore._s2", MagicMock(__version__="1.0.0"))
    adapter = _request_parquet(SingleStoreAdapter())
    loaded = []

    def capture(connection, table_name, load_path, clauses):
        loaded.append((table_name, Path(load_path).read_bytes()))
        return 2

    with (
        patch.object(adapter, "_execute_load_data", side_effect=capture),
        patch.object(adapter, "optimize_table"),
        patch.object(adapter, "analyze_table"),
    ):
        stats, _, _ = adapter.load_data(title, MagicMock(), tmp_path)

    assert stats == {"title": 4}
    assert loaded == [
        ("title", b'1\ta,b|c\\td\t1.50\t1995-03-11\t1\n2\tsay "hi"\t-0.01\t\\N\t0\n'),
        ("title", b"3\tline1\\nline2\t\\N\t1970-01-01\t\\N\n4\t\t1234567.89\t2000-02-29\t1\n"),
    ]


def test_questdb_rest_imports_parquet_rows_as_csv(
    title: Benchmark, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchbox.platforms.questdb import QuestDBAdapter

    monkeypatch.setattr(questdb_module, "psycopg", Mock(__version__="3.1.0"))
    adapter = _request_parquet(QuestDBAdapter())
    monkeypatch.setattr(adapter, "_import_schema", lambda *args, **kwargs: None)
    monkeypatch.setattr(adapter, "_unpatterned_timestamp_columns", lambda *args, **kwargs: [])
    imported = []

    def post(url, **kwargs):
        imported.append(kwargs["files"]["data"][1].read())
        response = Mock(text="Rows imported: 2")
        return response

    monkeypatch.setattr(questdb_module, "_http_post", post)
    connection = MagicMock()
    connection.execute.return_value.fetchone.return_value = (2,)

    stats, _, _ = adapter.load_data(title, connection, tmp_path)

    assert stats == {"title": 4}
    assert imported == [
        QUOTED_HEADER + b'1,"a,b|c\td",1.50,1995-03-11,true\n2,"say ""hi""",-0.01,,false\n',
        QUOTED_HEADER + b'3,"line1\nline2",,1970-01-01,\n4,"",1234567.89,2000-02-29,true\n',
    ]


def test_gizmosql_ingests_parquet_as_arrow_batches(
    title: Benchmark, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchbox.platforms.gizmosql import GizmoSQLAdapter

    server = FakeGizmoSQLServer(arrow_schema=SCHEMA)
    respond = server.respond
    monkeypatch.setattr(
        server, "respond", lambda sql, parameters: [] if sql.endswith("LIMIT 0") else respond(sql, parameters)
    )
    monkeypatch.setattr(gizmosql_module, "load_gizmosql_driver", lambda: FakeDriver(server))
    adapter = _request_parquet(GizmoSQLAdapter(host="gizmo.example.com", username="bench", password="pw"))
    connection = adapter.create_connection()

    stats, _, _ = adapter.load_data(title, connection, tmp_path)

    assert stats == {"title": 4}
    assert pa.Table.from_batches(server.ingested["title"]).to_pydict() == ROWS


def test_motherduck_inserts_the_parquet_rows(tmp_path: Path) -> None:
    duckdb = pytest.importorskip("duckdb")
    from benchbox.platforms.motherduck import MotherDuckAdapter

    _write_manifest(tmp_path, _write_parts(tmp_path))
    adapter = _request_parquet(MotherDuckAdapter(token="token"))
    connection = duckdb.connect()
    connection.execute("CREATE TABLE title (id BIGINT, name VARCHAR, amount DECIMAL(15,2), day DATE, flag BOOLEAN)")
    connection.execute("CREATE TABLE benchbox_database_marker (id BIGINT)")

    stats, _, _ = adapter.load_data(SimpleNamespace(tables={}), connection, tmp_path)

    assert stats == {"title": 4}
    assert connection.execute("SELECT * FROM title ORDER BY id").fetchall() == RECORDS


@pytest.mark.parametrize(
    "module_name, class_name",
    [
        ("timescaledb", "TimescaleDBAdapter"),
        ("paradedb", "ParadeDBAdapter"),
        ("citus", "CitusAdapter"),
        ("cedardb", "CedarDBAdapter"),
    ],
)
def test_postgres_family_copies_parquet_rows_as_csv(
    title: Benchmark, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module_name: str, class_name: str
) -> None:
    psycopg = Mock(__version__="3.1.0")
    monkeypatch.setattr(postgresql_module, "psycopg", psycopg)
    monkeypatch.setattr(timescaledb_module, "psycopg", psycopg)
    module = __import__(f"benchbox.platforms.{module_name}", fromlist=[class_name])
    adapter = _request_parquet(getattr(module, class_name)(schema="public"))
    cursor = MagicMock()
    cursor.fetchone.return_value = (2,)
    connection = Mock()
    connection.cursor.return_value = cursor
    written = []

    def copy(statement):
        context = MagicMock()
        context.__enter__.return_value.write.side_effect = lambda data: written.append(bytes(data))
        context.statement = statement
        return context

    cursor.copy.side_effect = copy

    stats, _, _ = adapter.load_data(title, connection, tmp_path)

    assert stats == {"title": 2}
    assert "FORMAT csv" in str(cursor.copy.call_args.args[0])
    assert b"".join(written) == (
        QUOTED_HEADER
        + b'"1","a,b|c\td","1.50","1995-03-11","true"\n"2","say ""hi""","-0.01",,"false"\n'
        + b'"3","line1\nline2",,"1970-01-01",\n"4","","1234567.89","2000-02-29","true"\n'
    )


def test_dask_loads_the_parquet_values_through_the_resolver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("dask.dataframe")
    from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter

    own_environment(monkeypatch, ["MALLOC_TRIM_THRESHOLD_", "PYTHONHASHSEED", "__DASK_PARENT_PID"])
    _write_manifest(tmp_path, _write_parts(tmp_path))
    adapter = _request_parquet(DaskDataFrameAdapter(working_dir=tmp_path))
    try:
        context = adapter.create_context()
        stats = adapter.load_tables_from_data_source(context, tmp_path)
        frame = context.get_table("title").native.compute().sort_values("id").reset_index(drop=True)
    finally:
        adapter.close()

    assert stats == {"title": 4}
    assert frame["id"].tolist() == ROWS["id"]
    assert frame["name"].tolist() == ROWS["name"]
    assert frame["amount"].fillna(0).tolist() == [Decimal(str(value or 0)) for value in ROWS["amount"]]
    assert frame["amount"].isna().tolist() == [value is None for value in ROWS["amount"]]
    assert [None if pd.isna(value) else pd.Timestamp(value).date() for value in frame["day"]] == ROWS["day"]
    assert [None if pd.isna(value) else bool(value) for value in frame["flag"]] == ROWS["flag"]


def _create_table(execute, types: str, suffix: str = "") -> None:
    columns = ", ".join(f"{name} {kind}" for name, kind in zip(NAMES, types.split(";"), strict=True))
    execute(f"CREATE TABLE title ({columns}){suffix}")
    execute(f"CREATE TABLE benchbox_database_marker (id {types.split(';')[0]}){suffix}")


def test_clickhouse_server_inserts_the_parquet_bytes(title: Benchmark, tmp_path: Path) -> None:
    from benchbox.platforms.clickhouse_server import ClickHouseServerAdapter

    adapter = _request_parquet(ClickHouseServerAdapter())
    inserted = []

    def insert_stream(table, insert_format, chunks, settings, columns=None):
        inserted.append((table, insert_format, pq.read_table(io.BytesIO(b"".join(chunks)))))
        return inserted[-1][2].num_rows

    with patch.object(adapter, "_settle_background_merges"):
        stats, _, _ = adapter.load_data(title, MagicMock(insert_stream=insert_stream), tmp_path)

    assert stats == {"title": 4}
    assert [entry[:2] for entry in inserted] == [("title", "Parquet"), ("title", "Parquet")]
    assert pa.concat_tables(entry[2] for entry in inserted).to_pydict() == ROWS


def test_clickhouse_local_loads_the_parquet_rows(title: Benchmark, tmp_path: Path) -> None:
    pytest.importorskip("chdb")
    from benchbox.platforms.clickhouse_local import ClickHouseLocalAdapter

    adapter = _request_parquet(ClickHouseLocalAdapter(database_path=str(tmp_path / "chdb")))
    connection = adapter.create_connection()
    try:
        _create_table(
            connection.execute,
            "Int64;String;Nullable(Decimal(15,2));Nullable(Date32);Nullable(Bool)",
            " ENGINE = MergeTree ORDER BY id",
        )
        stats, _, _ = adapter.load_data(title, connection, tmp_path)
        loaded = connection.execute(
            "SELECT id, name, toString(amount), toString(day), toString(flag) FROM title ORDER BY id"
        )
    finally:
        adapter.close_connection(connection)

    assert stats == {"title": 4}
    assert [tuple(row) for row in loaded] == [
        (1, "a,b|c\td", "1.5", "1995-03-11", "true"),
        (2, 'say "hi"', "-0.01", None, "false"),
        (3, "line1\nline2", None, "1970-01-01", None),
        (4, "", "1234567.89", "2000-02-29", "true"),
    ]


def test_ducklake_loads_the_parquet_rows(title: Benchmark, tmp_path: Path) -> None:
    pytest.importorskip("duckdb")
    from benchbox.platforms.ducklake import DuckLakeAdapter

    adapter = _request_parquet(
        DuckLakeAdapter(metadata_path=str(tmp_path / "catalog.ducklake"), data_path=str(tmp_path / "lake"))
    )
    connection = adapter.create_connection()
    try:
        _create_table(connection.execute, "BIGINT;VARCHAR;DECIMAL(15,2);DATE;BOOLEAN")
        stats, _, _ = adapter.load_data(title, connection, tmp_path)
        loaded = connection.execute("SELECT * FROM title ORDER BY id").fetchall()
    finally:
        adapter.close_connection(connection)

    assert stats == {"title": 4}
    assert loaded == RECORDS


@pytest.mark.skipif(not pyspark_usable(), reason=pyspark_skip_reason() or "PySpark is usable")
@pytest.mark.xdist_group("pyspark")
@pytest.mark.usefixtures("spark_runtime_environment", "pyspark_test_environment")
@pytest.mark.parametrize(
    "module_name, class_name", [("pyspark", "PySparkSQLAdapter"), ("velox", "VeloxAdapter")], ids=["pyspark", "velox"]
)
def test_spark_loaders_load_the_parquet_rows(
    title: Benchmark, tmp_path: Path, module_name: str, class_name: str
) -> None:
    from pyspark.sql import SparkSession

    module = __import__(f"benchbox.platforms.{module_name}", fromlist=[class_name])
    adapter = _request_parquet(getattr(module, class_name)())
    spark = (
        SparkSession.builder.master("local[1]")
        .appName("benchbox-parquet-loader")
        .config("spark.sql.warehouse.dir", str(tmp_path / "warehouse"))
        .config("spark.ui.enabled", "false")
        .getOrCreate()
    )
    try:
        spark.sql(f"CREATE DATABASE bb_parquet_loader LOCATION '{tmp_path / 'database'}'")
        spark.sql("USE bb_parquet_loader")
        _create_table(spark.sql, "BIGINT;STRING;DECIMAL(15,2);DATE;BOOLEAN", " USING PARQUET")
        stats, _, _ = adapter.load_data(title, spark, tmp_path)
        loaded = [tuple(row) for row in spark.sql("SELECT * FROM title ORDER BY id").collect()]
    finally:
        spark.sql("DROP DATABASE IF EXISTS bb_parquet_loader CASCADE")
        spark.stop()

    assert stats == {"title": 4}
    assert loaded == RECORDS


def test_starburst_inserts_the_parquet_rows(title: Benchmark, tmp_path: Path) -> None:
    pytest.importorskip("trino")
    from benchbox.platforms.starburst import StarburstAdapter

    adapter = _request_parquet(
        StarburstAdapter(host="example.galaxy.starburst.io", username="user/role", password="pw", catalog="bench")
    )
    types = ["bigint", "varchar", "decimal(15,2)", "date", "boolean"]
    inserted = []
    cursor = MagicMock()

    def execute(sql: str) -> None:
        if sql.startswith("SHOW TABLES"):
            cursor.fetchall.return_value = [("title",), ("benchbox_database_marker",)]
            return
        if sql.startswith("DESCRIBE"):
            cursor.fetchall.return_value = list(zip(NAMES, types, strict=True))
            return
        literal = sql.split("json_parse('", 1)[1].rsplit("') AS ARRAY", 1)[0]
        inserted.extend(json.loads(literal.replace("''", "'")))
        cursor.fetchall.return_value = []

    cursor.execute.side_effect = execute

    stats, _, _ = adapter.load_data(title, MagicMock(cursor=lambda: cursor), tmp_path)

    assert stats == {"title": 4}
    assert inserted == [
        ["1", "a,b|c\td", "1.50", "1995-03-11", "true"],
        ["2", 'say "hi"', "-0.01", None, "false"],
        ["3", "line1\nline2", None, "1970-01-01", None],
        ["4", "", "1234567.89", "2000-02-29", "true"],
    ]


def test_pg_mooncake_copies_parquet_rows_as_csv(
    title: Benchmark, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    psycopg = Mock(__version__="3.1.0")
    monkeypatch.setattr(postgresql_module, "psycopg", psycopg)
    monkeypatch.setattr(pg_mooncake_module, "psycopg", psycopg)
    adapter = _request_parquet(pg_mooncake_module.PgMooncakeAdapter())
    cursor = MagicMock()
    cursor.fetchone.return_value = (4,)
    written = []

    def copy(statement):
        context = MagicMock()
        context.__enter__.return_value.write.side_effect = lambda data: written.append(bytes(data))
        return context

    cursor.copy.side_effect = copy

    stats, _, _ = adapter.load_data(title, Mock(cursor=Mock(return_value=cursor)), tmp_path)

    assert stats == {"title": 4}
    assert b"".join(written) == (
        QUOTED_HEADER
        + b'"1","a,b|c\td","1.50","1995-03-11","true"\n"2","say ""hi""","-0.01",,"false"\n'
        + b'"3","line1\nline2",,"1970-01-01",\n"4","","1234567.89","2000-02-29","true"\n'
    )


def test_snowpark_connect_saves_the_parquet_rows(
    title: Benchmark, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(snowpark_module, "SNOWPARK_AVAILABLE", True)
    _write_manifest(tmp_path, title.tables["title"])
    adapter = _request_parquet(
        snowpark_module.SnowparkConnectAdapter(
            account="account", user="user", password="pw", compute_resource="WH", database="BENCH"
        )
    )
    staged, saved = [], {}

    def sql(statement: str):
        result = []
        if statement.startswith("PUT file://"):
            staged.append(pq.read_table(statement.removeprefix("PUT file://").split(" @~/")[0]))
        elif statement.startswith("SELECT COUNT(*) FROM"):
            result = [(saved[statement.rsplit(" ", 1)[1]].num_rows,)]
        return SimpleNamespace(collect=lambda: result)

    session = MagicMock(sql=sql)
    session.read.parquet.return_value.write.mode.return_value.save_as_table.side_effect = lambda table: saved.update(
        {table: pa.concat_tables(staged)}
    )

    stats, _, _ = adapter.load_data(title, session, tmp_path)

    assert stats == {"title": 4}
    assert saved["title"].to_pydict() == ROWS
    session.read.parquet.assert_called_once_with("@~/title/")


def test_snowpark_connect_parquet_request_says_it_was_not_run_live(caplog: pytest.LogCaptureFixture) -> None:
    adapter = SimpleNamespace(platform_name="SnowparkConnectAdapter")

    assert _resolve_lifecycle_table_format(adapter, {"table_format": "parquet"}, "native") == "parquet"
    assert "not been run against a live account" in caplog.text


NAME_VARIANTS = {
    "clickhouse": [{"deployment_mode": mode} for mode in ("local", "server", "cloud")],
    "firebolt": [{"deployment_mode": mode} for mode in ("core", "cloud")],
    "influxdb": [{"mode": mode} for mode in ("core", "cloud")],
    "databricks-df": [{"execution_mode": mode} for mode in ("sql", "dataframe")],
}
UNRESOLVED_PLATFORMS = {
    "Polars": "no loader test loads Parquet",
}


def test_every_registered_adapter_name_resolves_or_is_excluded() -> None:
    unresolved = set()
    for key, module_path, class_name in _OPTIONAL_ADAPTERS:
        adapter_class = getattr(importlib.import_module(module_path), class_name)
        for attributes in NAME_VARIANTS.get(key, [{}]):
            adapter = object.__new__(adapter_class)
            vars(adapter).update(attributes)
            expected = (
                "clickhouse-cloud" if attributes.get("deployment_mode") == "cloud" and key == "clickhouse" else key
            )
            assert normalize_platform_key(adapter.platform_name) == normalize_platform_key(expected)
            if normalize_platform_key(adapter.platform_name) not in PLATFORM_FORMAT_PREFERENCES:
                unresolved.add(adapter.platform_name)

    assert unresolved == set(UNRESOLVED_PLATFORMS)
