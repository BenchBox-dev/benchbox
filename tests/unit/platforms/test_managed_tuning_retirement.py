from __future__ import annotations

from contextlib import closing
from datetime import datetime

import pytest

from benchbox.core.tuning.interface import UnifiedTuningConfiguration
from benchbox.core.tuning.metadata import TuningMetadataManager
from benchbox.platforms.gizmosql import GizmoSQLAdapter
from benchbox.platforms.hardcharger import HardchargerAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]


class Benchmark:
    def __init__(self, table):
        self.table = table

    def get_create_tables_sql(self, dialect="standard", tuning_config=None):
        return f"CREATE TABLE {self.table} (id INTEGER PRIMARY KEY)"

    def get_schema(self):
        return {self.table: {}}


@pytest.mark.parametrize("mode", ["gizmosql", "gizmosql-tuned", "hardcharger"])
@pytest.mark.parametrize("blocked", [False, True])
def test_forced_managed_replacement_retires_only_replaced_evidence(tmp_path, monkeypatch, mode, blocked):
    duckdb = pytest.importorskip("duckdb")
    database = str(tmp_path / "managed.duckdb")
    if mode == "hardcharger":
        adapter = HardchargerAdapter(dry_run=True, force_recreate=True)
        monkeypatch.setattr(adapter, "_connect", lambda *, schema: duckdb.connect(database))
        monkeypatch.setattr(adapter, "_server_identity", lambda connection: {"hardcharger_version": "2.15.0"})
    else:
        adapter = GizmoSQLAdapter(dry_run=True, force_recreate=True)
    adapter.dry_run = False
    monkeypatch.setattr(adapter, "execute_query", lambda conn, sql, _: {"result": conn.execute(sql).fetchall()})
    tuning = UnifiedTuningConfiguration()
    replaced, kept = Benchmark("replaced"), Benchmark("kept")

    with closing(duckdb.connect(database)) as connection:
        metadata = TuningMetadataManager(adapter, connection=connection)
        for benchmark in (kept, replaced):
            adapter.benchmark = benchmark
            connection.execute(benchmark.get_create_tables_sql())
            connection.execute(f"INSERT INTO {benchmark.table} VALUES (42)")
            assert metadata.save_unified_tunings(tuning)
            assert metadata.write_load_layout("before")
            assert metadata.write_refresh_marker()
        if blocked:
            connection.execute("CREATE TABLE dependent (id INTEGER REFERENCES replaced(id))")

        adapter.tuning_enabled = mode == "gizmosql-tuned"
        adapter.unified_tuning_configuration = tuning

        def replace():
            if mode == "hardcharger":
                adapter.create_connection().close()
            else:
                if adapter.tuning_enabled:
                    adapter._prepare_tuned_schema(replaced, connection)
                adapter.create_schema(replaced, connection)

        if blocked:
            for _ in range(2):
                with pytest.raises(duckdb.CatalogException, match="depend"):
                    replace()
        else:
            replace()
            if mode == "hardcharger":
                replacement = connection.execute(
                    "SELECT table_name FROM information_schema.tables WHERE table_name = 'replaced'"
                ).fetchone()
                assert replacement is None
                connection.execute(replaced.get_create_tables_sql())
                connection.execute("INSERT INTO replaced VALUES (7)")
                replace()
                assert connection.execute("SELECT id FROM replaced").fetchall() == [(7,)]

        assert metadata.loaded_layouts() == ({"before"} if blocked else {metadata.UNRECORDED_LOAD_LAYOUT})
        assert metadata.has_refresh_marker() is blocked
        assert metadata.tuned_records_apply_to_this_benchmark() is (blocked or mode == "gizmosql-tuned")
        assert metadata.validate_unified_tunings(tuning).is_valid is blocked
        if blocked or mode != "hardcharger":
            assert connection.execute("SELECT id FROM replaced").fetchall() == ([(42,)] if blocked else [])

        adapter.benchmark = kept
        assert connection.execute("SELECT id FROM kept").fetchall() == [(42,)]
        assert metadata.loaded_layouts() == {"before"}
        assert metadata.has_refresh_marker()
        assert metadata.tuned_records_apply_to_this_benchmark()
        assert metadata.validate_unified_tunings(tuning).is_valid


@pytest.fixture(params=[GizmoSQLAdapter, HardchargerAdapter])
def managed(request, tmp_path, monkeypatch):
    duckdb = pytest.importorskip("duckdb")
    database = str(tmp_path / "managed.duckdb")
    adapter = request.param(dry_run=True)
    adapter.dry_run = False
    tuning = UnifiedTuningConfiguration()
    adapter.tuning_enabled = True
    adapter.unified_tuning_configuration = tuning
    monkeypatch.setattr(adapter, "create_connection", lambda **_: duckdb.connect(database))
    monkeypatch.setattr(adapter, "execute_query", lambda conn, sql, _: {"result": conn.execute(sql).fetchall()})
    if isinstance(adapter, GizmoSQLAdapter):
        adapter.dry_run_mode = False
        monkeypatch.setattr(adapter, "_source_row_counts", lambda: {adapter.benchmark.table: 1})
    else:
        monkeypatch.setattr(adapter, "_connect", lambda *, schema: duckdb.connect(database))
        monkeypatch.setattr(adapter, "_generated_rows", lambda: {adapter.benchmark.table: 1})
    with closing(duckdb.connect(database)) as connection:
        yield adapter, connection, TuningMetadataManager(adapter, connection=connection), tuning


