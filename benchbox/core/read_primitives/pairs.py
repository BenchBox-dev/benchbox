from __future__ import annotations

from collections.abc import Callable, Sequence
from decimal import Decimal
from math import isclose, isfinite
from statistics import median
from typing import Any, Protocol

from benchbox.core.hooks.benchmark_hooks import BenchmarkOptionSpec, parse_bool
from benchbox.core.query_catalog_base import QuerySkippedError
from benchbox.core.read_primitives.pair_plans import compare_plan_evidence, plan_evidence
from benchbox.core.read_primitives.simplification import Probe
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.dialect_utils import same_query_structure
from benchbox.utils.run_deadline import current_run_deadline

Scalar = int | float | Decimal | None

PAIRED_OPTION = BenchmarkOptionSpec(
    name="paired",
    parser=parse_bool,
    default=False,
    choices=(True, False),
    help=(
        "Use paired=true to compare equivalent queries after timing. Each iteration adds a "
        "reference/challenge/challenge/reference round. Select cases with --queries."
    ),
)


def select_pairs(benchmark: Any, subset: Sequence[str] | None) -> tuple[Probe, ...]:
    probes = benchmark.query_pairs
    if callable(probes):
        probes = probes()
    selected = None if subset is None else {str(query_id).casefold() for query_id in subset}
    challenges = tuple(
        p
        for p in probes
        if p.reference_id
        and (selected is None or any(key.casefold() in selected for key in (p.selection_ids or (p.query_id,))))
    )
    if not challenges:
        raise ValueError("Paired diagnostics require at least one challenge in --queries")
    required = {p.reference_id for p in challenges}
    return tuple(p for p in probes if p.query_id in required) + challenges


def _check_deadline() -> None:
    deadline = current_run_deadline()
    if deadline is not None:
        deadline.check()


class PairSource(Protocol):
    settings: dict[str, Any]

    def prepare(self, probe: Probe) -> tuple[Callable[[], Scalar], str]: ...

    def plans(self, probe: Probe) -> tuple[object, object]: ...


def _plan(source: PairSource, engine: str, probe: Probe) -> dict[str, Any]:
    _check_deadline()
    static, analyzed = source.plans(probe)
    if static is None and analyzed is None:
        return {"static_elimination": "unknown", "runtime_avoidance": "unknown"}
    return plan_evidence(engine, static, analyzed)


def _measure(execute: Callable[[], Scalar]) -> dict[str, Any]:
    _check_deadline()
    start = mono_time()
    value = execute()
    return {"value": value, "ms": elapsed_seconds(start) * 1000}


def _summary(samples: list[dict[str, Any]]) -> dict[str, float]:
    times = [sample["ms"] for sample in samples]
    center = median(times)
    return {"median_ms": center, "mad_ms": median(abs(t - center) for t in times)}


def _preserved(probe: Probe, submitted: str, engine: str) -> bool:
    return submitted in (probe.sql, probe.predicate) or same_query_structure(probe.sql, submitted, engine)


def _same_value(expected: Scalar, actual: Scalar) -> bool:
    if expected is None or actual is None:
        return expected is actual
    if isinstance(expected, float) or isinstance(actual, float):
        return isfinite(expected) and isfinite(actual) and isclose(expected, actual, rel_tol=1e-10, abs_tol=1e-10)
    return expected == actual


def _bundle_value(value: Scalar) -> int | float | str | None:
    return str(value) if isinstance(value, Decimal) else value


def _sample_pair(source: PairSource, reference: Probe, challenge: Probe, rounds: int, engine: str) -> dict[str, Any]:
    left, ref_text = source.prepare(reference)
    right, case_text = source.prepare(challenge)
    warm = [left(), right()]
    baseline: list[dict[str, Any]] = []
    trial: list[dict[str, Any]] = []
    for _ in range(rounds):
        baseline.append(_measure(left))
        trial.append(_measure(right))
        trial.append(_measure(right))
        baseline.append(_measure(left))
    correct = _same_value(warm[0], warm[1])
    for group in (baseline, trial):
        for sample in group:
            correct = correct and _same_value(warm[0], sample["value"])
            sample["value"] = _bundle_value(sample["value"])
    rewritten = (
        ref_text == case_text
        or not _preserved(reference, ref_text, engine)
        or not _preserved(challenge, case_text, engine)
    )
    result = {
        "correctness": "match" if correct else "mismatch",
        "submission": "rewritten_or_reformatted" if rewritten else "preserved",
        "warm_values": [_bundle_value(value) for value in warm],
        "reference": {"submitted": ref_text, "samples": baseline, **_summary(baseline)},
        "challenge": {"submitted": case_text, "samples": trial, **_summary(trial)},
    }
    if correct and not rewritten:
        paired = list(zip(baseline, trial, strict=True))
        result["median_delta_ms"] = median(b["ms"] - a["ms"] for a, b in paired)
        if all(a["ms"] > 0 and b["ms"] > 0 for a, b in paired):
            result["median_ratio"] = median(b["ms"] / a["ms"] for a, b in paired)
    return result


def run_pairs(
    source: PairSource,
    engine: str,
    rounds: int,
    probes: Sequence[Probe],
    *,
    control: Probe,
) -> dict[str, Any]:
    if not 1 <= rounds <= 20:
        raise ValueError("Use 1 to 20 ABBA rounds")
    by_id = {p.query_id: p for p in probes}
    challenges = [p for p in probes if p.reference_id]
    if not challenges:
        raise ValueError("Select at least one challenge")
    _check_deadline()
    execute_control, control_text = source.prepare(control)
    execute_control()
    samples = [_measure(execute_control) for _ in range(2 * rounds)]
    cases: list[dict[str, Any]] = []
    for probe in challenges:
        _check_deadline()
        case: dict[str, Any] = {
            "query_id": probe.query_id,
            "family": probe.family,
            "reference_id": probe.reference_id,
            "plan_comparison": "unknown",
        }
        if probe.width is not None:
            case["width"] = probe.width
        cases.append(case)
        reference = by_id.get(probe.reference_id or "")
        if reference is None:
            case["correctness"] = "missing_reference"
            continue
        try:
            case.update(_sample_pair(source, reference, probe, rounds, engine))
        except QuerySkippedError as exc:
            case.update(correctness="unsupported", reason=str(exc))
    control_plan = _plan(source, engine, control)
    plans: dict[str, dict[str, Any]] = {}
    for case in cases:
        if case["correctness"] != "match" or case["submission"] != "preserved":
            continue
        for side, key in (("reference", "reference_id"), ("challenge", "query_id")):
            query_id = case[key]
            if query_id not in plans:
                plans[query_id] = _plan(source, engine, by_id[query_id])
            case[side]["plan"] = plans[query_id]
        if "static_status" in case["challenge"]["plan"]:
            case["plan_comparison"], case["residual_comparison"] = compare_plan_evidence(
                case["reference"]["plan"], case["challenge"]["plan"]
            )
    return {
        "version": 1,
        "engine": engine,
        "settings": source.settings,
        "rounds": rounds,
        "protocol": "One warm-up per form; ABBA rounds. Warm caches, no cache flush. Optional plans after timing.",
        "scan_control": {"submitted": control_text, "samples": samples, "plan": control_plan, **_summary(samples)},
        "cases": cases,
    }
