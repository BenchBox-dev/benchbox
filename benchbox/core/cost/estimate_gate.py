from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from benchbox.core.cost.models import BenchmarkCost, QueryCost

RUNTIME_ESTIMATE_PLATFORMS = {
    "snowflake": "Snowflake",
    "databricks": "Databricks",
    "databricks-df": "Databricks",
    "firebolt": "Firebolt",
}


@dataclass(frozen=True)
class EstimateVerdict:
    cluster_count: int = 1
    refusals: tuple[str, ...] = ()
    withheld: tuple[str, ...] = ()


def recorded_cluster_inputs(minimum: Any, maximum: Any) -> dict[str, int | None]:

    if minimum is None and maximum is None:
        return {}
    return {"cluster_count": int(minimum) if minimum == maximum else None}


def has_runtime_estimate(query_costs: list[QueryCost]) -> bool:

    return any(
        query.pricing_details.get("credits_used_estimated") or query.pricing_details.get("is_estimated")
        for query in query_costs
    )


def has_concurrent_runtime_estimates(benchmark_cost: BenchmarkCost) -> bool:

    return any(
        (phase.concurrent_streams or 1) > 1 and has_runtime_estimate(phase.query_costs or [])
        for phase in benchmark_cost.phase_costs or []
    )


def _row_value(row: Any, key: str) -> Any:
    return row.get(key) if isinstance(row, Mapping) else getattr(row, key, None)


def costed_rows_overlap(rows: list[Any], test_execution_type: str | None) -> bool:

    test_types = [_row_value(row, "test_type") for row in rows]
    streams = {
        None if (stream := _row_value(row, "stream_id")) is None else str(stream)
        for row, test_type in zip(rows, test_types)
        if test_type == "throughput"
    }
    if streams and (None in streams or len(streams) > 1 or "maintenance" in test_types):
        return True
    return None in test_types and test_execution_type in ("throughput", "combined")


def judge_publication(platform: str, config: Mapping[str, Any]) -> tuple[str, ...]:

    if platform not in RUNTIME_ESTIMATE_PLATFORMS:
        return ()
    reasons: list[str] = []
    if unpriced := config.get("unpriced_query_count"):
        reasons.append(f"{unpriced} executed queries have no cost")
    if config.get("uncosted_refresh_functions"):
        reasons.append("refresh functions ran and are not costed")
    if platform == "snowflake" and str(config.get("query_acceleration")).strip().lower() == "true":
        reasons.append("Snowflake query acceleration is billed separately and is not included")
    serverless = config.get("workload_type") in ("serverless_sql", "sql_serverless")
    if RUNTIME_ESTIMATE_PLATFORMS[platform] == "Databricks" and not serverless:
        reasons.append("the cloud provider bills the machines of this Databricks compute type separately")
    return tuple(reasons)


def judge_runtime_estimate(platform: str, config: Mapping[str, Any], *, overlapping: bool = False) -> EstimateVerdict:

    label = RUNTIME_ESTIMATE_PLATFORMS.get(platform)
    if label is None:
        return EstimateVerdict()
    refusals: list[str] = []
    withheld: list[str] = []
    if overlapping:
        withheld.append(f"runtime-estimated {label} costs overlap concurrent streams")

    count = config.get("cluster_count")
    if count is None:
        if "cluster_count" in config or platform == "firebolt":
            refusals.append(f"{platform} running cluster count is unknown")
        else:
            withheld.append(f"cluster_count metadata missing for {platform}")

    if platform == "snowflake":
        for key, published in (
            ("warehouse_type", ("standard", "standard-warehouse")),
            ("warehouse_generation", ("1",)),
        ):
            value = config.get(key)
            if value is None:
                withheld.append(f"{key} metadata missing for {platform}")
            elif str(value).strip().lower().replace("_", "-") not in published:
                refusals.append(f"snowflake {key} '{value}' has no published credit rate")
    elif platform in ("databricks", "databricks-df") and config.get("cluster_size_dbu_per_hour") is None:
        if config.get("execution_mode") == "dataframe":
            refusals.append("databricks DataFrame runs use a cluster whose DBU per hour is not recorded")
        else:
            refusals.append("databricks warehouse size is missing or unknown, so it has no DBU per hour")

    return EstimateVerdict(cluster_count=count or 1, refusals=tuple(refusals), withheld=tuple(withheld))
