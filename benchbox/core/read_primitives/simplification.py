from __future__ import annotations

from dataclasses import KW_ONLY, dataclass


@dataclass(frozen=True)
class Probe:
    query_id: str
    family: str
    predicate: str
    reference_id: str | None
    extended: bool
    _: KW_ONLY
    selection_ids: tuple[str, ...] = ()
    width: int | None = None
    statement: str | None = None

    @property
    def sql(self) -> str:
        return self.statement or f"SELECT COUNT(*) AS matched_rows FROM lineitem WHERE {self.predicate}"


_PREFIX = "optimizer_simplify_"
_P = "l_quantity > 25"
_Q = "l_discount > 0.05"
_R = "l_tax < 0.04"


def _group(family: str, reference: str, *, extended: bool = False, **cases: str) -> tuple[Probe, ...]:
    return tuple(
        Probe(_PREFIX + name, family, sql, _PREFIX + "ref_" + reference, extended) for name, sql in cases.items()
    )


def _reference(name: str, predicate: str, *, extended: bool = False) -> Probe:
    return Probe(_PREFIX + "ref_" + name, "reference", predicate, None, extended)


PROBES = (
    _reference("false", "1 = 0"),
    _reference("quantity", _P),
    _reference("upper", "l_quantity < 20"),
    _reference("interval", "l_quantity BETWEEN 20 AND 30"),
    _reference("singleton", "l_quantity = 25"),
    _reference("set", "l_quantity IN (20, 30)"),
    *_group("range", "quantity", redundant_lower=f"{_P} AND l_quantity > 10"),
    *_group("range", "upper", redundant_upper="l_quantity < 20 AND l_quantity < 40"),
    *_group("range", "interval", overlap="l_quantity BETWEEN 10 AND 30 AND l_quantity BETWEEN 20 AND 40"),
    *_group("range", "singleton", singleton="l_quantity >= 25 AND l_quantity <= 25"),
    *_group(
        "contradiction",
        "false",
        impossible_range="l_quantity > 30 AND l_quantity < 20",
        exclusive_boundary="l_quantity >= 25 AND l_quantity < 25",
        conflicting_equalities="l_quantity = 10 AND l_quantity = 20",
        boolean_contradiction=f"{_P} AND NOT ({_P})",
    ),
    *_group(
        "boolean",
        "quantity",
        duplicate=f"{_P} AND {_P}",
        absorption=f"{_P} OR ({_P} AND {_Q})",
        double_negation=f"NOT (NOT ({_P}))",
    ),
    *_group(
        "membership",
        "set",
        set_intersection="l_quantity IN (10, 20, 30) AND l_quantity IN (20, 30, 40)",
        set_bound="l_quantity IN (10, 20, 30) AND l_quantity > 15",
    ),
    *_group("conditional", "quantity", case_filter=f"CASE WHEN {_P} THEN 1 ELSE 0 END = 1"),
    *_group("composition", "quantity", dead_range=f"({_P} AND l_quantity > 10) OR ({_P} AND l_quantity <= 10)"),
    *_group(
        "composition", "false", impossible_or=f"(l_quantity > 30 OR {_Q}) AND l_quantity <= 20 AND l_discount <= 0.05"
    ),
    _reference("nonnull", "l_quantity IS NOT NULL", extended=True),
    _reference("factored", f"{_P} AND ({_Q} OR {_R})", extended=True),
    _reference("negated", f"NOT ({_P}) AND NOT ({_Q})", extended=True),
    _reference("equal_keys", "l_partkey = 25 AND l_suppkey = 25", extended=True),
    *_group(
        "range", "quantity", extended=True, union=f"{_P} OR l_quantity > 35", inclusive=f"l_quantity >= 25 AND {_P}"
    ),
    *_group(
        "contradiction",
        "false",
        extended=True,
        unequal="l_quantity = 10 AND l_quantity <> 10",
        outside="l_quantity = 10 AND l_quantity > 20",
        disjoint_ranges="l_quantity BETWEEN 5 AND 10 AND l_quantity BETWEEN 20 AND 30",
        disjoint_sets="l_quantity IN (10, 20) AND l_quantity IN (30, 40)",
        null_conflict="l_quantity IS NULL AND l_quantity IS NOT NULL",
    ),
    *_group(
        "boolean",
        "quantity",
        extended=True,
        duplicate_or=f"{_P} OR {_P}",
        dual_absorption=f"{_P} AND ({_P} OR {_Q})",
        dead_disjunct=f"{_P} OR ({_Q} AND NOT ({_Q}))",
    ),
    *_group("boolean", "factored", extended=True, factoring=f"({_P} AND {_Q}) OR ({_P} AND {_R})"),
    *_group("boolean", "negated", extended=True, de_morgan=f"NOT ({_P} OR {_Q})"),
    *_group(
        "membership",
        "set",
        extended=True,
        repeated_list="l_quantity IN (20, 20, 30, 30)",
        union_list="l_quantity IN (20, 30) OR l_quantity IN (30)",
        equalities="l_quantity = 20 OR l_quantity = 30",
    ),
    *_group("membership", "singleton", extended=True, member="l_quantity = 25 AND l_quantity IN (25, 30)"),
    *_group(
        "nullability",
        "nonnull",
        extended=True,
        self_equal="l_quantity = l_quantity",
        complementary_bounds=f"{_P} OR l_quantity <= 25",
        excluded_middle=f"{_P} OR NOT ({_P})",
    ),
    *_group(
        "nullability",
        "false",
        extended=True,
        self_unequal="l_quantity <> l_quantity",
        null_not_in="l_quantity NOT IN (10, 20, NULL)",
    ),
    *_group("nullability", "set", extended=True, null_in="l_quantity IN (20, 30, NULL)"),
    *_group("nullability", "quantity", extended=True, implied_nonnull=f"{_P} AND l_quantity IS NOT NULL"),
    *_group(
        "conditional",
        "quantity",
        extended=True,
        constant_branch=f"(1 = 1 AND {_P}) OR (1 = 0 AND {_Q})",
        optional_filter=f"(0 = 1 OR {_P}) AND (1 = 1 OR {_R})",
    ),
    *_group("transitive", "equal_keys", extended=True, propagate="l_partkey = l_suppkey AND l_suppkey = 25"),
    *_group(
        "transitive",
        "false",
        extended=True,
        inferred_bounds="l_partkey = l_suppkey AND l_partkey > 30 AND l_suppkey < 20",
        cycle="l_partkey < l_suppkey AND l_suppkey < l_partkey",
        chain="l_partkey = l_suppkey AND l_suppkey = l_orderkey AND l_partkey <> l_orderkey",
    ),
    *_group(
        "composition",
        "quantity",
        extended=True,
        nested=f"({_P} OR ({_Q} AND NOT ({_Q}))) AND ({_P} OR ({_Q} AND {_R}))",
    ),
)
