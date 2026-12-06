# Copyright 2026 Joe Harris / BenchBox Project

# TPC Benchmark(TM) H (TPC-H) - Copyright (c) Transaction Processing Performance Council

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import re
import threading
from collections.abc import Sequence
from datetime import date, timedelta
from typing import Any

Q11_DEFAULT_FRACTION = 0.0001


class ParameterExtractionError(ValueError):
    pass


def _native_qgen() -> Any:
    global _native_generator
    with _query_qgen_lock:
        if _native_generator is None:
            from benchbox.core.tpch.queries import qgen_for_backend

            _native_generator = qgen_for_backend("native")
        return _native_generator


def _uses_native(backend: str | None, qgen: Any | None = None) -> bool:
    if callable(getattr(qgen, "generate_with_parameters", None)):
        return True
    from benchbox.utils.datagen_backend import resolve_effective_backend

    return resolve_effective_backend(backend, "tpch") == "native"


def _record_native_draw(qgen: Any) -> None:
    provenance = getattr(qgen, "provenance", None)
    if provenance is not None:
        provenance.record_draw()


def _query_parameters(
    query_id: int,
    seed: int | None,
    scale_factor: float,
    backend: str | None,
    *,
    qgen: Any | None = None,
) -> dict[str, Any]:
    if _uses_native(backend, qgen):
        generator = _native_qgen() if qgen is None else qgen
        values = generator.generate_with_parameters(query_id, seed=seed, scale_factor=scale_factor).parameters
        parameters = _from_values(query_id, values)
        if query_id == 11 and seed is None:
            parameters["fraction"] = float(f"{Q11_DEFAULT_FRACTION / scale_factor:.10f}")
        return parameters
    sql = _shared_qgen().generate(query_id, seed=seed, scale_factor=scale_factor)
    return _extract_query_params(query_id, sql)


def extract_tpch_parameters(
    seed: int | None,
    scale_factor: float = 1.0,
    backend: str | None = None,
    *,
    qgen: Any | None = None,
) -> dict[int, dict[str, Any]]:
    return {query_id: _query_parameters(query_id, seed, scale_factor, backend, qgen=qgen) for query_id in range(1, 23)}


_query_cache: dict[tuple[int, int | None, float, bool], dict[str, Any]] = {}
_query_qgen: Any = None
_native_generator: Any = None
_query_qgen_lock = threading.Lock()


def _shared_qgen() -> Any:
    global _query_qgen
    with _query_qgen_lock:
        if _query_qgen is None:
            from benchbox.core.tpch.queries import qgen_for_backend

            _query_qgen = qgen_for_backend("legacy")
        return _query_qgen


def get_tpch_query_extracted_parameters(
    query_id: int,
    seed: int | None,
    scale_factor: float = 1.0,
    backend: str | None = None,
    *,
    qgen: Any | None = None,
) -> dict[str, Any]:
    native = _uses_native(backend, qgen)
    cache_key = (query_id, seed, scale_factor, native)
    if cache_key not in _query_cache:
        _query_cache[cache_key] = _query_parameters(query_id, seed, scale_factor, backend, qgen=qgen)
    elif native and qgen is not None:
        _record_native_draw(qgen)
    return _query_cache[cache_key]


def _extract_query_params(query_id: int, sql: str) -> dict[str, Any]:
    extractor = _EXTRACTORS.get(query_id)
    if extractor is None:
        raise ParameterExtractionError(f"No parameter extractor for TPC-H query {query_id}")
    try:
        return extractor(sql)
    except ParameterExtractionError as exc:
        raise ParameterExtractionError(f"TPC-H Q{query_id}: {exc}") from None


def _search(pattern: str, sql: str, flags: int = 0) -> re.Match[str]:
    match = re.search(pattern, sql, flags)
    if match is None:
        raise ParameterExtractionError(f"pattern {pattern!r} not found in qgen output")
    return match


def _date_after(column: str, operator: str, sql: str) -> date:
    return _parse_date(_search(rf"{column}\s*{operator}\s*date\s+'(\d{{4}}-\d{{2}}-\d{{2}})'", sql).group(1))


def _q1(sql: str) -> dict[str, Any]:
    delta = int(_search(r"interval\s+'(\d+)'\s+day", sql, re.IGNORECASE).group(1))
    return {"delta": delta, "cutoff_date": date(1998, 12, 1) - timedelta(days=delta)}


