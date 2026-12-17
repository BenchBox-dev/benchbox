from __future__ import annotations

from benchbox.core.read_primitives.simplification import Probe
from benchbox.core.tpchavoc.revenue import SHIPPING, dashboard_bounds, q6_bindings, q19_conditions

_Q6_REVENUE = "SELECT SUM(l_extendedprice * l_discount) AS revenue FROM lineitem WHERE"
_Q19_REVENUE = "SELECT SUM(l_extendedprice * (1 - l_discount)) AS revenue FROM lineitem"


def _ids(query: int) -> tuple[str, ...]:
    return tuple(key for v in range(1, 11) for key in (f"{query}_v{v}", f"Q{query}v{v}"))


def revenue_probes() -> tuple[Probe, ...]:
    from benchbox.core.tpch.dataframe_queries import get_tpch_parameters

    params = q6_bindings(None)
    start, end, quantity = dashboard_bounds(params)
    canonical = (
        f"l_shipdate >= DATE '{params['start_date']}' AND l_shipdate < DATE '{params['end_date']}' "
        f"AND l_discount BETWEEN {params['discount_low']} AND {params['discount_high']} "
        f"AND l_quantity < {params['quantity_limit']}"
    )
    dashboard = (
        f"l_shipdate >= DATE '{start}' AND {canonical} AND l_shipdate < DATE '{end}' AND l_quantity < {quantity}"
    )
    shipping = get_tpch_parameters(19)
    factored = f"{SHIPPING} AND ({q19_conditions(shipping, repeated=False)})"
    repeated = q19_conditions(shipping, repeated=True)
    return (
        Probe("havoc_q6_canonical", "reference", canonical, None, False, statement=f"{_Q6_REVENUE} {canonical}"),
        Probe(
            "havoc_q6_dashboard_bounds",
            "dashboard_bounds",
            dashboard,
            "havoc_q6_canonical",
            False,
            selection_ids=_ids(6),
            statement=f"{_Q6_REVENUE} {dashboard}",
        ),
        Probe(
            "havoc_q19_factored",
            "reference",
            "join then shipping AND (A OR B OR C)",
            None,
            False,
            statement=f"{_Q19_REVENUE} JOIN part ON p_partkey = l_partkey WHERE {factored}",
        ),
        Probe(
            "havoc_q19_repeated_join",
            "repeated_join",
            "join then (shipping AND A) OR (shipping AND B) OR (shipping AND C)",
            "havoc_q19_factored",
            False,
            selection_ids=_ids(19),
            statement=f"{_Q19_REVENUE}, part WHERE {repeated}",
        ),
    )


PAIR_CONTROL = Probe("scan_control", "control", "l_quantity > 0 OR l_extendedprice > 0", None, False)
