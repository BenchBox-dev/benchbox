from __future__ import annotations

from dataclasses import replace

from benchbox.sql_compat.rules.query_adapter.duckdb_tpcdi_rewrites import TPCDI_PROFILE as DUCKDB_PROFILE

TPCDI_PROFILE = replace(
    DUCKDB_PROFILE,
    platform="gizmosql",
    engine_package="adbc-driver-gizmosql",
    qualified_version="1.42.5",
    server_engine=True,
    sql_engine="DuckDB",
    largest_scale_passed=5,
    companion_packages={"adbc-driver-gizmosql": "2.0.15"},
)
