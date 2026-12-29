from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.core.tuning.interface import UnifiedTuningConfiguration
from benchbox.platforms.base.connection_lifecycle import DATABASE_MARKER, ConnectionLifecycleMixin
from benchbox.platforms.ducklake import DuckLakeAdapter
from benchbox.platforms.gizmosql import GizmoSQLAdapter
from benchbox.platforms.hardcharger import HardchargerAdapter
from benchbox.platforms.motherduck import MotherDuckAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

TABLES = ("alpha", "beta")
DDL = "CREATE TABLE alpha (a INTEGER);\nCREATE TABLE beta (a INTEGER);\n"


class _Cursor:
    def __init__(self, server: _Server) -> None:
        self._server = server
        self._cursor = server.database.cursor()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)

    def fetch_arrow_table(self) -> pa.Table:
        return self._cursor.to_arrow_table()

    def adbc_ingest(self, table_name: str, data: Any, mode: str = "append") -> int:
        if table_name == self._server.fails_on:
            raise RuntimeError("connection lost")
        rows = data.read_all()
        self._cursor.register("batch", rows)
        self._cursor.execute(f"INSERT INTO {table_name} SELECT * FROM batch")
        self._cursor.unregister("batch")
        return rows.num_rows


class _Server:
    def __init__(self, path: Path) -> None:
        self.database = duckdb.connect(str(path))
        self.fails_on: str | None = None
        self.adbc_connection = SimpleNamespace(set_options=lambda **_: None)

    def cursor(self) -> _Cursor:
        return _Cursor(self)

    def execute(self, sql: str, parameters: Any = None) -> _Cursor:
        cursor = self.cursor()
        cursor.execute(sql, parameters)
        return cursor

    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        pass

    def close(self) -> None:
        pass


def _benchmark(directory: Path, suffix: str = "tbl") -> Any:
    tables = {}
    for name in TABLES:
        path = directory / f"{name}.{suffix}"
        if suffix == "parquet":
            pq.write_table(pa.table({"a": pa.array([1, 2], pa.int32())}), path)
        else:
            path.write_text("1|\n2|\n")
        tables[name] = [path]
    return SimpleNamespace(
        tables=tables,
        output_dir=directory,
        scale_factor=0.01,
        get_schema=lambda: {name: {"columns": [{"name": "a", "type": "INTEGER"}]} for name in TABLES},
        get_create_tables_sql=lambda *_, **__: DDL,
    )


def _counts(connection: Any) -> dict[str, int]:
    return {name: connection.execute(f"SELECT count(*) FROM {name}").fetchall()[0][0] for name in TABLES}


def _relations(connection: Any) -> set[str]:
    return {row[0] for row in connection.execute("SHOW TABLES").fetchall()}


