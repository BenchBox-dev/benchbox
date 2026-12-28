from __future__ import annotations

from collections.abc import Callable, Sequence

from benchbox.core.hooks.benchmark_hooks import BenchmarkOptionError, BenchmarkOptionSpec
from benchbox.core.read_primitives.simplification import Probe

PAIR_WIDTHS = (2, 4, 8, 16, 32)

_PREFIX = "optimizer_complexity_"
_CATALOG_PREFIX = "optimizer_simplify_"
_P = "l_quantity > 25"
_Q = "l_discount > 0.05"
_COMMON = "l_quantity > 25 AND l_tax < 0.04"
_REF_QUANTITY = _CATALOG_PREFIX + "ref_quantity"
_REF_INTERVAL = _CATALOG_PREFIX + "ref_interval"

ANCHORS = {
    "redundant_bounds": _CATALOG_PREFIX + "redundant_lower",
    "nested_logic": _CATALOG_PREFIX + "double_negation",
    "widening_disjunction": _CATALOG_PREFIX + "union",
    "common_factors": _CATALOG_PREFIX + "factoring",
    "multi_pass": _CATALOG_PREFIX + "nested",
}


def validate_pair_widths(widths: Sequence[int]) -> tuple[int, ...]:
    values = tuple(widths)
    if not values:
        raise BenchmarkOptionError("pair_widths requires at least one width")
    allowed = ", ".join(map(str, PAIR_WIDTHS))
    for width in values:
        if isinstance(width, bool) or not isinstance(width, int) or width not in PAIR_WIDTHS:
            raise BenchmarkOptionError(f"Invalid pair width '{width}'. Allowed widths: {allowed}")
    if len(set(values)) != len(values):
        raise BenchmarkOptionError("pair_widths must not contain duplicate widths")
    if list(values) != sorted(values):
        raise BenchmarkOptionError("pair_widths must be in ascending order")
    return values


def parse_pair_widths(raw: str) -> tuple[int, ...]:
    parts = [part.strip() for part in raw.split(",")]
    if not raw.strip() or not all(part.isascii() and part.isdigit() for part in parts):
        raise BenchmarkOptionError(
            f"Invalid pair_widths '{raw}' - expected comma-separated integers from {', '.join(map(str, PAIR_WIDTHS))}"
        )
    if any(len(part) > 2 for part in parts):
        raise BenchmarkOptionError("pair_widths must be ascending widths from 2,4,8,16,32")
    return validate_pair_widths([int(part) for part in parts])


PAIR_WIDTHS_OPTION = BenchmarkOptionSpec(
    name="pair_widths",
    parser=parse_pair_widths,
    default=None,
    help=(
        "Requires paired=true. Adds generated equivalent-filter pairs at these widths "
        f"(ascending, from {', '.join(map(str, PAIR_WIDTHS))}); select families with --queries "
        "using " + ", ".join(ANCHORS.values()) + "."
    ),
)


def _number(value: float) -> str:
    return f"{value:g}"


def _redundant_bounds(width: int) -> str:
    return " AND ".join(f"l_quantity > {25 - step}" for step in reversed(range(width)))


def _nested_logic(width: int) -> str:
    layer = [f"({_P} OR {_P} AND l_suppkey = {key})" for key in range(1, width + 1)]
    op = "AND"
    while len(layer) > 1:
        layer = [f"({layer[i]} {op} {layer[i + 1]})" for i in range(0, len(layer), 2)]
        op = "OR" if op == "AND" else "AND"
    return layer[0]


def _widening_disjunction(width: int) -> str:
    terms = []
    for step in range(width):
        shrink = (width - 1 - step) * 0.125
        terms.append(f"l_quantity BETWEEN {_number(20 + shrink)} AND {_number(30 - shrink)}")
    return " OR ".join(terms)


def _common_factors(width: int) -> str:
    return " OR ".join(f"({_COMMON} AND l_suppkey = {key})" for key in range(1, width + 1))


def _common_factors_reference(width: int) -> str:
    return f"{_COMMON} AND l_suppkey IN ({', '.join(str(key) for key in range(1, width + 1))})"


def _multi_pass(width: int) -> str:
    expr = _P
    for step in range(width):
        expr = f"({expr} OR l_quantity > {26 + step} AND {_Q}) AND l_quantity > {24 - step}"
    return expr


_FAMILIES: tuple[tuple[str, Callable[[int], str], str | None], ...] = (
    ("redundant_bounds", _redundant_bounds, _REF_QUANTITY),
    ("nested_logic", _nested_logic, _REF_QUANTITY),
    ("widening_disjunction", _widening_disjunction, _REF_INTERVAL),
    ("common_factors", _common_factors, None),
    ("multi_pass", _multi_pass, _REF_QUANTITY),
)


def complexity_probes(widths: Sequence[int]) -> tuple[Probe, ...]:
    widths = validate_pair_widths(widths)
    references = tuple(
        Probe(
            f"{_PREFIX}ref_common_factors_w{width}",
            "reference",
            _common_factors_reference(width),
            None,
            True,
            width=width,
        )
        for width in widths
    )
    challenges = []
    for family, build, reference_id in _FAMILIES:
        for width in widths:
            challenges.append(
                Probe(
                    f"{_PREFIX}{family}_w{width}",
                    family,
                    build(width),
                    reference_id or f"{_PREFIX}ref_{family}_w{width}",
                    True,
                    selection_ids=(ANCHORS[family],),
                    width=width,
                )
            )
    return references + tuple(challenges)
