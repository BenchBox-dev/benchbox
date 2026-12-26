from __future__ import annotations

from benchbox.core.tpcdi.platform_profile import (
    APPLY_DELTA_COMMIT,
    EXECUTION_DATAFRAME,
    XML_CLIENT,
    TPCDIPlatformProfile,
)

TPCDI_PROFILE = TPCDIPlatformProfile(
    platform="dask",
    dialect="duckdb",
    admitted=True,
    largest_scale_passed=5,
    engine_package="dask",
    qualified_version="2026.8.0",
    strategies={
        "ingest": "arrow_csv",
        "xml": XML_CLIENT,
        "apply": APPLY_DELTA_COMMIT,
        "boolean": "boolean",
    },
    execution_mode=EXECUTION_DATAFRAME,
    companion_packages={
        "deltalake": "1.6.3",
        "distributed": "2026.8.0",
        "duckdb": "2.0.1",
        "numpy": "2.4.4",
        "pandas": "3.0.5",
        "pyarrow": "24.0.0",
    },
)
