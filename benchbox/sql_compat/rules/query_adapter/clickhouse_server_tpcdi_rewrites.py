from __future__ import annotations

from dataclasses import replace

from benchbox.sql_compat.rules.query_adapter.clickhouse_local_tpcdi_rewrites import TPCDI_PROFILE as LOCAL_PROFILE

TPCDI_PROFILE = replace(
    LOCAL_PROFILE,
    platform="clickhouse-server",
    engine_package="clickhouse-driver",
    qualified_version="26.11",
    server_engine=True,
    largest_scale_passed=3,
    companion_packages={"clickhouse-driver": "0.2.10"},
    strategies={**LOCAL_PROFILE.strategies, "ingest": "http_insert"},
)
