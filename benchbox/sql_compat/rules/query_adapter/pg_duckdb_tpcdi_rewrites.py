from __future__ import annotations

from dataclasses import replace

from benchbox.sql_compat.rules.query_adapter.postgresql_tpcdi_rewrites import TPCDI_PROFILE as POSTGRESQL_PROFILE

TPCDI_PROFILE = replace(
    POSTGRESQL_PROFILE,
    platform="pg-duckdb",
    largest_scale_passed=5,
    qualified_version="18.1",
    requires_statement_share=True,
)
