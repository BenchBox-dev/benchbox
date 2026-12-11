from __future__ import annotations

from typing import Any

from benchbox.core.tpcdi.etl.render import execute_sql
from benchbox.core.tpcdi.hooks import TPCDIHooks, TPCDIRuntime
from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.utils.duckdb_extensions import install_webbed

WEBBED_LOADED_SQL = "SELECT count(*) FROM duckdb_extensions() WHERE extension_name = 'webbed' AND loaded"
TPCDI_BENCHMARK_ID = "tpcdi"


class DuckDBTPCDIHooks(TPCDIHooks):
    platform = "duckdb"

    def __init__(self, adapter: Any) -> None:
        self._adapter = adapter

    def prepare_xml(self, connection: Any) -> None:
        profile = profile_for(self.platform)
        assert profile is not None
        if not execute_sql(connection, WEBBED_LOADED_SQL, TPCDIRuntime(profile, self)).fetchone()[0]:
            install_webbed(connection)

    def visibility_session(self, connection: Any) -> Any:
        return self._adapter.new_stream_connection(connection, benchmark_type=TPCDI_BENCHMARK_ID)

    def export_arrow(self, connection: Any, table: str) -> Any:
        return connection.sql(f"SELECT * FROM {table}").to_arrow_table()
