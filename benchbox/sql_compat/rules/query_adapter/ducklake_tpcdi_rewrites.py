from __future__ import annotations

from dataclasses import replace

from benchbox.sql_compat.rules.query_adapter.duckdb_tpcdi_rewrites import TPCDI_PROFILE as DUCKDB_PROFILE

TPCDI_PROFILE = replace(DUCKDB_PROFILE, platform="ducklake", sql_engine="DuckDB", largest_scale_passed=5)
