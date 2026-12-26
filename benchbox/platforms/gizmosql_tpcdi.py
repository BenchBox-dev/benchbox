from __future__ import annotations

from benchbox.platforms.duckdb_tpcdi import ADBCDuckDBTPCDIHooks


class GizmoSQLTPCDIHooks(ADBCDuckDBTPCDIHooks):
    platform = "gizmosql"
