from __future__ import annotations

from dataclasses import dataclass, field
from math import isclose, isfinite
from typing import Any, Iterable, Mapping, Optional

from benchbox.core.analysis.statistics import MIN_SAMPLE_SIZE, calculate_median, calculate_std_dev
from benchbox.core.read_primitives.sampling import RESOURCE_FIELDS, valid_sample_counts
from benchbox.core.read_primitives.sampling_sql import (
    CAPPED_IDS,
    FIXED_SIZE_IDS,
    LIMIT_ROWS,
    NOMINAL_FRACTIONS,
    SAMPLING_QUERIES,
)

BENCHMARK_ID = "read_primitives"
BASELINE_ID = "sampling_full_scan"
FLAGS = ("flag_a", "flag_n", "flag_r")
SESSION_CACHE_PLATFORMS = frozenset({"snowflake", "redshift", "databricks"})


@dataclass(frozen=True)
class PlanWork:
    operator: Optional[str]
    rows_read: Optional[int]


@dataclass(frozen=True)
class SamplingMethodSummary:
    query_id: str
    observations: int
    rejected: int
    cached: int
    failed: int
    nominal_fraction: Optional[float] = None
    actual_fraction: Optional[float] = None
    fraction_cv: Optional[float] = None
    empty_draws: int = 0
    median_rows: Optional[float] = None
    absolute_relative_price_error: Optional[float] = None
    flag_distance: Optional[float] = None
    median_ms: Optional[float] = None
    timing_cv: Optional[float] = None
    speedup: Optional[float] = None
    resources: dict[str, float] = field(default_factory=dict)
    resource_ratios: dict[str, float] = field(default_factory=dict)
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class SamplingAnalysis:
    baseline_rows: Optional[int]
    baseline_price: Optional[float]
    methods: dict[str, SamplingMethodSummary]
    notes: tuple[str, ...] = ()


@dataclass
class _Tally:
    rejected: int = 0
    failed: int = 0
    incomplete: bool = False

    @property
    def clean(self) -> bool:
        return not (self.rejected or self.failed or self.incomplete)


@dataclass(frozen=True)
class _Obs:
    iteration: int
    rows: int
    price: Optional[float]
    flags: tuple[int, int, int]
    elapsed_ms: float
    resources: dict[str, Optional[float]]
    cache_hit: Optional[bool]


