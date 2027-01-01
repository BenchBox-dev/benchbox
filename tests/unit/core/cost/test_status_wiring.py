import pytest

import benchbox.core.cost.calculator as calculator_module
from benchbox.core.cost.calculator import CostCalculator

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


def test_stale_pricing_table_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(calculator_module, "get_pricing_age_days", lambda table=None: 313)

    calculator = CostCalculator()
    phase_cost = calculator.calculate_phase_cost(
        "power_test",
        [calculator.calculate_query_cost("snowflake", {"credits_used": 0.5}, {"region": "us-east-1"})],
    )
    benchmark_cost = calculator.calculate_benchmark_cost([phase_cost], {"platform": "snowflake"})
    normalized_cost, warnings = calculator.calculate_normalized_benchmark_cost(
        "snowflake",
        benchmark_cost,
        {"edition": "standard", "cloud": "aws", "region": "us-east-1", "warehouse_size": "MEDIUM"},
    )

    assert normalized_cost.cost_status == "unavailable"
    assert normalized_cost.normalized_cost_usd is None
    assert any("pricing tables are stale" in warning for warning in warnings)


@pytest.mark.usefixtures("fresh_pricing")
def test_fresh_pricing_table_emits_no_staleness_warning() -> None:
    calculator = CostCalculator()
    phase_cost = calculator.calculate_phase_cost(
        "power_test",
        [calculator.calculate_query_cost("snowflake", {"credits_used": 0.5}, {"region": "us-east-1"})],
    )
    benchmark_cost = calculator.calculate_benchmark_cost([phase_cost], {"platform": "snowflake"})
    normalized_cost, warnings = calculator.calculate_normalized_benchmark_cost(
        "snowflake",
        benchmark_cost,
        {"edition": "standard", "cloud": "aws", "region": "us-east-1", "warehouse_size": "MEDIUM"},
    )

    assert normalized_cost.cost_status == "normalized"
    assert not any("days old" in warning for warning in warnings)


@pytest.mark.usefixtures("fresh_pricing")
@pytest.mark.parametrize(
    ("cloud", "region", "price"),
    [
        ("aws", "AWS_EU_CENTRAL_1", 2.60),
        ("azure", "AZURE_AUSTRALIAEAST", 2.75),
        ("gcp", "GCP_EUROPE_WEST2", 2.70),
    ],
)
def test_snowflake_non_us_region_is_normalized_at_its_published_price(cloud, region, price) -> None:
    calculator = CostCalculator()
    config = {"edition": "standard", "cloud": cloud, "region": region, "warehouse_size": "MEDIUM"}
    query_cost = calculator.calculate_query_cost("snowflake", {"credits_used": 2.0}, config)
    assert query_cost is not None

    phase_cost = calculator.calculate_phase_cost("power_test", [query_cost])
    benchmark_cost = calculator.calculate_benchmark_cost([phase_cost], {"platform": "snowflake"})
    normalized_cost, warnings = calculator.calculate_normalized_benchmark_cost("snowflake", benchmark_cost, config)

    assert warnings == []
    assert normalized_cost.cost_status == "normalized"
    assert float(normalized_cost.normalized_cost_usd) == pytest.approx(2.0 * price)


@pytest.mark.usefixtures("fresh_pricing")
def test_athena_sao_paulo_publishes_regional_rate() -> None:
    calculator = CostCalculator()
    query_cost = calculator.calculate_query_cost("athena", {"data_scanned_bytes": 10**12}, {"region": "sa-east-1"})
    assert query_cost is not None
    assert query_cost.compute_cost == pytest.approx(9.0)

    phase_cost = calculator.calculate_phase_cost("power_test", [query_cost])
    benchmark_cost = calculator.calculate_benchmark_cost([phase_cost], {"platform": "athena"})
    normalized_cost, warnings = calculator.calculate_normalized_benchmark_cost(
        "athena", benchmark_cost, {"region": "sa-east-1", "cloud": "aws"}
    )

    assert normalized_cost.cost_status == "normalized"
    assert normalized_cost.normalized_cost_usd == pytest.approx(9.0)
    assert not any("athena_price_per_tb" in warning for warning in warnings)


