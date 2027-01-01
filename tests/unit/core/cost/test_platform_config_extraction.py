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
