from __future__ import annotations

from dataclasses import replace

from benchbox.sql_compat.rules.query_adapter.clickhouse_local_tpcdi_rewrites import TPCDI_PROFILE as LOCAL_PROFILE

TPCDI_PROFILE = replace(
    LOCAL_PROFILE,
    etl_rewrites=tuple(
        (
            "year_range_frames_to_numeric_key",
            {"columns": {"DailyMarketRaw": {"dm_date": "DATE"}, "DimDate": {"DateValue": "DATE"}}},
        )
        if rule == "range_windows_to_self_join"
        else (rule, options)
        for rule, options in LOCAL_PROFILE.etl_rewrites
    ),
    platform="clickhouse-server",
    engine_package="clickhouse-driver",
    qualified_version="26.11",
    server_engine=True,
    companion_packages={"clickhouse-driver": "0.2.10"},
    strategies={**LOCAL_PROFILE.strategies, "ingest": "http_insert"},
)
