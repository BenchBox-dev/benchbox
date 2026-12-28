from __future__ import annotations

from collections.abc import Iterable, Mapping
from math import isclose, isfinite, sqrt
from typing import Any

from benchbox.core.read_primitives.sampling_sql import FIXED_SIZE_IDS, LIMIT_ROWS, NOMINAL_FRACTIONS, SAMPLING_QUERIES
from benchbox.core.results.timer_scope import REQUEST_KIND_QUERY

INDEPENDENT_DRAWS = (FIXED_SIZE_IDS - {"sampling_topn"}) | {"sampling_random_filter", "sampling_bernoulli"}
RESOURCE_FIELDS = ("bytes_processed", "bytes_scanned", "bytes_billed", "slot_ms", "rows_scanned")


def valid_sample_counts(rows: int, a: int, n: int, r: int) -> bool:
    return min(a, n, r) >= 0 and rows == a + n + r


def _aggregates(row: Any) -> dict[str, Any]:
    count, price, a, n, r = row
    counts = [int(value) for value in (count, a, n, r)]
    if counts != [count, a, n, r] or not valid_sample_counts(*counts):
        raise ValueError("Inconsistent sampling counts")
    mean = float(price) if counts[0] else None
    if mean is not None and (not isfinite(mean) or mean < 0):
        raise ValueError("Invalid sampling mean")
    return {"sampled_rows": counts[0], "avg_price": mean, "flag_a": counts[1], "flag_n": counts[2], "flag_r": counts[3]}


def check_independent_draws(query_id: str, reference: list[tuple], candidate: list[tuple], population: tuple) -> None:
    if len(reference) != 1 or len(candidate) != 1:
        raise ValueError("Expected a single sampling summary")
    full = _aggregates(population)
    for row in (reference[0], candidate[0]):
        sample = _aggregates(row)
        if any(sample[key] > full[key] for key in ("flag_a", "flag_n", "flag_r")):
            raise ValueError("Sample exceeds population counts")
        size, total = sample["sampled_rows"], full["sampled_rows"]
        if query_id in FIXED_SIZE_IDS:
            if size != min(LIMIT_ROWS, total):
                raise ValueError("Inconsistent fixed-size samples")
        else:
            rate = NOMINAL_FRACTIONS[query_id]
            expected = total * rate
            if abs(size - expected) > max(8, 8 * sqrt(expected * (1 - rate))):
                raise ValueError("Implausible independent sample size")
        if size:
            subtotal = size * sample["avg_price"]
            overall = total * full["avg_price"]
            if (size == total or subtotal > overall) and not isclose(subtotal, overall, rel_tol=1e-9):
                raise ValueError("Sample price inconsistent with population")


def _requests_total(timing: Mapping[str, Any], field: str) -> int | None:
    values = [
        (request.get("fields") or {}).get(field)
        for request in timing.get("requests") or ()
        if request.get("kind", REQUEST_KIND_QUERY) == REQUEST_KIND_QUERY
    ]
    return int(sum(values)) if values and all(value is not None for value in values) else None


def sampling_draws(results: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    draws = []
    for result in results:
        query_id = result["query_id"]
        if query_id not in SAMPLING_QUERIES or result.get("run_type") != "measurement":
            continue
        draw = {"query_id": query_id, "iteration": result.get("iteration", 1), "status": result["status"]}
        draws.append(draw)
        if draw["status"] != "SUCCESS":
            continue
        draw["elapsed_ms"] = result["execution_time_seconds"] * 1000
        if result.get("first_row") is not None:
            draw.update(_aggregates(result["first_row"]))
        usage = result.get("resource_usage") or {}
        for field in RESOURCE_FIELDS:
            if usage.get(field) is not None:
                draw[field] = usage[field]
        timing = result.get("platform_timing") or {}
        for field, source in (("rows_scanned", "read_rows"), ("bytes_scanned", "read_bytes")):
            if field not in draw and (total := _requests_total(timing, source)) is not None:
                draw[field] = total
        if timing.get("cache_hit") is not None:
            draw["cache_hit"] = timing["cache_hit"]
    return draws
