from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from benchbox.clickbench import ClickBench
from benchbox.core.results.schema import build_result_payload
from benchbox.core.runner.runner import _collect_reused_table_stats
from benchbox.platforms.azure_synapse import AzureSynapseAdapter
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.platforms.postgresql import PostgreSQLAdapter
from benchbox.platforms.redshift import RedshiftAdapter
from benchbox.platforms.sqlite import SQLiteAdapter
from tests.unit.platforms.test_no_implicit_database_drop import _Server
from tests.unit.platforms.test_server_database_marker import _ServerAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

SCHEMA = {"orders": {}, "lineitem": {}}
WITH_SCHEMA = SimpleNamespace(get_schema=lambda: SCHEMA, scale_factor=1.0)
WITHOUT_SCHEMA = SimpleNamespace(scale_factor=1.0)


class _FoldingServer(_Server):
    def fetchone(self) -> tuple | None:
        return (5,) if self.statements[-1].startswith("SELECT COUNT(*) FROM") else super().fetchone()

    def fetchall(self) -> list[tuple]:
        if "FROM INFORMATION_SCHEMA.TABLES" in self.statements[-1]:
            return [(name,) for name in self.public]
        return super().fetchall()


def _redshift(monkeypatch: pytest.MonkeyPatch, server: _Server) -> Any:
    monkeypatch.setattr("benchbox.platforms.redshift.redshift_connector", MagicMock())
    monkeypatch.setattr("benchbox.platforms.redshift.get_dependency_group_packages", lambda platform: [])
    adapter = RedshiftAdapter(
        host="c.x.us-east-1.redshift.amazonaws.com", username="u", password="p", database="analytics"
    )
    monkeypatch.setattr(adapter, "_resolve_connect_timeout", lambda: 10)
    monkeypatch.setattr(adapter, "_connect_with_driver", lambda *a, **k: server)
    monkeypatch.setattr(adapter, "_create_admin_connection", lambda *a, **k: server)
    return adapter


def _postgresql(monkeypatch: pytest.MonkeyPatch, server: _Server) -> Any:
    monkeypatch.setattr("benchbox.platforms.postgresql.psycopg", MagicMock())
    adapter = PostgreSQLAdapter(database="analytics")
    monkeypatch.setattr(adapter, "check_database_exists", lambda **_: True)
    monkeypatch.setattr(adapter, "_create_direct_connection", lambda **_: server, raising=False)
    return adapter


def _synapse(monkeypatch: pytest.MonkeyPatch, server: _Server) -> Any:
    monkeypatch.setattr("benchbox.platforms.azure_synapse.pyodbc", MagicMock())
    monkeypatch.setattr("benchbox.platforms.azure_synapse.check_platform_dependencies", lambda *a, **k: (True, []))
    adapter = AzureSynapseAdapter(server="s.sql.azuresynapse.net", username="u", password="p", database="analytics")
    monkeypatch.setattr(adapter, "check_database_exists", lambda **_: True)
    monkeypatch.setattr(adapter, "_create_direct_connection", lambda **_: server, raising=False)
    return adapter


@pytest.mark.parametrize("loaded", [WITH_SCHEMA, WITHOUT_SCHEMA], ids=["schema", "no-schema"])
@pytest.mark.parametrize(
    ("make_adapter", "listing"),
    [
        (_redshift, "information_schema.tables"),
        (_postgresql, "information_schema.tables"),
        (_synapse, "INFORMATION_SCHEMA.TABLES"),
    ],
    ids=["redshift", "postgresql", "synapse"],
)
def test_a_denied_table_listing_stops_names_the_cause_and_drops_nothing(monkeypatch, make_adapter, listing, loaded):
    server = _FoldingServer(public=list(SCHEMA), deny=listing)
    adapter = make_adapter(monkeypatch, server)
    adapter.benchmark_instance = loaded

    with pytest.raises(RuntimeError, match="Could not check existing database 'analytics': denied"):
        adapter.handle_existing_database()

    assert adapter.database_was_reused is False
    assert server.dropped == []


def test_a_denied_row_count_stops_and_drops_nothing(monkeypatch):
    server = _FoldingServer(public=list(SCHEMA), deny="COUNT(*) FROM lineitem")
    adapter = _redshift(monkeypatch, server)
    adapter.benchmark_instance = WITH_SCHEMA
    adapter.scale_factor = 1.0

    with pytest.raises(RuntimeError, match=r"Could not count the rows in table \w+: denied"):
        adapter.create_connection()

    assert server.dropped == []


def test_a_denied_object_kind_listing_stops(monkeypatch):
    server = _FoldingServer(public=list(SCHEMA), deny="sys.external_tables")
    adapter = _synapse(monkeypatch, server)
    adapter.benchmark_instance = WITH_SCHEMA

    with pytest.raises(RuntimeError, match="Could not check existing database 'analytics': .*denied"):
        adapter.handle_existing_database()

    assert adapter.database_was_reused is False
    assert server.dropped == []


def test_a_failed_row_count_is_unknown_in_the_saved_result_and_a_real_zero_stays_zero(tmp_path: Path):
    benchmark = ClickBench(scale_factor=0.01, output_dir=tmp_path)
    benchmark.get_schema = lambda: {"hits": {}, "gone": {}}
    adapter = SQLiteAdapter(database_path=":memory:")
    adapter.benchmark_instance = benchmark
    adapter.database_was_reused = True
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute("CREATE TABLE hits (v TEXT)")
        schema_time, schema_phase, loading_time, table_stats, loading_phase, saved = (
            adapter._setup_reused_database_phases(benchmark, connection)
        )
        validation = adapter._create_enhanced_validation_phase(benchmark, connection, table_stats)
        result = adapter._create_failed_benchmark_result(
            benchmark, validation, table_stats, loading_time, schema_phase, loading_phase, None, None, saved, None
        )
        runner_stats = _collect_reused_table_stats(adapter, benchmark, connection)

    assert table_stats == runner_stats == {"hits": 0, "gone": None}
    assert loading_phase.per_table_stats["gone"].rows is None
    assert loading_phase.total_rows_loaded is None
    assert validation.row_count_validation == "FAILED"
    assert validation.validation_details["uncounted_tables"] == ["gone"]
    payload = build_result_payload(result)
    assert payload["tables"] == {"gone": {}, "hits": {"rows": 0}}
    assert "rows_loaded" not in payload["summary"].get("data", {})


def test_a_file_database_is_still_reused(tmp_path: Path):
    database = tmp_path / "bench.duckdb"

    def open_database() -> tuple[DuckDBAdapter, Any]:
        adapter = DuckDBAdapter(database_path=str(database))
        adapter.benchmark_instance = WITH_SCHEMA
        adapter.scale_factor = 1.0
        return adapter, adapter.create_connection()

    adapter, connection = open_database()
    adapter.write_database_marker(connection)
    for table in SCHEMA:
        connection.execute(f"CREATE TABLE {table} AS SELECT 1 AS id")
    adapter.close_connection(connection)

    reopened, connection = open_database()
    with closing(connection):
        assert reopened.database_was_reused is True


def test_a_server_database_is_still_reused(tmp_path: Path):
    storage = tmp_path / "server"
    with closing(sqlite3.connect(storage)) as connection:
        for table in SCHEMA:
            connection.execute(f"CREATE TABLE {table} AS SELECT 1 AS id")
        connection.commit()
    adapter = _ServerAdapter(storage)
    adapter.benchmark_instance = WITH_SCHEMA

    adapter.create_connection().close()

    assert adapter.database_was_reused is True
    assert adapter.drop_calls == []
