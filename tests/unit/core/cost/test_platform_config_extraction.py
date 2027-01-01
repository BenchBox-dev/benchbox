from __future__ import annotations

from types import SimpleNamespace

import pytest

from benchbox.core.cost.calculator import CostCalculator
from benchbox.core.cost.integration import _calculate_phase_costs, _extract_platform_config_from_results

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _results_with(platform_info: dict[str, object]) -> SimpleNamespace:
    return SimpleNamespace(platform_info=platform_info)


class TestGenericCloudRegionFallback:
    def test_athena_extracts_cloud_aws_and_region_from_platform_info(self) -> None:
        config = _extract_platform_config_from_results(
            _results_with(
                {
                    "platform_type": "athena",
                    "cloud_provider": "aws",
                    "region": "us-west-2",
                }
            )
        )
        assert config["platform_type"] == "athena"
        assert config["cloud"] == "aws"
        assert config["region"] == "us-west-2"
        assert "_defaulted_fields" not in config

    def test_athena_resolves_aws_from_platform_identity_and_omits_region(self) -> None:
        config = _extract_platform_config_from_results(_results_with({"platform_type": "athena"}))

        assert config["cloud"] == "aws"

        assert "region" not in config
        assert config["_defaulted_fields"] == ["region"]

    def test_azure_synapse_extracts_azure_cloud(self) -> None:
        config = _extract_platform_config_from_results(
            _results_with(
                {
                    "platform_type": "azure_synapse",
                    "region": "westeurope",
                }
            )
        )
        assert config["cloud"] == "azure"
        assert config["region"] == "westeurope"

        assert "_defaulted_fields" not in config

    def test_azure_synapse_omits_region_when_missing(self) -> None:
        config = _extract_platform_config_from_results(_results_with({"platform_type": "azure_synapse"}))
        assert config["cloud"] == "azure"
        assert "region" not in config
        assert config["_defaulted_fields"] == ["region"]

    def test_existing_snowflake_branch_still_runs(self) -> None:
        config = _extract_platform_config_from_results(
            _results_with(
                {
                    "platform_type": "snowflake",
                    "cloud_provider": "aws",
                    "region": "us-east-1",
                    "edition": "enterprise",
                    "configuration": {"warehouse_size": "MEDIUM"},
                }
            )
        )
        assert config["platform_type"] == "snowflake"
        assert config["edition"] == "enterprise"
        assert config["warehouse_size"] == "MEDIUM"
        assert config["cloud"] == "aws"
        assert config["region"] == "us-east-1"


class TestDatabricksRecordedInputs:
    def _config(self, **compute: object) -> dict:
        results = _results_with(
            {
                "platform_type": "databricks",
                "cloud_provider": "aws",
                "region": "us-east-1",
                "compute_configuration": compute,
            }
        )
        return _extract_platform_config_from_results(results)

    def test_missing_warehouse_size_has_no_estimate(self) -> None:
        config = self._config(warehouse_type="PRO")

        cost = CostCalculator().calculate_query_cost("databricks", {"execution_time_seconds": 60.0}, config)

        assert cost is None
        calculator = CostCalculator()
        benchmark_cost = calculator.calculate_benchmark_cost([], {"platform": "databricks"})
        _, warnings = calculator.calculate_normalized_benchmark_cost("databricks", benchmark_cost, config)
        assert any("warehouse size is missing or unknown" in warning for warning in warnings)

    def test_unrecorded_tier_and_unknown_warehouse_type_are_defaulted(self) -> None:
        config = self._config(warehouse_type="TYPE_UNSPECIFIED", warehouse_size="Small")

        assert {"tier", "workload_type"} <= set(config["_defaulted_fields"])


@pytest.mark.parametrize(("stream_ids", "expected"), [((0, 0), 1), ((0, 1), 2)])
def test_flat_query_results_record_overlapping_streams(stream_ids, expected) -> None:
    results = SimpleNamespace(
        execution_phases=None,
        test_execution_type="standard",
        query_results=[
            {"query_id": f"Q{n}", "stream_id": stream, "resource_usage": {"credits_used": 1.0}}
            for n, stream in enumerate(stream_ids)
        ],
    )

    phases = _calculate_phase_costs(results, "snowflake", {"region": "us-east-1"}, CostCalculator())

    assert (phases[0].concurrent_streams or 1) == expected


@pytest.mark.parametrize(
    ("test_type", "stream_ids", "expected"),
    [("standard", (0, 0), 1), ("standard", (0, 1), 2), ("combined", (0, 0), 2)],
)
def test_power_phase_holding_a_combined_run_records_overlapping_streams(test_type, stream_ids, expected) -> None:
    executions = [SimpleNamespace(stream_id=str(stream), resource_usage={"credits_used": 1.0}) for stream in stream_ids]
    results = SimpleNamespace(
        execution_phases=SimpleNamespace(
            power_test=SimpleNamespace(query_executions=executions), throughput_test=None, maintenance_test=None
        ),
        test_execution_type=test_type,
        query_results=[],
    )

    phases = _calculate_phase_costs(results, "snowflake", {"region": "us-east-1"}, CostCalculator())

    assert phases[0].concurrent_streams == expected


@pytest.mark.parametrize("recorded", [{"min_cluster_count": 1}, {"max_cluster_count": 1}])
def test_one_sided_cluster_count_is_not_a_single_cluster(recorded) -> None:
    results = _results_with(
        {
            "platform_type": "databricks",
            "cloud_provider": "aws",
            "region": "us-east-1",
            "compute_configuration": {"warehouse_type": "PRO", "warehouse_size": "Small", **recorded},
        }
    )
    config = _extract_platform_config_from_results(results)

    assert CostCalculator().calculate_query_cost("databricks", {"execution_time_seconds": 60.0}, config) is None
