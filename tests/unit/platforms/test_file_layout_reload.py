from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from benchbox.clickbench import ClickBench
from benchbox.core.runner.runner import _bind_load_file_layout
from benchbox.core.tuning.metadata import TuningMetadataManager
from benchbox.platforms.sqlite import SQLiteAdapter
from tests.unit.platforms.test_server_database_marker import _ServerAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.fixture
def transactional_postgres():
    with closing(sqlite3.connect(":memory:")) as db:

        class Cursor:
            def execute(self, sql, params=()):
                if self.connection.aborted:
                    raise RuntimeError("current transaction is aborted")
                if "pg_catalog.pg_class" in sql:
                    sql = sql.replace("pg_catalog.pg_class", "sqlite_master").replace("relname", "name")
                    sql = sql.replace("pg_catalog.pg_table_is_visible(oid)", "type = 'table'")
                try:
                    self.result = db.execute(sql, params)
                except sqlite3.Error:
                    self.connection.aborted = True
                    raise
                return self

            def fetchone(self):
                return self.result.fetchone()

            def fetchall(self):
                return self.result.fetchall()

            def close(self):
                self.result.close()

        class Connection:
            aborted = False
            paramstyle = "qmark"

            def cursor(self):
                cursor = Cursor()
                cursor.connection = self
                return cursor

            def commit(self):
                assert not self.aborted
                db.commit()

        yield Connection()


@pytest.mark.parametrize(
    "platform", ["postgresql", "timescaledb", "pg-duckdb", "pg-mooncake", "paradedb", "citus", "cedardb"]
)
def test_postgres_missing_layout_does_not_abort_validation_or_first_write(transactional_postgres, platform):
    connection = transactional_postgres
    adapter = SQLiteAdapter(database_path=":memory:")
    adapter.platform_config = {"type": platform}
    adapter.load_file_layout = "new-layout"

    adapter.require_loaded_file_layout(connection)
    assert connection.cursor().execute("SELECT 1").fetchone() == (1,)
    adapter.record_loaded_file_layout(connection)
    assert TuningMetadataManager(adapter, connection=connection).loaded_layouts() == {"new-layout"}


def test_legacy_global_layout_remains_distinct_from_a_table_named_all_tables():
    from types import SimpleNamespace

    adapter = SQLiteAdapter(database_path=":memory:")
    with closing(sqlite3.connect(":memory:")) as connection:
        manager = TuningMetadataManager(adapter, connection=connection)
        assert manager.create_metadata_table()
        connection.execute(
            "INSERT INTO benchbox_tuning_metadata VALUES "
            "('__benchbox_refresh_state__', 'load_layout', '__all_tables__', 1, 'sharded', "
            "'2026-11-17 00:00:00', 'sqlite')"
        )
        adapter.load_file_layout = "plain"
        with pytest.raises(RuntimeError, match="current file layout"):
            adapter.require_loaded_file_layout(connection)
        adapter.load_layout_requested = True
        adapter.load_file_layout = "sharded"
        adapter.require_loaded_file_layout(connection)
        adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"__all_tables__": {}})
        assert manager.loaded_layouts() == {"sharded"}
        adapter.load_layout_requested = False
        adapter.load_file_layout = "plain"
        with pytest.raises(RuntimeError, match="current file layout"):
            adapter.require_loaded_file_layout(connection)
        assert manager.write_load_layout("sorted")
        assert manager.loaded_layouts() == {"sorted"}
        adapter.benchmark_instance = None
        assert manager.loaded_layouts() == {"sharded"}
        assert manager.write_load_layout("plain")
        assert manager.loaded_layouts() == {"plain"}
        adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"__all_tables__": {}})
        assert manager.loaded_layouts() == {"sorted"}


def test_reset_keeps_ambiguous_legacy_layout_only_for_the_retained_table():
    from types import SimpleNamespace

    adapter = SQLiteAdapter(database_path=":memory:")
    with closing(sqlite3.connect(":memory:")) as connection:
        manager = TuningMetadataManager(adapter, connection=connection)
        assert manager.create_metadata_table()
        connection.execute(
            "INSERT INTO benchbox_tuning_metadata VALUES "
            "('__benchbox_refresh_state__', 'load_layout', '__all_tables__', 1, 'sorted', "
            "'2026-11-17 00:00:00', 'sqlite')"
        )
        for sql in manager.forget_tunings_statements("benchbox_tuning_metadata", {"orders"}, {"__all_tables__"}):
            connection.execute(sql)
        assert manager.loaded_layouts() == {manager.UNRECORDED_LOAD_LAYOUT}
        adapter.benchmark_instance = SimpleNamespace(get_schema=lambda: {"__all_tables__": {}})
        assert manager.loaded_layouts() == {"sorted"}
        adapter.load_file_layout = "plain"
        with pytest.raises(RuntimeError, match="current file layout"):
            adapter.require_loaded_file_layout(connection)


