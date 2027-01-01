from __future__ import annotations

from benchbox.core.tpcdi.platform_profile import (
    APPLY_INSERT_OVERWRITE,
    XML_CLIENT,
    TPCDIPlatformProfile,
)
from benchbox.core.tpcdi.profile_columns import MARKET_DATE_COLUMNS, staged_columns, table_column_types

COMPANION_PACKAGES = {"pymysql": "1.1.2"}
STRATEGIES = {
    "ingest": "stream_load",
    "xml": XML_CLIENT,
    "apply": APPLY_INSERT_OVERWRITE,
    "boolean": "boolean",
}
VALIDATION_REWRITES = (("alias_derived_tables", {}),)
APPENDIX_MODIFICATIONS = (
    "flag_comparisons_to_boolean",
    "aggregate_correlated_scalar_subqueries",
    "decorrelate_aggregate_scalar_subqueries",
)
TYPE_MAP = {"TIME": "VARCHAR(16)"}

TPCDI_PROFILE = TPCDIPlatformProfile(
    platform="starrocks",
    dialect="starrocks",
    admitted=True,
    largest_scale_passed=5,
    engine_package="pymysql",
    qualified_version="4.1.8",
    server_engine=True,
    companion_packages=COMPANION_PACKAGES,
    strategies=STRATEGIES,
    etl_rewrites=(
        ("alias_derived_tables", {}),
        ("year_window_extremes_to_month_joins", {"columns": MARKET_DATE_COLUMNS}),
        ("filtered_aggregates_to_conditional", {"dialect": "starrocks"}),
        ("drop_window_nulls_ordering", {"dialect": "starrocks"}),
        ("try_cast_to_cast", {"dialect": "starrocks"}),
        ("cast_time_to_text", {}),
        ("expand_star_exclude", {"columns": staged_columns()}),
        ("update_alias_removal", {"dialect": "starrocks"}),
        ("update_to_rebuild", {"columns": table_column_types()}),
        ("create_or_replace_table_to_drop_create", {"dialect": "starrocks"}),
    ),
    validation_rewrites=VALIDATION_REWRITES,
    appendix_modifications=APPENDIX_MODIFICATIONS,
    type_map=TYPE_MAP,
)