def _q2(sql: str) -> dict[str, Any]:
    return {
        "size": int(_search(r"p_size\s*=\s*(\d+)", sql).group(1)),
        "type_suffix": _search(r"p_type\s+like\s+'%(\w+)'", sql, re.IGNORECASE).group(1),
        "region_name": _search(r"r_name\s*=\s*'([^']+)'", sql).group(1),
    }


def _q3(sql: str) -> dict[str, Any]:
    return {
        "segment": _search(r"c_mktsegment\s*=\s*'([^']+)'", sql).group(1),
        "order_date": _date_after("o_orderdate", "<", sql),
    }


def _q4(sql: str) -> dict[str, Any]:
    start_date = _date_after("o_orderdate", ">=", sql)
    return {"start_date": start_date, "end_date": _add_months(start_date, 3)}


def _q5(sql: str) -> dict[str, Any]:
    start_date = _date_after("o_orderdate", ">=", sql)
    return {
        "region_name": _search(r"r_name\s*=\s*'([^']+)'", sql).group(1),
        "start_date": start_date,
        "end_date": _add_years(start_date, 1),
    }


def _q6(sql: str) -> dict[str, Any]:
    start_date = _date_after("l_shipdate", ">=", sql)
    discount = float(
        _search(r"l_discount\s+between\s+([\d.]+)\s*-\s*[\d.]+\s+and\s+([\d.]+)\s*\+", sql, re.IGNORECASE).group(1)
    )
    return {
        "start_date": start_date,
        "end_date": _add_years(start_date, 1),
        "discount_low": round(discount - 0.01, 2),
        "discount_high": round(discount + 0.01, 2),
        "discount": discount,
        "quantity_limit": int(_search(r"l_quantity\s*<\s*(\d+)", sql).group(1)),
    }


def _q7(sql: str) -> dict[str, Any]:
    m = _search(r"n1\.n_name\s*=\s*'([^']+)'\s+and\s+n2\.n_name\s*=\s*'([^']+)'", sql, re.IGNORECASE)
    return {"nation1": m.group(1), "nation2": m.group(2)}


def _q8(sql: str) -> dict[str, Any]:
    return {
        "target_nation": _search(r"when\s+nation\s*=\s*'([^']+)'", sql, re.IGNORECASE).group(1),
        "target_region": _search(r"r_name\s*=\s*'([^']+)'", sql).group(1),
        "target_type": _search(r"p_type\s*=\s*'([^']+)'", sql).group(1),
    }


def _q9(sql: str) -> dict[str, Any]:
    return {"color": _search(r"p_name\s+like\s+'%([^%]+)%'", sql, re.IGNORECASE).group(1)}


def _q10(sql: str) -> dict[str, Any]:
    start_date = _date_after("o_orderdate", ">=", sql)
    return {"start_date": start_date, "end_date": _add_months(start_date, 3)}


def _q11(sql: str) -> dict[str, Any]:
    return {
        "nation_name": _search(r"n_name\s*=\s*'([^']+)'", sql).group(1),
        "fraction": float(_search(r"\*\s*([\d.]+)\s*$", sql, re.MULTILINE).group(1)),
    }


def _q12(sql: str) -> dict[str, Any]:
    modes = _search(r"l_shipmode\s+in\s+\('([^']+)',\s*'([^']+)'\)", sql, re.IGNORECASE)
    start_date = _date_after("l_receiptdate", ">=", sql)
    return {
        "shipmode1": modes.group(1),
        "shipmode2": modes.group(2),
        "start_date": start_date,
        "end_date": _add_years(start_date, 1),
    }


def _q13(sql: str) -> dict[str, Any]:
    m = _search(r"o_comment\s+not\s+like\s+'%([^%]+)%([^%]+)%'", sql, re.IGNORECASE)
    return {"word1": m.group(1), "word2": m.group(2)}


def _q14(sql: str) -> dict[str, Any]:
    start_date = _date_after("l_shipdate", ">=", sql)
    return {"start_date": start_date, "end_date": _add_months(start_date, 1)}


def _q15(sql: str) -> dict[str, Any]:
    start_date = _date_after("l_shipdate", ">=", sql)
    return {"start_date": start_date, "end_date": _add_months(start_date, 3)}


