from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

import benchbox.platforms.gizmosql as gizmosql_module
import benchbox.platforms.postgresql as postgresql_module
import benchbox.platforms.questdb as questdb_module
import benchbox.platforms.timescaledb as timescaledb_module
from benchbox.platforms.base.format_capabilities import get_supported_formats
from tests.utilities.gizmosql_fakes import FakeDriver, FakeGizmoSQLServer
from tests.utilities.session_isolation import own_environment

pytestmark = [pytest.mark.unit, pytest.mark.medium]

ROWS = {"id": [1, 2], "name": ["alpha", "beta"]}


class Benchmark:
    name = "tpch"

    def __init__(self, path: Path) -> None:
        self.tables = {"title": [path]}

    def get_schema(self) -> dict[str, dict]:
        return {"title": {}}


@pytest.fixture
def title(tmp_path: Path) -> Benchmark:
    path = tmp_path / "title.parquet"
    pq.write_table(pa.table(ROWS), path)
    return Benchmark(path)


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

    assert stats == {"title": 2}
    headers, payload = uploads[0]
    assert headers["format"] == "parquet"
    assert pq.read_table(io.BytesIO(payload)).to_pydict() == ROWS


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

    assert stats == {"title": 2}
    headers, payload = uploads[0]
    assert headers["columns"] == "`id`,`name`"
    assert payload.decode().splitlines() == ['1,"alpha"', '2,"beta"']


def test_singlestore_loads_parquet_rows_as_escaped_text(
    title: Benchmark, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchbox.platforms.singlestore import SingleStoreAdapter

    monkeypatch.setattr("benchbox.platforms.singlestore._s2", MagicMock(__version__="1.0.0"))
    adapter = _request_parquet(SingleStoreAdapter())
    loaded = []

    def capture(connection, table_name, load_path, clauses):
        loaded.append((table_name, Path(load_path).read_text(encoding="utf-8").splitlines()))
        return 2

    with (
        patch.object(adapter, "_execute_load_data", side_effect=capture),
        patch.object(adapter, "optimize_table"),
        patch.object(adapter, "analyze_table"),
    ):
        stats, _, _ = adapter.load_data(title, MagicMock(), tmp_path)

    assert stats == {"title": 2}
    assert loaded == [("title", ["1\talpha", "2\tbeta"])]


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

    assert stats == {"title": 2}
    assert imported[0].decode().splitlines() == ['"id","name"', '1,"alpha"', '2,"beta"']


def test_gizmosql_ingests_parquet_as_arrow_batches(
    title: Benchmark, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchbox.platforms.gizmosql import GizmoSQLAdapter

    server = FakeGizmoSQLServer(arrow_schema=pa.schema([("id", pa.int64()), ("name", pa.string())]))
    monkeypatch.setattr(gizmosql_module, "load_gizmosql_driver", lambda: FakeDriver(server))
    adapter = _request_parquet(GizmoSQLAdapter(host="gizmo.example.com", username="bench", password="pw"))
    connection = adapter.create_connection()

    stats, _, _ = adapter.load_data(title, connection, tmp_path)

    assert stats == {"title": 2}
    assert pa.Table.from_batches(server.ingested["title"]).to_pydict() == ROWS


def test_motherduck_inserts_the_parquet_rows(tmp_path: Path) -> None:
    duckdb = pytest.importorskip("duckdb")
    from benchbox.platforms.motherduck import MotherDuckAdapter

    pq.write_table(pa.table(ROWS), tmp_path / "title.parquet")
    adapter = _request_parquet(MotherDuckAdapter(token="token"))
    connection = duckdb.connect()
    connection.execute("CREATE TABLE title (id BIGINT, name VARCHAR)")

    stats, _, _ = adapter.load_data(SimpleNamespace(tables={}), connection, tmp_path)

    assert stats == {"title": 2}
    assert connection.execute("SELECT * FROM title ORDER BY id").fetchall() == [(1, "alpha"), (2, "beta")]


@pytest.mark.parametrize(
    "module_name, class_name",
    [("timescaledb", "TimescaleDBAdapter"), ("paradedb", "ParadeDBAdapter"), ("citus", "CitusAdapter")],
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
    assert b"".join(written).decode().splitlines() == ['"id","name"', '"1","alpha"', '"2","beta"']


def test_dask_loads_the_parquet_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("dask.dataframe")
    from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter

    own_environment(monkeypatch, ["MALLOC_TRIM_THRESHOLD_", "PYTHONHASHSEED", "__DASK_PARENT_PID"])
    path = tmp_path / "title.parquet"
    pq.write_table(pa.table(ROWS), path)
    adapter = DaskDataFrameAdapter(working_dir=tmp_path)
    assert "parquet" in get_supported_formats(adapter.platform_name)
    try:
        context = adapter.create_context()
        rows = adapter.load_table(context, "title", [path], ["id", "name"], format_hint="parquet")
        frame = context.get_table("title").native.compute().reset_index(drop=True)
    finally:
        adapter.close()

    assert rows == 2
    assert frame.to_dict(orient="list") == ROWS
