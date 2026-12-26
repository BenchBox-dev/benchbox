from __future__ import annotations

from benchbox.core.tpcdi.platform_profile import (
    APPLY_DELTA_COMMIT,
    EXECUTION_DATAFRAME,
    XML_CLIENT,
    TPCDIPlatformProfile,
)

TPCDI_PROFILE = TPCDIPlatformProfile(
    platform="lakesail",
    dialect="duckdb",
    admitted=True,
    engine_package="pyspark",
    server_engine=True,
    qualified_version="0.8.0",
    largest_scale_passed=3,
    strategies={
        "ingest": "arrow_csv",
        "xml": XML_CLIENT,
        "apply": APPLY_DELTA_COMMIT,
        "boolean": "boolean",
    },
    execution_mode=EXECUTION_DATAFRAME,
    companion_packages={"deltalake": "1.6.3", "duckdb": "2.0.1", "pyspark": "4.2.0"},
)