def test_firebolt_uses_its_metadata_table_without_postgres_catalog_functions():
    adapter = SQLiteAdapter(database_path=":memory:")
    adapter.platform_config = {"type": "firebolt"}
    adapter.get_target_dialect = lambda: "postgres"
    adapter.load_file_layout = "recorded"
    with closing(sqlite3.connect(":memory:")) as connection:
        adapter.record_loaded_file_layout(connection)
        assert TuningMetadataManager(adapter, connection=connection).loaded_layouts() == {"recorded"}


ONE_FILE = ("hits.tbl",)
TWO_FILES = ("hits.tbl.1", "hits.tbl.2")
SORTED = {"tables": {"hits": {"sort": [{"name": "eventdate"}]}}}
CHANGES = {
    "part_count": {"files": TWO_FILES, "options": {"data_organization": {"parts": 2}}},
    "parallel_shards": {"files": TWO_FILES},
    "text_compression": {"files": ("hits.tbl.zst",)},
    "sort": {"organization": SORTED},
    "partition": {"options": {"data_organization": {"partition": ["eventdate"]}}},
    "table_format": {"table_format": "parquet"},
    "codec": {"table_format": "parquet", "options": {"table_format_compression": "gzip"}},
}


class _Target:
    def __init__(self, kind: str, root: Path):
        self.kind = kind
        self.storage = root / "database"
        self.data = root / "data"
        self.data.mkdir()

    def run(
        self,
        rows: str,
        files: tuple[str, ...] = ONE_FILE,
        members: tuple[str, ...] = (),
        part_set: int | None = None,
        options: dict[str, Any] | None = None,
        table_format: str | None = None,
        organization: dict[str, Any] | None = None,
        loads: bool = True,
        record: bool = True,
        schema_only: bool = False,
        stores: bool = True,
        **config: Any,
    ) -> bool:
        for name in members or files:
            path = self.data / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(rows)
        if members:
            metadata = (
                {"compression": "zstd"}
                if part_set
                else {"directory_files": [str(Path(name).relative_to("hits")) for name in members]}
            )
            size = len(rows) * len(members)
            entries = [{"path": "hits", "is_directory": True, "metadata": metadata, "size_bytes": size}]
        else:
            entries = [{"path": name, "size_bytes": len(rows), "row_count": 1} for name in files]
        if table_format:
            tables = {"hits": {"formats": {table_format: entries}}}
        else:
            tables = {"hits": {"formats": {"tbl": entries}}}
        manifest = {"version": 2, "benchmark": "clickbench", "scale_factor": 0.01, "tables": tables}
        if part_set:
            manifest["native_parts"] = part_set
            manifest["part_set"] = {"parts": part_set, "table_format": table_format}
        elif len(files) > 1:
            manifest["native_parts"] = len(files)
        if organization:
            manifest["data_organization"] = organization
        (self.data / "_datagen_manifest.json").write_text(json.dumps(manifest))
        benchmark = ClickBench(scale_factor=0.01, output_dir=self.data)
        if self.kind == "file":
            adapter: Any = SQLiteAdapter(database_path=str(self.storage), **config)
        else:
            adapter = _ServerAdapter(self.storage, **config)
        adapter.benchmark = adapter.benchmark_instance = benchmark
        adapter.stores_load_layout = stores
        if schema_only:
            adapter._benchmark_schema_loader = lambda benchmark: lambda connection: {"hits": 1}

        def create_schema(benchmark: Any, connection: Any) -> float:
            connection.execute("CREATE TABLE hits (v TEXT)")
            return 0.0

        def load_data(benchmark: Any, connection: Any, data_dir: Any) -> tuple:
            connection.execute("INSERT INTO hits VALUES (?)", (rows,))
            return {"hits": 1}, 0.0, None

        adapter.create_schema = create_schema
        adapter.load_data = load_data
        if record:
            _bind_load_file_layout(adapter, benchmark, options or {}, table_format, loads, None)
        connection = adapter.create_connection()
        try:
            if adapter.database_was_reused:
                adapter._setup_reused_database_phases(benchmark, connection)
            else:
                adapter._setup_fresh_database_phases(benchmark, connection, None)
            connection.commit()
            return adapter.database_was_reused
        finally:
            connection.close()

    def loaded(self) -> list[tuple]:
        with closing(sqlite3.connect(self.storage)) as connection:
            return connection.execute("SELECT v FROM hits").fetchall()


