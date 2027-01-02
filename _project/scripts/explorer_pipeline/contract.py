from __future__ import annotations

EXPLORER_BUILD_CONTRACT_VERSION = "6"
EXPLORER_MINIMUM_READ_MODEL_VERSION = 17
EXPLORER_TRANSLATOR_READ_MODEL_VERSION = 18
EXPLORER_QPH_READ_MODEL_VERSION = 19
EXPLORER_HARDWARE_READ_MODEL_VERSION = 20
EXPLORER_CORPUS_READ_MODEL_VERSION = 21
EXPLORER_SEQUENCE_READ_MODEL_VERSION = 22
EXPLORER_WORKLOAD_READ_MODEL_VERSION = 23
EXPLORER_RESOURCE_SETTINGS_READ_MODEL_VERSION = 24
EXPLORER_PRODUCER_READ_MODEL_VERSION = 25
EXPLORER_MONEY_READ_MODEL_VERSION = 26
EXPLORER_TABLE_MODE_READ_MODEL_VERSION = 27
EXPLORER_TIMING_METHOD_READ_MODEL_VERSION = 28
EXPLORER_MACHINE_LOAD_READ_MODEL_VERSION = 29
EXPLORER_READ_MODEL_VERSION = EXPLORER_TIMING_METHOD_READ_MODEL_VERSION
SELECTABLE_READ_MODEL_VERSIONS = (
    EXPLORER_MINIMUM_READ_MODEL_VERSION,
    EXPLORER_TRANSLATOR_READ_MODEL_VERSION,
    EXPLORER_QPH_READ_MODEL_VERSION,
    EXPLORER_HARDWARE_READ_MODEL_VERSION,
    EXPLORER_CORPUS_READ_MODEL_VERSION,
    EXPLORER_SEQUENCE_READ_MODEL_VERSION,
    EXPLORER_WORKLOAD_READ_MODEL_VERSION,
    EXPLORER_RESOURCE_SETTINGS_READ_MODEL_VERSION,
    EXPLORER_PRODUCER_READ_MODEL_VERSION,
    EXPLORER_MONEY_READ_MODEL_VERSION,
    EXPLORER_TABLE_MODE_READ_MODEL_VERSION,
    EXPLORER_TIMING_METHOD_READ_MODEL_VERSION,
    EXPLORER_MACHINE_LOAD_READ_MODEL_VERSION,
)
TRANSLATOR_RESULT_COLUMNS = (
    ("translator_version", "VARCHAR"),
    ("translator_fork_sha", "VARCHAR"),
    ("translator_version_source", "VARCHAR"),
)
QPH_RESULT_COLUMNS = (
    ("qphh_at_size", "DOUBLE"),
    ("qphds_at_size", "DOUBLE"),
    ("load_scope", "VARCHAR"),
    ("transactional_steps", "VARCHAR"),
)
HARDWARE_RESULT_COLUMNS = (
    ("hardware_class", "VARCHAR"),
    ("hardware_score", "DOUBLE"),
    ("hardware_basis", "VARCHAR"),
    ("hardware_table_version", "VARCHAR"),
    ("service_size", "VARCHAR"),
    ("known_defect_reason", "VARCHAR"),
    ("benchbox_version", "VARCHAR"),
    ("benchbox_version_basis", "VARCHAR"),
)
CORPUS_RESULT_COLUMNS = (
    ("corpus_class", "VARCHAR"),
    ("corpus_lanes", "VARCHAR"),
    ("corpus_labels", "VARCHAR"),
    ("comparison_identity", "VARCHAR"),
    ("comparison_version", "VARCHAR"),
    ("version_is_release", "BOOLEAN"),
    ("observed_engine", "VARCHAR"),
    ("row_count_evidence_label", "VARCHAR"),
    ("iteration_label", "VARCHAR"),
)
RESULT_LANE_SCORE_COLUMNS = (
    ("result_id", "VARCHAR"),
    ("lane", "VARCHAR"),
    ("score", "DOUBLE"),
    ("score_source", "VARCHAR"),
)
IDENTITY_MEDIAN_COLUMNS = (
    ("cohort_key", "VARCHAR"),
    ("lane", "VARCHAR"),
    ("platform_id", "VARCHAR"),
    ("variant_id", "VARCHAR"),
    ("tuning_mode", "VARCHAR"),
    ("comparison_version", "VARCHAR"),
    ("version_is_release", "BOOLEAN"),
    ("run_count", "INTEGER"),
    ("median_score", "DOUBLE"),
    ("spread", "DOUBLE"),
    ("is_leaderboard_version", "BOOLEAN"),
    ("rank", "INTEGER"),
    ("total_in_cohort", "INTEGER"),
    ("ranking_exclusion_reason", "VARCHAR"),
)
CORPUS_RANKING_COLUMNS = (
    ("cohort_key", "VARCHAR"),
    ("lane", "VARCHAR"),
    ("comparison_version", "VARCHAR"),
)
SEQUENCE_COHORT_COLUMNS = (("power_sequence", "VARCHAR"),)
WORKLOAD_COHORT_COLUMNS = (("workload_revision", "VARCHAR"),)
RESOURCE_SETTINGS_COLUMNS = (
    ("result_id", "VARCHAR"),
    ("thread_limit", "VARCHAR"),
    ("thread_limit_applied", "BOOLEAN"),
    ("thread_limit_note", "VARCHAR"),
    ("memory_limit", "VARCHAR"),
    ("memory_limit_applied", "BOOLEAN"),
    ("memory_limit_note", "VARCHAR"),
)
RESULT_PRODUCER_COLUMNS = (
    ("result_id", "VARCHAR"),
    ("producer", "VARCHAR"),
)
MONEY_RESULT_COLUMNS = (
    ("money_arithmetic", "VARCHAR"),
    ("money_float_exceptions", "VARCHAR"),
)
TABLE_MODE_COHORT_COLUMNS = (("table_mode", "VARCHAR"),)
TABLE_MODE_RESULT_COLUMNS = (
    ("table_mode", "VARCHAR"),
    ("external_format", "VARCHAR"),
)
TIMING_METHOD_RESULT_COLUMNS = (("timing_method", "INTEGER"),)
MACHINE_LOAD_RESULT_COLUMNS = (
    ("start_load_1m_per_cpu", "DOUBLE"),
    ("start_load_5m_per_cpu", "DOUBLE"),
    ("other_programs_cores", "DOUBLE"),
    ("other_programs_unknown_reason", "VARCHAR"),
)
EXPLORER_READ_MODEL_COMPATIBILITY = {
    "minimum_supported": EXPLORER_MINIMUM_READ_MODEL_VERSION,
    "newer_policy": "warn-and-continue",
}

