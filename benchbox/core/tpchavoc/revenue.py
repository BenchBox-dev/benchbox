from __future__ import annotations

from contextlib import AbstractContextManager
from datetime import date
from decimal import Decimal
from typing import Any

from benchbox.core.tpch.parameter_extractor import get_tpch_query_extracted_parameters
from benchbox.utils.datagen_backend import resolve_bound_backend
from benchbox.utils.query_generation import QueryGeneratorHost, resolve_native_query_generator

REVENUE_QUERIES = (6, 19)
Q19_BRANCHES = (
    ("brand1", ["SM CASE", "SM BOX", "SM PACK", "SM PKG"], "quantity1", 1, 5),
    ("brand2", ["MED BAG", "MED BOX", "MED PKG", "MED PACK"], "quantity2", 1, 10),
    ("brand3", ["LG CASE", "LG BOX", "LG PACK", "LG PKG"], "quantity3", 1, 15),
)
SHIPPING = "l_shipmode IN ('AIR', 'AIR REG') AND l_shipinstruct = 'DELIVER IN PERSON'"


def seeded_revenue(benchmark: Any, query: int, seed: int, scale: float) -> dict[str, Any]:
    if isinstance(benchmark, QueryGeneratorHost):
        qgen = benchmark.selected_query_generator() if benchmark.uses_native_datagen else None
    else:
        qgen = resolve_native_query_generator(benchmark)
    return get_tpch_query_extracted_parameters(
        query, seed, scale, resolve_bound_backend(benchmark).name or "legacy", qgen=qgen
    )


def revenue_scope(
    benchmark: Any, seed: int | None, scale: float, stream: int, options: dict[str, Any] | None = None
) -> AbstractContextManager[None]:
    from benchbox.core.tpch.dataframe_queries import seeded_parameter_overrides

    backend = resolve_bound_backend(benchmark, options).name or "legacy"
    return seeded_parameter_overrides(seed, scale, stream, backend, qgen=resolve_native_query_generator(benchmark))


def revenue_inputs() -> dict[str, dict[str, Any]]:
    from benchbox.core.tpch.dataframe_queries import get_tpch_parameters

    return {
        str(q): {k: v.isoformat() if isinstance(v, date) else v for k, v in get_tpch_parameters(q).items()}
        for q in REVENUE_QUERIES
    }


def dashboard_bounds(params: dict[str, Any]) -> tuple[date, date, int]:
    start, end = params["start_date"], params["end_date"]
    span = end - start
    return start - span, end + span, params["quantity_limit"] * 2


def q6_bindings(overrides: dict[str, Any] | None) -> dict[str, Any]:
    from benchbox.core.tpch.dataframe_queries import get_tpch_parameters

    params = get_tpch_parameters(6)
    if overrides:
        params.update(overrides)
    start = date.fromisoformat(str(params["start_date"]))
    end = date.fromisoformat(str(params["end_date"]))
    return {
        "start_date": start,
        "end_date": end,
        "split_date": start + (end - start) // 2,
        "discount_low": Decimal(str(params["discount_low"])),
        "discount_high": Decimal(str(params["discount_high"])),
        "quantity_limit": int(params["quantity_limit"]),
    }


def q19_conditions(params: dict[str, Any], *, repeated: bool) -> str:
    branches = []
    for brand_key, containers, quantity_key, size_low, size_high in Q19_BRANCHES:
        brand = str(params[brand_key]).replace("'", "''")
        low = int(params[quantity_key])
        parts = [
            f"p_brand = '{brand}'",
            f"p_container IN {tuple(containers)}",
            f"l_quantity >= {low} AND l_quantity <= {low + 10}",
            f"p_size BETWEEN {size_low} AND {size_high}",
        ]
        if repeated:
            parts = ["p_partkey = l_partkey", *parts, SHIPPING]
        branches.append("(" + " AND ".join(parts) + ")")
    return " OR ".join(branches)


def q19_bindings(overrides: dict[str, Any] | None) -> dict[str, str]:
    from benchbox.core.tpch.dataframe_queries import get_tpch_parameters

    params = get_tpch_parameters(19)
    if overrides:
        params.update(overrides)
    return {"branches": q19_conditions(params, repeated=True)}