@pytest.mark.parametrize("change", CHANGES)
@pytest.mark.parametrize("kind", ["file", "server"])
def test_changed_files_need_an_explicit_reload(tmp_path: Path, kind: str, change: str) -> None:
    changed = CHANGES[change]
    baseline = {"table_format": "parquet"} if change == "codec" else {}
    target = _Target(kind, tmp_path)
    assert target.run("old", **baseline) is False
    assert target.run("old", **baseline) is True

    for _ in range(2):
        with pytest.raises(RuntimeError, match="left unchanged.*--platform-option force_recreate=true"):
            target.run("new", **changed)
        assert target.loaded() == [("old",)]

    assert target.run("new", **changed, force_recreate=True) is False
    assert target.loaded() == [("new",)]
    assert target.run("new", **changed) is True
    with pytest.raises(RuntimeError, match="force_recreate=true"):
        target.run("old", **baseline)
    assert target.loaded() == [("new",)]


def test_a_partitioned_table_counts_data_files_instead_of_directories(tmp_path: Path) -> None:
    target = _Target("file", tmp_path)
    first = ("hits/day=1/a.parquet",)
    assert not target.run("old", table_format="parquet", members=first)
    assert target.run("old", table_format="parquet", members=(*first, "hits/.benchbox-parquet.json"))

    with pytest.raises(RuntimeError, match="force_recreate=true"):
        target.run("new", table_format="parquet", members=(*first, "hits/day=1/b.parquet"))
    assert target.loaded() == [("old",)]


@pytest.mark.parametrize("table_format", ["delta", "iceberg"])
def test_a_changed_assembled_part_count_needs_a_reload(tmp_path: Path, table_format: str) -> None:
    target = _Target("file", tmp_path)
    files = ("hits/data/a.parquet", "hits/data/b.parquet")
    assert not target.run("old", table_format=table_format, members=files, part_set=2)
    assert target.run("old", table_format=table_format, members=files, part_set=2)
    with pytest.raises(RuntimeError, match="force_recreate=true"):
        target.run("new", table_format=table_format, members=(*files, "hits/data/c.parquet"), part_set=3)
    assert target.loaded() == [("old",)]


def test_a_load_without_layout_options_records_the_files_it_loaded(tmp_path: Path) -> None:
    target = _Target("file", tmp_path)
    assert target.run("old", files=TWO_FILES) is False
    assert target.run("old", files=TWO_FILES) is True

    with pytest.raises(RuntimeError, match="force_recreate=true"):
        target.run("new")


def test_execute_only_checks_the_target_only_when_it_names_a_layout(tmp_path: Path) -> None:
    target = _Target("file", tmp_path)
    target.run("old", files=TWO_FILES)

    assert target.run("new", organization=SORTED, loads=False) is True
    with pytest.raises(RuntimeError, match="force_recreate=true"):
        target.run("new", options={"data_organization": {"parts": 2}}, loads=False)


@pytest.mark.parametrize("unrecorded", [{"record": False}, {"schema_only": True}, {"stores": False}])
def test_a_database_without_a_layout_record_is_reused_only_without_a_layout_request(
    tmp_path: Path, unrecorded: dict[str, bool]
) -> None:
    target = _Target("file", tmp_path)
    target.run("old", **unrecorded)
    with closing(sqlite3.connect(target.storage)) as connection:
        assert not connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'benchbox_tuning_metadata'").fetchall()

    if unrecorded.get("schema_only"):
        return
    stores = unrecorded.get("stores", True)
    assert target.run("old", stores=stores) is True
    with pytest.raises(RuntimeError, match="force_recreate=true"):
        target.run("old", options={"data_organization": {"parts": 2}}, stores=stores)


def test_a_layout_mismatch_is_reported_as_one_and_changes_nothing(tmp_path: Path):
    target = _Target("file", tmp_path)
    target.run("first")
    before = target.storage.read_bytes()

    with pytest.raises(RuntimeError, match="not recorded as loaded with the current file layout") as refusal:
        target.run("second", files=TWO_FILES)

    assert type(refusal.value).__name__ == "FileLayoutMismatchError"
    assert "drop_unrelated_tables" not in str(refusal.value)
    assert "Could not check" not in str(refusal.value)
    assert target.storage.read_bytes() == before
