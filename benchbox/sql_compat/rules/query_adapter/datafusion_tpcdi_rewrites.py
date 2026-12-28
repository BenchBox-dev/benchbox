from __future__ import annotations

from benchbox.core.tpcdi.platform_profile import APPLY_SHADOW_SWAP, XML_CLIENT, TPCDIPlatformProfile
from benchbox.core.tpcdi.schema import CORE_TABLES

TPCDI_PROFILE = TPCDIPlatformProfile(
    platform="datafusion",
    dialect="datafusion",
    admitted=True,
    largest_scale_passed=10,
    engine_package="datafusion",
    qualified_version="55.0.0",
    strategies={
        "ingest": "datafusion_csv",
        "xml": XML_CLIENT,
        "apply": APPLY_SHADOW_SWAP,
        "boolean": "boolean",
    },
    etl_rewrites=(
        ("exact_decimal_quotients", {"decimal_scaled_integers": True}),
        ("deduplicate_output_aliases", {}),
        (
            "update_to_rebuild",
            {
                "columns": {
                    table: {column["name"]: column["type"] for column in spec["columns"]}
                    for table, spec in CORE_TABLES.items()
                }
            },
        ),
    ),
    appendix_modifications=(
        "flag_comparisons_to_boolean",
        "aggregate_correlated_scalar_subqueries",
        "decorrelate_aggregate_scalar_subqueries",
    ),
)