def test_athena_unlisted_region_is_unavailable() -> None:
    calculator = CostCalculator()
    query_cost = calculator.calculate_query_cost("athena", {"data_scanned_bytes": 10**12}, {"region": "moon-east-1"})
    assert query_cost is not None
    assert query_cost.compute_cost == pytest.approx(5.0)

    phase_cost = calculator.calculate_phase_cost("power_test", [query_cost])
    benchmark_cost = calculator.calculate_benchmark_cost([phase_cost], {"platform": "athena"})
    normalized_cost, warnings = calculator.calculate_normalized_benchmark_cost(
        "athena", benchmark_cost, {"region": "moon-east-1", "cloud": "aws"}
    )

    assert normalized_cost.cost_status == "unavailable"
    assert normalized_cost.normalized_cost_usd is None
    assert any("athena_price_per_tb" in warning for warning in warnings)


def test_synapse_serverless_unlisted_region_is_unavailable() -> None:
    calculator = CostCalculator()
    query_cost = calculator.calculate_query_cost(
        "synapse",
        {"bytes_processed": 1024**4},
        {"mode": "serverless", "region": "moon-central9"},
    )
    assert query_cost is not None

    phase_cost = calculator.calculate_phase_cost("power_test", [query_cost])
    benchmark_cost = calculator.calculate_benchmark_cost([phase_cost], {"platform": "synapse"})
    normalized_cost, warnings = calculator.calculate_normalized_benchmark_cost(
        "synapse",
        benchmark_cost,
        {"mode": "serverless", "region": "moon-central9", "cloud": "azure"},
    )

    assert normalized_cost.cost_status == "unavailable"
    assert normalized_cost.normalized_cost_usd is None
    assert any("synapse_serverless_price_per_tb" in warning for warning in warnings)


@pytest.mark.usefixtures("fresh_pricing")
def test_verified_regions_stay_normalized() -> None:
    calculator = CostCalculator()

    athena_cost = calculator.calculate_query_cost("athena", {"data_scanned_bytes": 1024**4}, {"region": "us-east-1"})
    assert athena_cost is not None
    athena_bench = calculator.calculate_benchmark_cost(
        [calculator.calculate_phase_cost("power_test", [athena_cost])], {"platform": "athena"}
    )
    athena_norm, _ = calculator.calculate_normalized_benchmark_cost(
        "athena", athena_bench, {"region": "us-east-1", "cloud": "aws"}
    )
    assert athena_norm.cost_status == "normalized"

    synapse_cost = calculator.calculate_query_cost(
        "synapse",
        {"bytes_processed": 1024**4},
        {"mode": "serverless", "region": "eastus"},
    )
    assert synapse_cost is not None
    synapse_bench = calculator.calculate_benchmark_cost(
        [calculator.calculate_phase_cost("power_test", [synapse_cost])], {"platform": "synapse"}
    )
    synapse_norm, _ = calculator.calculate_normalized_benchmark_cost(
        "synapse",
        synapse_bench,
        {"mode": "serverless", "region": "eastus", "cloud": "azure"},
    )
    assert synapse_norm.cost_status == "normalized"

    databricks_cost = calculator.calculate_query_cost(
        "databricks",
        {"execution_time_seconds": 3600.0},
        {
            "cloud": "aws",
            "tier": "premium",
            "workload_type": "serverless_sql",
            "cluster_size_dbu_per_hour": 1.0,
            "region": "us-east-1",
        },
    )
    assert databricks_cost is not None
    databricks_bench = calculator.calculate_benchmark_cost(
        [calculator.calculate_phase_cost("power_test", [databricks_cost])],
        {"platform": "databricks"},
    )
    databricks_norm, databricks_warnings = calculator.calculate_normalized_benchmark_cost(
        "databricks",
        databricks_bench,
        {
            "cloud": "aws",
            "tier": "premium",
            "workload_type": "serverless_sql",
            "cluster_size_dbu_per_hour": 1.0,
            "warehouse_size": "2X-Small",
            "cluster_count": 1,
            "region": "us-east-1",
        },
    )
    assert databricks_norm.cost_status == "normalized"
    assert databricks_warnings == []


