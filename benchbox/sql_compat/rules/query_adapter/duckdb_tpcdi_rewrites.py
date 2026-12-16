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
    strategies={
        "ingest": INGEST_NATIVE,
        "xml": XML_NATIVE,
        "apply": APPLY_TRANSACTION,
        "boolean": "schema_emit",
    },
    etl_rewrites=(("exact_decimal_quotients", {}),),
)