def decide(adapter, connection):
    if isinstance(adapter, GizmoSQLAdapter):
        adapter._existing_db_decided = False
        adapter._decide_database_reuse(connection)
    else:
        adapter.handle_existing_database()


def create_table(connection, name):
    connection.execute(f"CREATE TABLE {name} (id INTEGER PRIMARY KEY)")
    connection.execute(f"INSERT INTO {name} VALUES (42)")


def seed_legacy(manager, tuning):
    assert manager.create_metadata_table()
    records = manager._build_section_marker_records(tuning, manager._platform_key(), datetime.now())
    manager._batch_insert_records(records)


def inventory_unavailable(*_):
    raise RuntimeError("Inventory unavailable")


@pytest.mark.parametrize("inventory", ["exclusive", "shared", "unknown"])
def test_legacy_snapshot_requires_proven_exclusive_scope(managed, monkeypatch, inventory):
    adapter, connection, manager, tuning = managed
    adapter.benchmark = Benchmark("target")
    create_table(connection, "target")
    seed_legacy(manager, tuning)
    if inventory == "shared":
        create_table(connection, "unrelated")
    elif inventory == "unknown":
        monkeypatch.setattr(TuningMetadataManager, "_legacy_tuning_inventory", inventory_unavailable)

    if inventory == "exclusive":
        decide(adapter, connection)
        assert adapter.database_was_reused
    else:
        with pytest.raises(RuntimeError, match="Refusing to reuse the managed database"):
            decide(adapter, connection)
    assert connection.execute("SELECT id FROM target").fetchall() == [(42,)]
    if inventory == "shared":
        assert connection.execute("SELECT id FROM unrelated").fetchall() == [(42,)]


@pytest.mark.parametrize("unknown", [False, True])
def test_disjoint_scoped_load_keeps_legacy_refusal(managed, monkeypatch, unknown):
    adapter, connection, manager, tuning = managed
    adapter.benchmark = Benchmark("older")
    create_table(connection, "older")
    seed_legacy(manager, tuning)

    adapter.benchmark = Benchmark("newer")
    decide(adapter, connection)
    assert not adapter.database_was_reused
    if unknown:
        monkeypatch.setattr(TuningMetadataManager, "_legacy_tuning_inventory", inventory_unavailable)

    assert manager.write_tuned_run_marker()
    create_table(connection, "newer")
    assert manager.save_unified_tunings(tuning)
    decide(adapter, connection)
    assert adapter.database_was_reused

    adapter.benchmark = Benchmark("older")
    adapter.tuning_enabled = False
    with pytest.raises(RuntimeError, match="tuned database for a notuning run"):
        decide(adapter, connection)
    assert connection.execute("SELECT id FROM older").fetchall() == [(42,)]


@pytest.mark.parametrize(
    "discovery",
    ["available", "metadata hidden", "inventory unavailable", "inventory timeout", "wrapped error", "genuinely absent"],
)
def test_gizmo_refuses_interrupted_incremental_load(tmp_path, monkeypatch, discovery):
    duckdb = pytest.importorskip("duckdb")
    database = str(tmp_path / "managed.duckdb")
    adapter = GizmoSQLAdapter(dry_run=True)
    adapter.dry_run = adapter.dry_run_mode = False
    monkeypatch.setattr(adapter, "create_connection", lambda **_: duckdb.connect(database))
    monkeypatch.setattr(adapter, "execute_query", lambda conn, sql, _: {"result": conn.execute(sql).fetchall()})

    class TwoTables(Benchmark):
        def get_create_tables_sql(self, dialect="standard", tuning_config=None):
            return "CREATE TABLE alpha (id INTEGER); CREATE TABLE beta (id INTEGER)"

        def get_schema(self):
            return {"alpha": {}, "beta": {}}

    adapter.benchmark = TwoTables("alpha")
    adapter.tuning_enabled = False
    with closing(duckdb.connect(database)) as connection:
        manager = TuningMetadataManager(adapter, connection=connection)
        if discovery != "genuinely absent":
            assert manager.write_tuned_run_marker()
        create_table(connection, "alpha")
        if discovery != "available":
            fetch_one = TuningMetadataManager._fetch_one

            def hide_metadata(self, conn, sql, columns=()):
                if "COUNT(*) FROM benchbox_tuning_metadata" in sql:
                    error = RuntimeError("Access denied: benchbox_tuning_metadata not found")
                    if discovery == "wrapped error":
                        raise RuntimeError() from error
                    raise error
                return fetch_one(self, conn, sql, columns)

            monkeypatch.setattr(TuningMetadataManager, "_fetch_one", hide_metadata)
        if discovery == "inventory unavailable":
            monkeypatch.setattr(TuningMetadataManager, "_legacy_tuning_inventory", inventory_unavailable)
        if discovery == "inventory timeout":

            def timeout(*_):
                raise TimeoutError()

            monkeypatch.setattr(TuningMetadataManager, "_legacy_tuning_inventory", timeout)
        if discovery == "genuinely absent":
            adapter._decide_database_reuse(connection)
            assert not adapter.database_was_reused
        else:
            message = (
                "tuned database for a notuning run"
                if discovery == "available"
                else r"Refusing to reuse the managed database: .*Could not read the tuned-run marker: \S"
            )
            for _ in range(2):
                with pytest.raises(RuntimeError, match=message):
                    adapter._decide_database_reuse(connection)
        assert connection.execute("SELECT id FROM alpha").fetchall() == [(42,)]
        assert (
            connection.execute("SELECT 1 FROM information_schema.tables WHERE table_name = 'beta'").fetchone() is None
        )
