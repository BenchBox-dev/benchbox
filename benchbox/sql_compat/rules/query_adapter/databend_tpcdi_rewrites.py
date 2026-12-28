from __future__ import annotations

from benchbox.core.tpcdi.platform_profile import APPLY_SHADOW_SWAP, XML_CLIENT, TPCDIPlatformProfile
from benchbox.core.tpcdi.profile_columns import staged_columns, table_column_types

TPCDI_PROFILE = TPCDIPlatformProfile(
    platform="databend",
    dialect="snowflake",
    admitted=True,
    largest_scale_passed=5,
    engine_package="databend-driver",
    qualified_version="1.2.925-patch-16",
    server_engine=True,
    companion_packages={"databend-driver": "0.33.6"},
    strategies={
        "ingest": "stage_load",
        "xml": XML_CLIENT,
        "apply": APPLY_SHADOW_SWAP,
        "boolean": "boolean",
    },
    etl_rewrites=(
        (
            "year_range_frames_to_numeric_key",
            {"columns": {"DailyMarketRaw": {"dm_date": "DATE"}, "DimDate": {"DateValue": "DATE"}}},
        ),
        ("cast_time_to_text", {}),
        ("expand_star_exclude", {"columns": staged_columns()}),
        ("update_to_rebuild", {"columns": table_column_types()}),
        ("cast_concat_operands_to_text", {}),
        ("databend_functions", {}),
    ),
    appendix_modifications=(
        "flag_comparisons_to_boolean",
        "cast_message_data_to_bigint",
        "aggregate_correlated_scalar_subqueries",
        "decorrelate_aggregate_scalar_subqueries_on_equal_keys",
    ),
    type_map={"TIME": "VARCHAR"},
    flag_type_map={"BOOLEAN": "BOOLEAN"},
)
