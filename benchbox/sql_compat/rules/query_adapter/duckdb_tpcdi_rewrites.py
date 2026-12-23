from __future__ import annotations

from benchbox.core.tpcdi.platform_profile import (
    APPLY_TRANSACTION,
    INGEST_NATIVE,
    XML_NATIVE,
    TPCDIPlatformProfile,
)

TPCDI_PROFILE = TPCDIPlatformProfile(
    platform="duckdb",
    dialect="duckdb",
    admitted=True,
    largest_scale_passed=10,
    engine_package="duckdb",
    qualified_version="2.0.1",
    strategies={
        "ingest": INGEST_NATIVE,
        "xml": XML_NATIVE,
        "apply": APPLY_TRANSACTION,
        "boolean": "schema_emit",
    },
    etl_rewrites=(("exact_decimal_quotients", {}),),
)
