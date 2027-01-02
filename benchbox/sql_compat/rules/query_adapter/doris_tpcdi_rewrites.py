from __future__ import annotations

from benchbox.core.tpcdi.platform_profile import TPCDIPlatformProfile
from benchbox.core.tpcdi.profile_columns import MARKET_DATE_COLUMNS, staged_columns, table_column_types
from benchbox.sql_compat.rules.query_adapter.starrocks_tpcdi_rewrites import (
    APPENDIX_MODIFICATIONS,
    COMPANION_PACKAGES,
    STRATEGIES,
    TYPE_MAP,
    VALIDATION_REWRITES,
)

TPCDI_PROFILE = TPCDIPlatformProfile(
    platform="doris",
    dialect="doris",
    admitted=True,
    largest_scale_passed=5,
    engine_package="pymysql",
    qualified_version="4.0.3",
    server_engine=True,
    companion_packages=COMPANION_PACKAGES,
    strategies=STRATEGIES,
    etl_rewrites=(
        ("year_window_extremes_to_month_joins", {"columns": MARKET_DATE_COLUMNS}),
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
    validation_rewrites=VALIDATION_REWRITES,
    appendix_modifications=APPENDIX_MODIFICATIONS,
    type_map=TYPE_MAP,
)
