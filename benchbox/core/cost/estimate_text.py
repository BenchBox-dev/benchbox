from collections.abc import Mapping
from typing import Any

NOT_A_BILL_ASSUMPTION = (
    "This timing-derived reference scenario is not metered usage, an actual cost, or a bill estimate."
)
CONCURRENCY_ASSUMPTION = (
    "Concurrent query runtimes are summed independently, so overlap can overstate single-warehouse "
    "wall-clock consumption."
)
EXCLUDED_CHARGES_ASSUMPTION = (
    "Startup, minimum billing, idle/auto-stop time, scaling overhead, discounts, and non-compute charges are excluded."
)
CURRENT_RATE_ASSUMPTION = (
    "Historical rates are not reconstructed; the selected reference rate is applied to this run's recorded timings."
)

_RUNTIME_METHODS = {
    "snowflake": "warehouse credits per hour × USD per credit",
    "databricks": "warehouse DBU per hour × USD per DBU",
    "databricks-df": "warehouse DBU per hour × USD per DBU",
    "firebolt": "FBU per node hour × nodes × clusters × USD per FBU",
    "redshift": "node count × USD per node hour",
    "synapse": "USD per dedicated pool hour",
    "fabric_dw": "SKU capacity units × USD per capacity unit hour",
}

_SIZING_KEYS = (
    "edition",
    "tier",
    "region",
    "warehouse_size",
    "node_type",
    "node_family",
    "node_count",
    "cluster_count",
    "dwu_level",
    "sku",
)


def runtime_estimate_method(platform: str) -> str:

    return f"sum of measured query runtime hours × {_RUNTIME_METHODS[platform]}"


def runtime_estimate_assumptions(
    config: Mapping[str, Any], tables: Mapping[str, str], *, overlap_checked: bool
) -> tuple[str, ...]:

    sizing = ", ".join(f"{key}={config[key]}" for key in _SIZING_KEYS if config.get(key) is not None)
    return (
        NOT_A_BILL_ASSUMPTION,
        "Every costed query execution's measured runtime is summed, so iterations scale the estimate.",
        *(() if overlap_checked else (CONCURRENCY_ASSUMPTION,)),
        EXCLUDED_CHARGES_ASSUMPTION,
        CURRENT_RATE_ASSUMPTION,
        f"Sizing comes from result metadata: {sizing}.",
        *(f"The {table} list rate was retrieved on {retrieved}." for table, retrieved in tables.items()),
        "The negotiated rate and invoice amount are unknown.",
    )
