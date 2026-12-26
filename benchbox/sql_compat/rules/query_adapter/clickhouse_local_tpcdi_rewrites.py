from __future__ import annotations

from benchbox.core.tpcdi.platform_profile import APPLY_SHADOW_SWAP, XML_CLIENT, TPCDIPlatformProfile
from benchbox.core.tpcdi.schema import CORE_TABLES, TABLES

PLACEHOLDER_TYPES = {
    "batch_id": "INT",
    "batch": "INT",
    "latest_batch": "INT",
    "value": "BIGINT",
}

TPCDI_PROFILE = TPCDIPlatformProfile(
    platform="clickhouse-local",
    dialect="clickhouse",
    admitted=True,
    largest_scale_passed=10,
    engine_package="chdb",
    qualified_version="4.5.0",
    strategies={
        "ingest": "chdb_csv",
        "xml": XML_CLIENT,
        "apply": APPLY_SHADOW_SWAP,
        "boolean": "boolean",
    },
    etl_rewrites=(
        ("exact_decimal_quotients", {"decimal_scaled_integers": True}),
        (
            "update_to_rebuild",
            {
                "columns": {
                    table: {column["name"]: column["type"] for column in spec["columns"]}
                    for table, spec in CORE_TABLES.items()
                }
            },
        ),
        (
            "year_range_frames_to_numeric_key",
            {"columns": {"DailyMarketRaw": {"dm_date": "DATE"}, "DimDate": {"DateValue": "DATE"}}},
        ),
        ("wide_date_types", {}),
        ("alias_qualified_projections", {"top_level": True}),
        ("lowercase_identifiers", {"patterns": [r"^.*$"]}),
        ("type_placeholders", {"types": PLACEHOLDER_TYPES, "default": "VARCHAR"}),
        ("rebuild_table_keeping_definition", {"dialect": "clickhouse"}),
    ),
    visibility_modifications=("statement_timestamp_microseconds",),
    appendix_modifications=(
        "cast_message_data_to_bigint",
        "aggregate_correlated_scalar_subqueries",
        "decorrelate_aggregate_scalar_subqueries",
        "alias_qualified_projections",
        "lowercase_identifiers",
    ),
    type_map={"TIME": "Time", "DATE": "Date32", "TIMESTAMP": "DateTime64(6)"},
    ddl_options={
        "layouts": {
            spec["name"]: {
                "engine": "MergeTree()",
                "sort_by": ["tuple()"],
                "nullable_columns": [column["name"] for column in spec["columns"] if not column.get("not_null")],
            }
            for spec in TABLES.values()
        }
    },
)
