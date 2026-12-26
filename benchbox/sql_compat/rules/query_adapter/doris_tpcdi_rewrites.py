from __future__ import annotations

from benchbox.core.tpcdi.platform_profile import APPLY_INSERT_OVERWRITE, XML_CLIENT, TPCDIPlatformProfile
from benchbox.core.tpcdi.profile_columns import staged_columns, table_column_types

TPCDI_PROFILE = TPCDIPlatformProfile(
    platform="doris",
    dialect="doris",
    admitted=True,
    largest_scale_passed=5,
    engine_package="pymysql",
    qualified_version="4.0.3",
    server_engine=True,
    companion_packages={"pymysql": "1.1.2"},
    strategies={
        "ingest": "stream_load",
        "xml": XML_CLIENT,
        "apply": APPLY_INSERT_OVERWRITE,
        "boolean": "boolean",
    },
    etl_rewrites=(
        ("range_windows_to_self_join", {}),
        ("ignore_nulls_to_running_group_max", {"dialect": "doris"}),
        ("filtered_aggregates_to_conditional", {"dialect": "doris"}),
        ("cast_time_to_text", {}),
        (
            "unfold_scaled_integer_casts",
            {
                "columns": {
                    "DailyMarketRaw": {"dm_high": "DECIMAL(8,2)", "dm_low": "DECIMAL(8,2)"},
                    "FactMarketHistory": {"DayHigh": "DECIMAL(8,2)", "DayLow": "DECIMAL(8,2)"},
                },
                "dialect": "doris",
            },
        ),
        ("expand_star_exclude", {"columns": staged_columns()}),
        ("update_alias_removal", {"dialect": "doris"}),
        ("update_to_rebuild", {"columns": table_column_types(), "dialect": "doris"}),
        ("create_or_replace_table_to_drop_create", {"dialect": "doris"}),
    ),
    validation_rewrites=(("alias_derived_tables", {}),),
    appendix_modifications=(
        "flag_comparisons_to_boolean",
        "aggregate_correlated_scalar_subqueries",
        "decorrelate_aggregate_scalar_subqueries",
    ),
    type_map={"TIME": "VARCHAR(16)"},
)
