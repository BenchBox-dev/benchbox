from __future__ import annotations

import pytest

from benchbox.core.results.schema import _tuning_types_present
from benchbox.core.tuning.interface import PlatformOptimizationConfiguration, UnifiedTuningConfiguration

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_empty_maps_leave_the_serialized_configuration_unchanged():
    assert "clickhouse_settings" not in PlatformOptimizationConfiguration().to_dict()
    assert "clickhouse_query_settings" not in PlatformOptimizationConfiguration().to_dict()


def test_maps_round_trip_in_canonical_form():
    raw = {
        "clickhouse_settings": {"max_threads": 4, "optimize_read_in_order": True, "join_algorithm": "hash"},
        "clickhouse_query_settings": {"Data_Vault": {"Q5": {"query_plan_optimize_join_order_limit": 0}}},
    }

    config = PlatformOptimizationConfiguration.from_dict(raw)

    assert config.clickhouse_settings == {"join_algorithm": "hash", "max_threads": 4, "optimize_read_in_order": 1}
    assert config.clickhouse_query_settings == {"datavault": {"5": {"query_plan_optimize_join_order_limit": 0}}}
    assert PlatformOptimizationConfiguration.from_dict(config.to_dict()) == config


def test_the_maps_change_the_configuration_hash():
    plain = UnifiedTuningConfiguration()
    tuned = UnifiedTuningConfiguration.from_dict(
        {"platform_optimizations": {"clickhouse_settings": {"max_threads": 1}}}
    )

    assert plain.get_configuration_hash() != tuned.get_configuration_hash()


@pytest.mark.parametrize(
    "raw",
    [
        {"clickhouse_settings": {"max_threads; DROP TABLE t": 1}},
        {"clickhouse_settings": {"max_threads": [1]}},
        {"clickhouse_settings": {"max_threads": None}},
        {"clickhouse_settings": ["max_threads"]},
        {"clickhouse_query_settings": {"tpch": ["21"]}},
        {"clickhouse_query_settings": {"tpch": {"21": {"join_algorithm": {"a": 1}}}}},
        {"clickhouse_query_settings": {"tpch": {"21": {}, "Q21": {}}}},
        {"clickhouse_settings": {"use_query_cache": 1}},
        {"clickhouse_query_settings": {"tpch": {"3": {"enable_reads_from_query_cache": 1}}}},
        {"clickhouse_query_settings": {"tpch": {"3": {"enable_writes_to_query_cache": 1}}}},
        {"clickhouse_settings": {"use_uncompressed_cache": 1}},
        {"clickhouse_settings": {"join_use_nulls": 0}},
        {"clickhouse_settings": {"Join_Use_Nulls": 0}},
        {"clickhouse_query_settings": {"tpch": {"13": {"transform_null_in": 1}}}},
        {"clickhouse_settings": {"max_result_rows": 10}},
        {"clickhouse_settings": {"result_overflow_mode": "break"}},
        {"clickhouse_query_settings": {"tpch": {"18": {"group_by_overflow_mode": "any"}}}},
        {"clickhouse_settings": {"limit": 10}},
        {"clickhouse_settings": {"aggregate_functions_null_for_empty": 1}},
        {"clickhouse_settings": {"count_distinct_implementation": "uniq"}},
        {"clickhouse_settings": {"max_thread": 4}},
        {"clickhouse_query_settings": {"tpch": {"6": {"prefer_column_name_to_alias": 1}}}},
        {"clickhouse_allow_unknown_settings": True, "clickhouse_settings": {"join_use_nulls": 0}},
        {"clickhouse_allow_unknown_settings": True, "clickhouse_settings": {"partial_result_overflow_mode": "break"}},
        {"clickhouse_allow_unknown_settings": "yes", "clickhouse_settings": {"max_threads": 4}},
        {"clickhouse_settings": {"readonly": 1}},
        {"clickhouse_settings": {"max_memory_usage": "64GB"}},
        {"clickhouse_query_settings": {"tpch": {"21": {"max_execution_time": 3600}}}},
    ],
)
def test_invalid_maps_are_rejected(raw):
    with pytest.raises(ValueError, match="clickhouse"):
        PlatformOptimizationConfiguration.from_dict(raw)


@pytest.mark.parametrize(
    ("platform", "warned"),
    [
        ("clickhouse", False),
        ("clickhouse-server", False),
        ("clickhouse-local", False),
        ("chdb", False),
        ("duckdb", True),
    ],
)
def test_other_platforms_warn_that_the_maps_are_not_applied(platform, warned):
    config = UnifiedTuningConfiguration.from_dict(
        {"platform_optimizations": {"clickhouse_query_settings": {"tpch": {"21": {"join_algorithm": "hash"}}}}}
    )

    _errors, warnings = config.validate_for_platform_detailed(platform)

    assert any("clickhouse_settings" in warning for warning in warnings) is warned


def test_unknown_settings_apply_only_with_the_explicit_opt_in():
    raw = {
        "clickhouse_allow_unknown_settings": True,
        "clickhouse_settings": {"parallel_hash_join_threshold": 100000},
        "clickhouse_query_settings": {"tpch": {"9": {"query_plan_merge_filters": 1}}},
    }

    config = PlatformOptimizationConfiguration.from_dict(raw)

    assert config.clickhouse_settings == {"parallel_hash_join_threshold": 100000}
    assert config.to_dict()["clickhouse_allow_unknown_settings"] is True
    assert PlatformOptimizationConfiguration.from_dict(config.to_dict()) == config


def test_other_platforms_record_the_maps_as_dropped():
    from benchbox.core.tuning.applied_ledger import AppliedTuningLedger
    from benchbox.platforms.duckdb import DuckDBAdapter

    config = UnifiedTuningConfiguration.from_dict(
        {
            "platform_optimizations": {
                "clickhouse_settings": {"max_threads": 2},
                "clickhouse_query_settings": {"tpch": {"21": {"join_algorithm": "hash"}}},
            }
        }
    )
    adapter = DuckDBAdapter(tuning_enabled=True)
    adapter._applied_tuning_ledger = AppliedTuningLedger()

    adapter._drop_unhandled_clickhouse_settings(config)

    assert [item.intent for item in adapter._applied_tuning_ledger.dropped] == [
        "clickhouse_settings:max_threads",
        "clickhouse_query_settings:tpch.21.join_algorithm",
    ]


@pytest.mark.parametrize("key", ["clickhouse_settings", "clickhouse_query_settings"])
def test_either_map_reports_session_config_tuning(key):
    value = {"max_threads": 1} if key == "clickhouse_settings" else {"tpch": {"21": {"max_threads": 1}}}

    assert _tuning_types_present({"platform_optimizations": {key: value}}) == ["session_config"]