class _Platform:
    def __init__(self, name: str, directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.name = name
        self.directory = directory
        self.monkeypatch = monkeypatch
        self.server: Any = None
        self.benchmark = _benchmark(directory, "parquet" if name == "motherduck" else "tbl")

    def session(self) -> tuple[Any, Any]:
        if self.name == "ducklake":
            adapter = DuckLakeAdapter(
                metadata_path=str(self.directory / "catalog.ducklake"), data_path=str(self.directory / "lake")
            )
            if self.server is not None:
                adapter.close_connection(self.server)
            self.server = adapter.create_connection()
            return adapter, self.server
        if self.server is None:
            self.server = _Server(self.directory / "server.duckdb")
        if self.name == "motherduck":
            return MotherDuckAdapter(token="unused"), self.server.database
        if self.name == "gizmosql":
            adapter = GizmoSQLAdapter(host="h", username="u", password="p")
            self.monkeypatch.setattr(adapter, "_connect", lambda **_: self.server)
            self.monkeypatch.setattr(adapter, "create_connection", lambda **_: self.server)
        else:
            adapter = HardchargerAdapter(password="p")
            self.monkeypatch.setattr(adapter, "_connect", lambda **_: self.server)
        return adapter, self.server

    def normal_run(self, *, tuned: bool = False) -> tuple[Any, Any]:
        adapter, connection = self.session()
        config = UnifiedTuningConfiguration() if tuned else None
        adapter.tuning_enabled = tuned
        adapter.unified_tuning_configuration = config
        adapter.benchmark = adapter.benchmark_instance = self.benchmark
        if isinstance(adapter, GizmoSQLAdapter):
            adapter._decide_database_reuse(connection)
        if not (isinstance(adapter, GizmoSQLAdapter) and adapter.database_was_reused):
            adapter._setup_fresh_database_phases(self.benchmark, connection, config)
        return adapter, connection


@pytest.fixture(params=["gizmosql", "hardcharger", "motherduck", "ducklake"])
def platform(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    for module in ("gizmosql", "hardcharger"):
        monkeypatch.setattr(f"benchbox.platforms.{module}.load_{module}_driver", lambda: None, raising=False)
    built = _Platform(request.param, tmp_path, monkeypatch)
    yield built
    if built.name == "ducklake" and built.server is not None:
        built.server.close()
    elif built.server is not None:
        built.server.database.close()


@pytest.mark.parametrize("by_hand", [True, False], ids=["create_schema", "normal_run"])
def test_a_new_adapter_loads_a_benchbox_database_again(platform: _Platform, by_hand: bool) -> None:
    if by_hand:
        adapter, connection = platform.session()
        adapter.create_schema(platform.benchmark, connection)
        adapter.load_data(platform.benchmark, connection, platform.directory)
    else:
        platform.normal_run()

    adapter, connection = platform.session()
    adapter.load_data(platform.benchmark, connection, platform.directory)

    assert DATABASE_MARKER in _relations(connection)
    assert _counts(connection)["alpha"] in (2, 4)


@pytest.mark.parametrize("shared", [False, True], ids=["own_database", "shared_database"])
@pytest.mark.parametrize("tuned", [False, True], ids=["untuned", "tuned"])
def test_a_run_loads_the_tables_it_just_created(platform: _Platform, tuned: bool, shared: bool) -> None:
    if shared:
        platform.session()[1].execute("CREATE TABLE theirs (a INTEGER)")

    _, connection = platform.normal_run(tuned=tuned)

    assert _counts(connection) == {"alpha": 2, "beta": 2}
    assert (DATABASE_MARKER in _relations(connection)) is not shared


@pytest.mark.parametrize("platform", ["gizmosql"], indirect=True)
def test_a_normal_run_finishes_a_half_loaded_database(platform: _Platform) -> None:
    platform.session()
    platform.server.fails_on = "beta"
    with pytest.raises(Exception, match="beta"):
        platform.normal_run()
    platform.server.fails_on = None

    _, connection = platform.normal_run()

    assert _counts(connection) == {"alpha": 2, "beta": 2}


@pytest.mark.parametrize("values", ["", "(8)"], ids=["empty", "filled"])
def test_a_users_table_is_refused_and_its_database_is_not_marked(platform: _Platform, values: str) -> None:
    adapter, connection = platform.session()
    connection.execute("CREATE TABLE alpha (a INTEGER)")
    if values:
        connection.execute(f"INSERT INTO alpha VALUES {values}")

    for attempt in (
        lambda: adapter.load_data(platform.benchmark, connection, platform.directory),
        lambda: adapter.create_schema(platform.benchmark, connection),
    ):
        with pytest.raises(Exception, match="alpha"):
            attempt()

    assert connection.execute("SELECT a FROM alpha").fetchall() == ([(8,)] if values else [])
    assert DATABASE_MARKER not in _relations(connection)


_HERE = "CREATE TABLE theirs (a INTEGER)"
_ELSEWHERE = "CREATE SCHEMA s; CREATE TABLE s.theirs (a INTEGER)"


@pytest.mark.parametrize(
    ("platform", "other"),
    [(name, _HERE) for name in ("gizmosql", "hardcharger", "motherduck", "ducklake")]
    + [(name, _ELSEWHERE) for name in ("motherduck", "ducklake")],
    indirect=["platform"],
)
def test_a_database_holding_other_tables_is_not_marked(platform: _Platform, other: str) -> None:
    adapter, connection = platform.session()
    for statement in other.split("; "):
        connection.execute(statement)

    adapter.create_schema(platform.benchmark, connection)
    adapter.load_data(platform.benchmark, connection, platform.directory)

    assert DATABASE_MARKER not in _relations(connection)
    assert _counts(connection)["alpha"] == 2


@pytest.mark.parametrize("cls", [DuckLakeAdapter, GizmoSQLAdapter, HardchargerAdapter, MotherDuckAdapter])
def test_a_marker_gives_no_way_to_drop_the_database(cls: type) -> None:
    assert cls.drop_database is ConnectionLifecycleMixin.drop_database
    assert cls.reset_database_in_place is ConnectionLifecycleMixin.reset_database_in_place
