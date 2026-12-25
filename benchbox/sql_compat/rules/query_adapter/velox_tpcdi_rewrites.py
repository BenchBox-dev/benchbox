from __future__ import annotations

from dataclasses import replace

from benchbox.sql_compat.rules.query_adapter.pyspark_tpcdi_rewrites import TPCDI_PROFILE as SPARK_PROFILE

TPCDI_PROFILE = replace(
    SPARK_PROFILE,
    platform="velox",
    largest_scale_passed=None,
    qualified_version="4.0.2",
    companion_packages={},
)
