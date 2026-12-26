from __future__ import annotations

from dataclasses import replace

from benchbox.sql_compat.rules.query_adapter.duckdb_tpcdi_rewrites import TPCDI_PROFILE as DUCKDB_PROFILE

TPCDI_PROFILE = replace(
    DUCKDB_PROFILE,
    platform="hardcharger",
    engine_package="adbc-driver-hardcharger",
    qualified_version="2.15.1",
    server_engine=True,
    sql_engine="DuckDB",
    largest_scale_passed=5,
    companion_packages={"adbc-driver-hardcharger": "2.7.2"},
)
