from __future__ import annotations

from collections.abc import Iterable, Mapping
from math import isfinite
from typing import Any

from benchbox.core.read_primitives.sampling_sql import LIMIT_ROWS, SAMPLING_QUERIES

INDEPENDENT_DRAWS = {"sampling_limit", "sampling_random_topn", "sampling_random_filter", "sampling_bernoulli"}


def _aggregates(row: Any) -> dict[str, Any]:
    count, price, a, n, r = row
    counts = [int(value) for value in (count, a, n, r)]
    if counts != [count, a, n, r] or min(counts) < 0 or counts[0] != sum(counts[1:]):
        raise ValueError("Inconsistent sampling counts")
    mean = float(price) if counts[0] else None
    if mean is not None and not isfinite(mean):
        raise ValueError("Non-finite sampling mean")
    return {"sampled_rows": counts[0], "avg_price": mean, "flag_a": counts[1], "flag_n": counts[2], "flag_r": counts[3]}


def check_independent_draws(query_id: str, reference: list[tuple], candidate: list[tuple], population: tuple) -> None:
    if len(reference) != 1 or len(candidate) != 1:
        raise ValueError("Expected a single sampling summary")
    full = _aggregates(population)
    for row in (reference[0], candidate[0]):
        sample = _aggregates(row)
        if any(sample[key] > full[key] for key in ("flag_a", "flag_n", "flag_r")):
            raise ValueError("Sample exceeds population counts")
        if query_id in {"sampling_limit", "sampling_random_topn"}:
            if sample["sampled_rows"] != min(LIMIT_ROWS, full["sampled_rows"]):
                raise ValueError("Inconsistent fixed-size samples")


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
        for field in ("bytes_processed", "bytes_billed", "bytes_scanned", "slot_ms", "rows_scanned"):
            if usage.get(field) is not None:
                draw[field] = usage[field]
        cache_hit = (result.get("platform_timing") or {}).get("cache_hit")
        if cache_hit is not None:
            draw["cache_hit"] = cache_hit
    return draws