def test_fallback_marker_emits_one_warning_per_table() -> None:
    calculator = CostCalculator()
    query_costs = [
        calculator.calculate_query_cost("athena", {"data_scanned_bytes": 1024**4}, {"region": "moon-east-1"})
        for _ in range(3)
    ]
    assert all(query_cost is not None for query_cost in query_costs)
    benchmark_cost = calculator.calculate_benchmark_cost(
        [calculator.calculate_phase_cost("power_test", [qc for qc in query_costs if qc is not None])],
        {"platform": "athena"},
    )
    normalized_cost, warnings = calculator.calculate_normalized_benchmark_cost(
        "athena", benchmark_cost, {"region": "moon-east-1", "cloud": "aws"}
    )

    assert normalized_cost.cost_status == "unavailable"
    fallback_warnings = [warning for warning in warnings if "fallback pricing used" in warning]
    assert len(fallback_warnings) == 1


@pytest.mark.usefixtures("fresh_pricing")
@pytest.mark.parametrize(
    ("platform", "config"),
    [
        ("databricks", {"cloud": "aws", "tier": "premium", "cluster_size_dbu_per_hour": 4.0}),
        ("firebolt", {"node_type": "m", "node_family": "storage_optimized", "node_count": 1, "edition": "standard"}),
        ("snowflake", {"cloud": "aws", "edition": "standard", "warehouse_type": "standard"}),
    ],
)
@pytest.mark.parametrize(("concurrent_streams", "expected"), [(1, "normalized"), (2, "unavailable")])
def test_overlapping_runtime_estimates_are_not_normalized(platform, config, concurrent_streams, expected) -> None:
    calculator = CostCalculator()
    config = {
        "warehouse_generation": "1",
        "warehouse_size": "X-Small",
        "cluster_count": 1,
        "cloud": "aws",
        "region": "us-east-1",
        **config,
    }
    query_cost = calculator.calculate_query_cost(platform, {"execution_time_seconds": 60.0}, config)
    assert query_cost is not None
    phase_cost = calculator.calculate_phase_cost("throughput_test", [query_cost, query_cost])
    phase_cost.concurrent_streams = concurrent_streams
    benchmark_cost = calculator.calculate_benchmark_cost([phase_cost], {"platform": platform})

    normalized_cost, warnings = calculator.calculate_normalized_benchmark_cost(platform, benchmark_cost, config)

    assert normalized_cost.cost_status == expected
    assert any("overlap concurrent streams" in warning for warning in warnings) is (concurrent_streams > 1)


@pytest.mark.usefixtures("fresh_pricing")
@pytest.mark.parametrize(
    ("missing", "platform"),
    [
        ("cluster_count", "databricks"),
        ("cluster_count", "snowflake"),
        ("warehouse_type", "snowflake"),
        ("warehouse_generation", "snowflake"),
    ],
)
def test_runtime_estimate_without_a_recorded_input_is_not_normalized(missing, platform) -> None:
    calculator = CostCalculator()
    config = {
        "cloud": "aws",
        "region": "us-east-1",
        "edition": "standard",
        "tier": "premium",
        "warehouse_size": "X-Small",
        "cluster_size_dbu_per_hour": 4.0,
        "cluster_count": 1,
        "warehouse_type": "standard",
        "warehouse_generation": "1",
    }
    del config[missing]
    query_cost = calculator.calculate_query_cost(platform, {"execution_time_seconds": 60.0}, config)
    assert query_cost is not None
    benchmark_cost = calculator.calculate_benchmark_cost(
        [calculator.calculate_phase_cost("power_test", [query_cost])], {"platform": platform}
    )

    normalized_cost, warnings = calculator.calculate_normalized_benchmark_cost(platform, benchmark_cost, config)

    assert normalized_cost.cost_status == "unavailable"
    assert warnings == [f"normalized cost unavailable: {missing} metadata missing for {platform}"]


@pytest.mark.parametrize("warehouse", [{"warehouse_type": "snowpark-optimized"}, {"warehouse_generation": "2"}])
def test_snowflake_warehouse_without_a_published_rate_is_not_estimated(warehouse) -> None:
    config = {"region": "us-east-1", "warehouse_size": "X-Small", **warehouse}
    assert CostCalculator().calculate_query_cost("snowflake", {"execution_time_seconds": 60.0}, config) is None