def _q16(sql: str) -> dict[str, Any]:
    sizes = _search(r"p_size\s+in\s+\(([^)]+)\)", sql, re.IGNORECASE).group(1)
    return {
        "brand": _search(r"p_brand\s*<>\s*'([^']+)'", sql).group(1),
        "type_prefix": _search(r"p_type\s+not\s+like\s+'([^%]+)%'", sql, re.IGNORECASE).group(1).rstrip(),
        "sizes": [int(size.strip()) for size in sizes.split(",")],
    }


def _q17(sql: str) -> dict[str, Any]:
    return {
        "brand": _search(r"p_brand\s*=\s*'([^']+)'", sql).group(1),
        "container": _search(r"p_container\s*=\s*'([^']+)'", sql).group(1),
    }


def _q18(sql: str) -> dict[str, Any]:
    return {"quantity_threshold": int(_search(r"sum\(l_quantity\)\s*>\s*(\d+)", sql).group(1))}


def _q19(sql: str) -> dict[str, Any]:
    brands = re.findall(r"p_brand\s*=\s*'([^']+)'", sql)
    quantities = re.findall(r"l_quantity\s*>=\s*(\d+)", sql)
    if len(brands) != 3 or len(quantities) != 3:
        raise ParameterExtractionError(
            f"expected 3 brands and 3 quantities in qgen output, found {len(brands)} and {len(quantities)}"
        )
    return {
        "brand1": brands[0],
        "brand2": brands[1],
        "brand3": brands[2],
        "quantity1": int(quantities[0]),
        "quantity2": int(quantities[1]),
        "quantity3": int(quantities[2]),
    }


def _q20(sql: str) -> dict[str, Any]:
    start_date = _date_after("l_shipdate", ">=", sql)
    return {
        "color_prefix": _search(r"p_name\s+like\s+'([^%]+)%'", sql, re.IGNORECASE).group(1),
        "nation_name": _search(r"n_name\s*=\s*'([^']+)'", sql).group(1),
        "start_date": start_date,
        "end_date": _add_years(start_date, 1),
    }


def _q21(sql: str) -> dict[str, Any]:
    return {"nation_name": _search(r"n_name\s*=\s*'([^']+)'", sql).group(1)}


def _q22(sql: str) -> dict[str, Any]:
    codes = _search(r"for\s+2\)\s+in\s*\n?\s*\(([^)]+)\)", sql, re.IGNORECASE).group(1)
    return {"country_codes": re.findall(r"'(\d+)'", codes)}


def _parse_date(s: str) -> date:
    parts = s.split("-")
    return date(int(parts[0]), int(parts[1]), int(parts[2]))


def _add_months(d: date, months: int) -> date:
    month = d.month + months
    year = d.year + (month - 1) // 12
    month = (month - 1) % 12 + 1
    return date(year, month, d.day)


def _add_years(d: date, years: int) -> date:
    return date(d.year + years, d.month, d.day)


def _from_values(query_id: int, values: Sequence[str]) -> dict[str, Any]:
    mapper = _VALUE_MAPPERS.get(query_id)
    if mapper is None:
        raise ParameterExtractionError(f"No parameter mapping for TPC-H query {query_id}")
    try:
        return mapper(values)
    except (IndexError, ValueError) as exc:
        raise ParameterExtractionError(
            f"TPC-H Q{query_id}: unexpected qgen parameters {list(values)!r}: {exc}"
        ) from None


def _v1(v: Sequence[str]) -> dict[str, Any]:
    delta = int(v[0])
    return {"delta": delta, "cutoff_date": date(1998, 12, 1) - timedelta(days=delta)}


def _v2(v: Sequence[str]) -> dict[str, Any]:
    return {"size": int(v[0]), "type_suffix": v[1], "region_name": v[2]}


def _v3(v: Sequence[str]) -> dict[str, Any]:
    return {"segment": v[0], "order_date": _parse_date(v[1])}


def _v4(v: Sequence[str]) -> dict[str, Any]:
    start_date = _parse_date(v[0])
    return {"start_date": start_date, "end_date": _add_months(start_date, 3)}


def _v5(v: Sequence[str]) -> dict[str, Any]:
    start_date = _parse_date(v[1])
    return {"region_name": v[0], "start_date": start_date, "end_date": _add_years(start_date, 1)}


def _v6(v: Sequence[str]) -> dict[str, Any]:
    start_date = _parse_date(v[0])
    discount = float(v[1])
    return {
        "start_date": start_date,
        "end_date": _add_years(start_date, 1),
        "discount_low": round(discount - 0.01, 2),
        "discount_high": round(discount + 0.01, 2),
        "discount": discount,
        "quantity_limit": int(v[2]),
    }