EXPLORER_BUILD_CONTRACT = {
    "version": EXPLORER_BUILD_CONTRACT_VERSION,
    "read_model_version": EXPLORER_READ_MODEL_VERSION,
    "read_model_compatibility": EXPLORER_READ_MODEL_COMPATIBILITY,
    "command": "uv run -- python _project/scripts/explorer_publish.py build",
    "flags": [
        "--data-dir",
        "--output",
        "--trust-label",
        "--visibility",
    ],
    "outputs": {
        "required": [
            "results.duckdb",
            "bundles/{result_id}.json",
        ],
        "removed_legacy": [
            "manifest.json",
            "benchmarks/",
            "details/",
            "compare/",
            "meta_leaderboard.json",
            "short_ids.json",
            "results_schema.json",
        ],
    },
}

__all__ = [
    "CORPUS_RANKING_COLUMNS",
    "CORPUS_RESULT_COLUMNS",
    "EXPLORER_BUILD_CONTRACT",
    "EXPLORER_CORPUS_READ_MODEL_VERSION",
    "IDENTITY_MEDIAN_COLUMNS",
    "RESULT_LANE_SCORE_COLUMNS",
    "EXPLORER_BUILD_CONTRACT_VERSION",
    "EXPLORER_MINIMUM_READ_MODEL_VERSION",
    "EXPLORER_QPH_READ_MODEL_VERSION",
    "EXPLORER_READ_MODEL_COMPATIBILITY",
    "EXPLORER_READ_MODEL_VERSION",
    "EXPLORER_HARDWARE_READ_MODEL_VERSION",
    "HARDWARE_RESULT_COLUMNS",
    "EXPLORER_MONEY_READ_MODEL_VERSION",
    "MONEY_RESULT_COLUMNS",
    "TABLE_MODE_COHORT_COLUMNS",
    "TABLE_MODE_RESULT_COLUMNS",
    "TIMING_METHOD_RESULT_COLUMNS",
    "EXPLORER_TIMING_METHOD_READ_MODEL_VERSION",
    "MACHINE_LOAD_RESULT_COLUMNS",
    "EXPLORER_MACHINE_LOAD_READ_MODEL_VERSION",
    "RESOURCE_SETTINGS_COLUMNS",
    "RESULT_PRODUCER_COLUMNS",
    "EXPLORER_PRODUCER_READ_MODEL_VERSION",
    "EXPLORER_TRANSLATOR_READ_MODEL_VERSION",
    "QPH_RESULT_COLUMNS",
    "SEQUENCE_COHORT_COLUMNS",
    "EXPLORER_SEQUENCE_READ_MODEL_VERSION",
    "WORKLOAD_COHORT_COLUMNS",
    "EXPLORER_RESOURCE_SETTINGS_READ_MODEL_VERSION",
    "EXPLORER_WORKLOAD_READ_MODEL_VERSION",
    "SELECTABLE_READ_MODEL_VERSIONS",
    "TRANSLATOR_RESULT_COLUMNS",
]