def _count(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _number(value: Any, *, positive: bool = False) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
        return None
    if value < 0 or (positive and value == 0):
        return None
    return float(value)


def _parse(row: Mapping[str, Any], cache_required: bool) -> Optional[_Obs]:
    qid = row["query_id"]
    elapsed = _number(row.get("elapsed_ms"), positive=True)
    rows = _count(row.get("sampled_rows"))
    a, n, r = (_count(row.get(name)) for name in FLAGS)
    if elapsed is None or rows is None or a is None or n is None or r is None or not valid_sample_counts(rows, a, n, r):
        return None
    if qid in CAPPED_IDS and rows > LIMIT_ROWS:
        return None
    price = row.get("avg_price")
    parsed_price = _number(price)
    if (rows == 0) != (price is None) or (rows and parsed_price is None):
        return None
    resources: dict[str, Optional[float]] = {}
    for name in RESOURCE_FIELDS:
        value = row.get(name)
        resources[name] = None if value is None else _number(value)
        if value is not None and resources[name] is None:
            return None
    cache = row.get("cache_hit")
    if cache is not None and not isinstance(cache, bool):
        return None
    if cache is None and not cache_required:
        cache = False
    return _Obs(row["iteration"], rows, parsed_price, (a, n, r), elapsed, resources, cache)


def _check_queries(queries: Any, seen: dict[tuple[str, int], float | None], tallies: dict[str, _Tally]) -> bool:
    if not isinstance(queries, list):
        return False
    for query in queries:
        if not isinstance(query, Mapping) or not isinstance(query.get("id"), str):
            return False
        qid = query["id"]
        if qid not in SAMPLING_QUERIES or query.get("run_type") == "warmup":
            continue
        if qid not in tallies:
            tallies[qid] = _Tally(incomplete=True)
        iteration = _count(query.get("iter"))
        elapsed = seen.pop((qid, iteration), None) if iteration else None
        if elapsed is None or query.get("run_type") != "measurement" or query.get("status") != "SUCCESS":
            tallies[qid].incomplete = True
        elif "ms" in query:
            from benchbox.core.results.schema import QUERY_MS_EXPORT_SIGNIFICANT_DIGITS

            exported = _number(query["ms"], positive=True)
            if exported is None or not isclose(exported, elapsed, rel_tol=5 * 10**-QUERY_MS_EXPORT_SIGNIFICANT_DIGITS):
                tallies[qid].incomplete = True
    for qid, _ in seen:
        tallies[qid].incomplete = True
    return True


def _partition(bundle: Mapping[str, Any], cache_required: bool) -> tuple[dict[str, list[_Obs]], dict[str, _Tally]]:
    execution = bundle.get("execution")
    rows = execution.get("sampling") if isinstance(execution, Mapping) else None
    good: dict[str, list[_Obs]] = {}
    tallies: dict[str, _Tally] = {}
    seen: dict[tuple[str, int], float | None] = {}
    if not isinstance(rows, list):
        raise ValueError("Result has no execution.sampling measurements")
    ambiguous = False
    for row in rows:
        qid = row.get("query_id") if isinstance(row, Mapping) else None
        if not isinstance(qid, str) or qid not in SAMPLING_QUERIES:
            ambiguous = True
            continue
        tally = tallies.setdefault(qid, _Tally())
        iteration = row.get("iteration")
        if isinstance(iteration, bool) or not isinstance(iteration, int) or iteration <= 0 or (qid, iteration) in seen:
            tally.rejected += 1
            continue
        seen[qid, iteration] = None
        if row.get("status") == "FAILED":
            tally.failed += 1
            continue
        parsed = _parse(row, cache_required) if row.get("status") == "SUCCESS" else None
        if parsed is None:
            tally.rejected += 1
        else:
            good.setdefault(qid, []).append(parsed)
            seen[qid, iteration] = parsed.elapsed_ms
    run = bundle.get("run")
    expected = run.get("iterations") if isinstance(run, Mapping) else None
    if "queries" in bundle and not _check_queries(bundle["queries"], seen, tallies):
        ambiguous = True
    for qid, tally in tallies.items():
        draws = good.get(qid, [])
        if (
            ambiguous
            or (expected is not None and _count(expected) != len(draws))
            or any(o.iteration > len(draws) for o in draws)
        ):
            tally.incomplete = True
    return good, tallies


def _cv(values: list[float]) -> Optional[float]:
    if len(values) < MIN_SAMPLE_SIZE:
        return None
    mean = sum(values) / len(values)
    return calculate_std_dev(values, mean) / mean if mean > 0 else None


def _median(values: list[float]) -> Optional[float]:
    return calculate_median(values) if len(values) >= MIN_SAMPLE_SIZE else None


@dataclass(frozen=True)
class _Baseline:
    rows: Optional[int]
    price: Optional[float]
    flags: Optional[tuple[int, int, int]]
    obs: list[_Obs]
    tally: _Tally
    notes: tuple[str, ...]


def _baseline(obs: list[_Obs], tally: _Tally) -> _Baseline:
    notes: list[str] = []
    rows = price = flags = None
    if not obs:
        notes.append("baseline_unavailable")
    elif len({o.rows for o in obs}) != 1 or obs[0].rows == 0:
        notes.append("baseline_population_unstable_or_empty")
    else:
        rows = obs[0].rows
        prices = [o.price for o in obs if o.price is not None]
        if all(isclose(p, prices[0], rel_tol=1e-9) for p in prices):
            price = sum(prices) / len(prices)
        else:
            notes.append("baseline_price_unstable")
        if len({o.flags for o in obs}) == 1:
            flags = obs[0].flags
        else:
            notes.append("baseline_flags_unstable")
    if not tally.clean:
        notes.append("baseline_incomplete")
    return _Baseline(rows, price, flags, obs, tally, tuple(notes))


def _quality(obs: list[_Obs], base: _Baseline) -> dict[str, Optional[float]]:
    assert base.rows is not None
    fractions = [o.rows / base.rows for o in obs]
    out: dict[str, Optional[float]] = {
        "fraction": calculate_median(fractions) if fractions else None,
        "cv": _cv(fractions),
        "price": None,
        "distance": None,
    }
    prices = [o.price for o in obs if o.price is not None]
    if base.price and prices:
        out["price"] = calculate_median([abs(p - base.price) / base.price for p in prices])
    if base.flags is not None:
        shares = [
            0.5 * sum(abs(c / o.rows - b / base.rows) for c, b in zip(o.flags, base.flags)) for o in obs if o.rows
        ]
        out["distance"] = calculate_median(shares) if shares else None
    return out


def _matched(obs: list[_Obs], tally: _Tally, base: _Baseline) -> bool:
    if base.notes or not (tally.clean and base.tally.clean) or len(obs) < MIN_SAMPLE_SIZE:
        return False
    if any(o.cache_hit is not False or not o.rows for group in (obs, base.obs) for o in group):
        return False
    return {o.iteration for o in obs} == {o.iteration for o in base.obs}


def _resource_medians(obs: list[_Obs]) -> dict[str, float]:
    obs = [o for o in obs if o.cache_hit is not True]
    medians = {}
    for name in RESOURCE_FIELDS:
        values = [v for o in obs if (v := o.resources[name]) is not None]
        if values and len(values) == len(obs):
            medians[name] = calculate_median(values)
    return medians


def _notes(obs: list[_Obs], tally: _Tally, comparable: bool, matched: bool) -> list[str]:
    notes = []
    if tally.incomplete:
        notes.append("incomplete_measurement_evidence")
    if tally.rejected:
        notes.append("malformed_observations_rejected")
    if tally.failed:
        notes.append("failed_observations")
    if any(o.cache_hit for o in obs):
        notes.append("cache_hits_excluded_from_timing")
    if any(o.cache_hit is None for o in obs):
        notes.append("cache_state_unknown")
    if len(obs) == 1:
        notes.append("single_observation")
    elif len(obs) < MIN_SAMPLE_SIZE:
        notes.append("insufficient_observations")
    if any(o.rows == 0 for o in obs):
        notes.append("empty_samples")
    if not comparable:
        notes.append("no_baseline_comparison")
    elif not matched:
        notes.append("timing_and_scan_comparison_unavailable")
    return notes


def _method(qid: str, obs: list[_Obs], tally: _Tally, base: _Baseline) -> SamplingMethodSummary:
    is_base = qid == BASELINE_ID
    comparable = not is_base and base.rows is not None
    if comparable:
        assert base.rows is not None
        kept = [
            o
            for o in obs
            if o.rows <= base.rows
            and (qid not in FIXED_SIZE_IDS or o.rows == min(LIMIT_ROWS, base.rows))
            and (base.flags is None or all(c <= n for c, n in zip(o.flags, base.flags)))
        ]
        tally.rejected += len(obs) - len(kept)
        obs = kept
    quality = _quality(obs, base) if comparable else {}
    uncached = [o for o in obs if o.cache_hit is False]
    times = [o.elapsed_ms for o in uncached]
    median_ms = _median(times)
    matched = comparable and _matched(obs, tally, base)
    resources = _resource_medians(obs)
    reference = _resource_medians(base.obs) if matched else {}
    ratios = {name: value / reference[name] for name, value in resources.items() if reference.get(name)}
    base_median = _median([o.elapsed_ms for o in base.obs]) if matched else None
    return SamplingMethodSummary(
        query_id=qid,
        observations=len(obs),
        rejected=tally.rejected,
        cached=sum(o.cache_hit is True for o in obs),
        failed=tally.failed,
        nominal_fraction=NOMINAL_FRACTIONS.get(qid),
        actual_fraction=quality.get("fraction"),
        fraction_cv=quality.get("cv"),
        empty_draws=sum(o.rows == 0 for o in obs),
        median_rows=calculate_median([o.rows for o in obs]) if obs else None,
        absolute_relative_price_error=quality.get("price"),
        flag_distance=quality.get("distance"),
        median_ms=median_ms,
        timing_cv=_cv(times),
        speedup=base_median / median_ms if base_median and median_ms else None,
        resources=resources,
        resource_ratios=ratios,
        notes=tuple(_notes(obs, tally, comparable or is_base, matched or is_base)),
    )


def _scan_rows(properties: Mapping[str, Any]) -> Optional[int]:
    if properties.get("rows_scanned") is not None:
        return int(properties["rows_scanned"])
    rows, removed = properties.get("actual_rows"), properties.get("rows_removed_by_filter")
    loops = properties.get("actual_loops") or 1
    if rows is None:
        return None
    rounded_average = loops > 1 and (removed is not None or not isinstance(rows, float))
    return None if rounded_average else round((rows + (removed or 0)) * loops)


def _limit_operator(node: Any, name: str, properties: Mapping[str, Any]) -> tuple[int, str]:
    kind = str(getattr(node.operator_type, "value", node.operator_type))
    method = str(properties.get("sort_method") or "")
    if method.startswith("top-N"):
        return 2, method
    if kind == "Sort" and (node.limit_count is not None or "takeordered" in name.lower()):
        return 2, name if node.limit_count is None else f"{name} (K={node.limit_count})"
    return (1, name) if kind == "Limit" else (0, "")


def plan_work(query_results: Iterable[Mapping[str, Any]]) -> dict[str, PlanWork]:
    work = {}
    for result in query_results:
        plan = result.get("query_plan")
        if result.get("query_id") not in SAMPLING_QUERIES or plan is None:
            continue
        operator = (0, "")
        scans: list[Optional[int]] = []
        pending = [plan.logical_root]
        while pending:
            node = pending.pop()
            physical = node.physical_operator
            if physical and physical.nested_plan_omitted:
                scans.append(None)
                continue
            pending.extend(node.children or ())
            name = physical.operator_type if physical else ""
            properties = physical.properties if physical else {}
            operator = max(operator, _limit_operator(node, name, properties), key=lambda found: found[0])
            if "scan" in name.lower() and node.table_name:
                scans.append(None if name == "Sample Scan" else _scan_rows(properties))
        known = [rows for rows in scans if rows is not None]
        rows_read = sum(known) if known and len(known) == len(scans) else None
        work[result["query_id"]] = PlanWork(operator[1] or None, rows_read)
    return work


def analyze_sampling(bundle: Mapping[str, Any]) -> SamplingAnalysis:
    benchmark = bundle.get("benchmark") if isinstance(bundle, Mapping) else None
    if not isinstance(benchmark, Mapping) or benchmark.get("id") != BENCHMARK_ID:
        raise ValueError(f"Expected a {BENCHMARK_ID} result bundle")
    platform = bundle.get("platform")
    name = platform.get("name") if isinstance(platform, Mapping) else None
    if not isinstance(name, str) or not name:
        raise ValueError("Expected a platform name")
    cache_required = name.lower() in {"bigquery", *SESSION_CACHE_PLATFORMS}
    if name.lower() in SESSION_CACHE_PLATFORMS and not platform.get("gateway"):
        compute = platform.get("compute")
        receipt = compute.get("cache_control") if isinstance(compute, Mapping) else None
        if isinstance(receipt, Mapping) and receipt.get("validated") is True and receipt.get("cache_disabled") is True:
            cache_required = False
    good, tallies = _partition(bundle, cache_required)
    base = _baseline(good.get(BASELINE_ID, []), tallies.get(BASELINE_ID, _Tally()))
    methods = {qid: _method(qid, good.get(qid, []), tally, base) for qid, tally in sorted(tallies.items())}
    return SamplingAnalysis(base.rows, base.price, methods, base.notes)