def _v7(v: Sequence[str]) -> dict[str, Any]:
    return {"nation1": v[0], "nation2": v[1]}


def _v8(v: Sequence[str]) -> dict[str, Any]:
    return {"target_nation": v[0], "target_region": v[1], "target_type": v[2]}


def _v9(v: Sequence[str]) -> dict[str, Any]:
    return {"color": v[0]}


def _v11(v: Sequence[str]) -> dict[str, Any]:
    return {"nation_name": v[0], "fraction": float(v[1])}


def _v12(v: Sequence[str]) -> dict[str, Any]:
    start_date = _parse_date(v[2])
    return {"shipmode1": v[0], "shipmode2": v[1], "start_date": start_date, "end_date": _add_years(start_date, 1)}


def _v13(v: Sequence[str]) -> dict[str, Any]:
    return {"word1": v[0], "word2": v[1]}


def _month_window(months: int) -> Any:
    def mapper(v: Sequence[str]) -> dict[str, Any]:
        start_date = _parse_date(v[0])
        return {"start_date": start_date, "end_date": _add_months(start_date, months)}

    return mapper


def _v16(v: Sequence[str]) -> dict[str, Any]:
    return {"brand": v[0], "type_prefix": v[1].rstrip(), "sizes": [int(size) for size in v[2:]]}


def _v17(v: Sequence[str]) -> dict[str, Any]:
    return {"brand": v[0], "container": v[1]}


def _v18(v: Sequence[str]) -> dict[str, Any]:
    return {"quantity_threshold": int(v[0])}


def _v19(v: Sequence[str]) -> dict[str, Any]:
    return {
        "brand1": v[0],
        "brand2": v[1],
        "brand3": v[2],
        "quantity1": int(v[3]),
        "quantity2": int(v[4]),
        "quantity3": int(v[5]),
    }


def _v20(v: Sequence[str]) -> dict[str, Any]:
    start_date = _parse_date(v[1])
    return {
        "color_prefix": v[0],
        "nation_name": v[2],
        "start_date": start_date,
        "end_date": _add_years(start_date, 1),
    }


def _v21(v: Sequence[str]) -> dict[str, Any]:
    return {"nation_name": v[0]}


def _v22(v: Sequence[str]) -> dict[str, Any]:
    return {"country_codes": list(v)}


_VALUE_MAPPERS: dict[int, Any] = {
    1: _v1,
    2: _v2,
    3: _v3,
    4: _v4,
    5: _v5,
    6: _v6,
    7: _v7,
    8: _v8,
    9: _v9,
    10: _month_window(3),
    11: _v11,
    12: _v12,
    13: _v13,
    14: _month_window(1),
    15: _month_window(3),
    16: _v16,
    17: _v17,
    18: _v18,
    19: _v19,
    20: _v20,
    21: _v21,
    22: _v22,
}


_EXTRACTORS: dict[int, Any] = {
    1: _q1,
    2: _q2,
    3: _q3,
    4: _q4,
    5: _q5,
    6: _q6,
    7: _q7,
    8: _q8,
    9: _q9,
    10: _q10,
    11: _q11,
    12: _q12,
    13: _q13,
    14: _q14,
    15: _q15,
    16: _q16,
    17: _q17,
    18: _q18,
    19: _q19,
    20: _q20,
    21: _q21,
    22: _q22,
}


_cache: dict[tuple[int | None, float, bool], dict[int, dict[str, Any]]] = {}


def get_tpch_extracted_parameters(
    seed: int | None,
    scale_factor: float = 1.0,
    *,
    use_cache: bool = True,
    backend: str | None = None,
    qgen: Any | None = None,
) -> dict[int, dict[str, Any]]:
    native = _uses_native(backend, qgen)
    cache_key = (seed, scale_factor, native)
    if use_cache and cache_key in _cache:
        if native and qgen is not None:
            _record_native_draw(qgen)
        return _cache[cache_key]

    params = (
        extract_tpch_parameters(seed, scale_factor, backend, qgen=qgen)
        if qgen is not None
        else extract_tpch_parameters(seed, scale_factor, backend)
    )
    if use_cache:
        _cache[cache_key] = params
    return params


def clear_cache() -> None:
    _cache.clear()
    _query_cache.clear()
