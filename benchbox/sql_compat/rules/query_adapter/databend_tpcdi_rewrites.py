from __future__ import annotations

from benchbox.core.tpcdi.platform_profile import APPLY_SHADOW_SWAP, XML_CLIENT, TPCDIPlatformProfile
from benchbox.core.tpcdi.profile_columns import MARKET_DATE_COLUMNS, staged_columns, table_column_types

TRADE_LOOKUP_COLUMNS = {
    "TradeRaw": {"t_id": "BIGINT", "t_s_symb": "VARCHAR", "batchid": "INTEGER"},
    "TradeHistoryRaw": {"tradeid": "BIGINT", "th_dts": "TIMESTAMP", "status": "VARCHAR", "batchid": "INTEGER"},
    "DimSecurity": table_column_types()["DimSecurity"],
}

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
        ("prejoin_distinct_range_lookups", {"lookups": {"DimSecurity": "trades"}, "columns": TRADE_LOOKUP_COLUMNS}),
        ("year_window_extremes_to_month_joins", {"columns": MARKET_DATE_COLUMNS, "partition_null_safe": False}),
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
