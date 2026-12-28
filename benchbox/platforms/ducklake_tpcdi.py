from __future__ import annotations

from benchbox.platforms.duckdb_tpcdi import DuckDBTPCDIHooks


class DuckLakeTPCDIHooks(DuckDBTPCDIHooks):
    platform = "ducklake"
