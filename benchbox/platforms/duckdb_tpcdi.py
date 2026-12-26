from __future__ import annotations

from typing import Any

from benchbox.core.tpcdi.hooks import DuckDBSessionHooks

TPCDI_BENCHMARK_ID = "tpcdi"
ARROW_BATCH_BYTES = 8 * 1024 * 1024


class DuckDBTPCDIHooks(DuckDBSessionHooks):
    platform = "duckdb"

    def __init__(self, adapter: Any) -> None:
        self._adapter = adapter

    def visibility_session(self, connection: Any) -> Any:
        return self._adapter.new_stream_connection(connection, benchmark_type=TPCDI_BENCHMARK_ID)

    def export_arrow(self, connection: Any, table: str) -> Any:
        return connection.sql(f"SELECT * FROM {table}").to_arrow_table()


class ADBCDuckDBTPCDIHooks(DuckDBTPCDIHooks):
    def load_arrow(self, connection: Any, relation: str, table: Any) -> None:
        cursor = connection.cursor()
        try:
            limit = getattr(self._adapter, "ingest_batch_bytes", ARROW_BATCH_BYTES)
            rows = max(1, table.num_rows * limit // max(table.nbytes, 1))
            cursor.adbc_ingest(relation, table.to_reader(max_chunksize=rows), mode="create", temporary=True)
        finally:
            cursor.close()

    def drop_table(self, connection: Any, table: str) -> None:
        self.execute(connection, f"DROP TABLE IF EXISTS {table}")

    def export_arrow(self, connection: Any, table: str) -> Any:
        cursor = connection.cursor()
        try:
            cursor.execute(f"SELECT * FROM {table}")
            return cursor.fetch_arrow_table()
        finally:
            cursor.close()
