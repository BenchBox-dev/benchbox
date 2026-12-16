from __future__ import annotations

from benchbox.core.read_primitives.simplification import Probe

_VARIANTS = range(1, 11)
_SHIPPING = "l_shipmode IN ('AIR', 'AIR REG') AND l_shipinstruct = 'DELIVER IN PERSON'"
_Q6_REVENUE = "SELECT SUM(l_extendedprice * l_discount) AS revenue FROM lineitem"
_Q19_REVENUE = "SELECT SUM(l_extendedprice * (1 - l_discount)) AS revenue FROM lineitem"
_Q19_BRANCHES = (
    ("Brand#12", "('SM CASE', 'SM BOX', 'SM PACK', 'SM PKG')", 1, 11, 5),
    ("Brand#23", "('MED BAG', 'MED BOX', 'MED PKG', 'MED PACK')", 10, 20, 10),
    ("Brand#34", "('LG CASE', 'LG BOX', 'LG PACK', 'LG PKG')", 20, 30, 15),
)


def _q19_branch(brand: str, containers: str, low: int, high: int, size: int, *, repeated: bool) -> str:
    parts = [
        f"p_brand = '{brand}'",
        f"p_container IN {containers}",
        f"l_quantity >= {low} AND l_quantity <= {high}",
        f"p_size BETWEEN 1 AND {size}",
    ]
    if repeated:
        parts = ["p_partkey = l_partkey", *parts, _SHIPPING]
    return "(" + " AND ".join(parts) + ")"


def _q19_repeated() -> str:
    branches = " OR ".join(_q19_branch(*branch, repeated=True) for branch in _Q19_BRANCHES)
    return f"{_Q19_REVENUE}, part WHERE {branches}"


def _q19_factored() -> str:
    branches = " OR ".join(_q19_branch(*branch, repeated=False) for branch in _Q19_BRANCHES)
    return f"{_Q19_REVENUE} JOIN part ON p_partkey = l_partkey WHERE {_SHIPPING} AND ({branches})"


_Q6_CANONICAL = (
    "l_shipdate >= DATE '1994-01-01' AND l_shipdate < DATE '1995-01-01' "
    "AND l_discount BETWEEN 0.05 AND 0.07 AND l_quantity < 24"
)
_Q6_DASHBOARD = (
    "l_shipdate >= DATE '1993-01-01' AND l_shipdate >= DATE '1994-01-01' "
    "AND l_shipdate < DATE '1995-01-01' AND l_shipdate < DATE '1996-01-01' "
    "AND l_discount BETWEEN 0.05 AND 0.07 AND l_quantity < 24 AND l_quantity < 50"
)


def _q6(predicate: str) -> str:
    return f"{_Q6_REVENUE} WHERE {predicate}"


def _ids(query: int) -> tuple[str, ...]:
    return tuple(f"{query}_v{variant}" for variant in _VARIANTS) + tuple(f"Q{query}v{variant}" for variant in _VARIANTS)


PROBES = (
    Probe("havoc_q6_canonical", "reference", _Q6_CANONICAL, None, False, statement=_q6(_Q6_CANONICAL)),
    Probe(
        "havoc_q6_dashboard_bounds",
        "dashboard_bounds",
        _Q6_DASHBOARD,
        "havoc_q6_canonical",
        False,
        selection_ids=_ids(6),
        statement=_q6(_Q6_DASHBOARD),
    ),
    Probe(
        "havoc_q19_factored",
        "reference",
        "join then shipping AND (A OR B OR C)",
        None,
        False,
        statement=_q19_factored(),
    ),
    Probe(
        "havoc_q19_repeated_join",
        "repeated_join",
        "join then (shipping AND A) OR (shipping AND B) OR (shipping AND C)",
        "havoc_q19_factored",
        False,
        selection_ids=_ids(19),
        statement=_q19_repeated(),
    ),
)

PAIR_CONTROL = Probe("scan_control", "control", "l_quantity > 0 OR l_extendedprice > 0", None, False)
