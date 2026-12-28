from __future__ import annotations

from contextlib import closing

import pytest

from benchbox.core.tuning.interface import UnifiedTuningConfiguration
from benchbox.core.tuning.metadata import TuningMetadataManager
from benchbox.platforms.gizmosql import GizmoSQLAdapter
from benchbox.platforms.hardcharger import HardchargerAdapter

pytestmark = [pytest.mark.unit, pytest.mark.fast]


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
