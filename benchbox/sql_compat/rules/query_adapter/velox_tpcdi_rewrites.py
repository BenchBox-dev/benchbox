from __future__ import annotations

from dataclasses import replace

from benchbox.sql_compat.rules.query_adapter.pyspark_tpcdi_rewrites import TPCDI_PROFILE as SPARK_PROFILE

TPCDI_PROFILE = replace(
    SPARK_PROFILE,
    platform="velox",
    largest_scale_passed=5,
    qualified_version="1.8.0",
    companion_packages={},
    server_engine=True,
    minimum_native_scan_percent=90,
)
