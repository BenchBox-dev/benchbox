from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from statistics import median
from typing import Any

_QUERY_IDS = tuple(f"SS{i:02d}" for i in range(1, 21))
_EXPERIMENTAL_QUERY_ID = "SS21"
_SUPPORTED_QUERY_IDS = (*_QUERY_IDS, _EXPERIMENTAL_QUERY_ID)
_LAYOUTS = {"unshredded", "envelope", "deep", "mixed", "json", "struct"}
_PROFILES = {"events", "read", "write", "telemetry", "clickstream", "metadata", "ai"}
_AXES = ("layout", "codec", "row_group_size", "clustered", "table_mode")
_HASH = re.compile(r"[a-f0-9]{64}")


def _block(parent: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = parent.get(key)
    if not isinstance(value, Mapping):
        raise ValueError(f"Missing or invalid {key} evidence")
    return value


def _number(value: Any) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        result = float(value)
    except OverflowError:
        return None
    return result if math.isfinite(result) else None


def _positive(value: Any) -> float | None:
    number = _number(value)
    return number if number is not None and number > 0 else None


def _hash(value: Any) -> bool:
    return isinstance(value, str) and _HASH.fullmatch(value) is not None


def _choice(value: Any, choices: set[str]) -> bool:
    return isinstance(value, str) and value in choices


def _metadata(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    benchmark = _block(payload, "benchmark")
    benchmark_id = benchmark.get("id")
    if not isinstance(benchmark_id, str) or benchmark_id.replace("-", "").replace("_", "") != "semistructured":
        raise ValueError("Unsupported benchmark")
    meta = _block(benchmark, "semi_structured")
    validated = meta.get("validated_queries")
    if (
        not isinstance(validated, list)
        or not validated
        or not all(isinstance(query_id, str) and query_id in _SUPPORTED_QUERY_IDS for query_id in validated)
        or len(set(validated)) != len(validated)
    ):
        raise ValueError("Missing or invalid validated_queries evidence")
    _validate_workload(meta)
    return meta


def _validate_workload(meta: Mapping[str, Any]) -> None:
    for field, choices in (
        ("layout", _LAYOUTS),
        ("profile", _PROFILES),
        ("table_mode", {"native", "external"}),
    ):
        if not _choice(meta.get(field), choices):
            raise ValueError(f"Missing or unsupported {field} evidence")
    for field in ("row_count", "threads", "row_group_size"):
        value = meta.get(field)
        if type(value) is not int or value <= 0:
            raise ValueError(f"Missing or invalid {field} evidence")
    for field in ("codec", "cache_policy"):
        value = meta.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Missing or invalid {field} evidence")
    if type(meta.get("seed")) is not int or type(meta.get("clustered")) is not bool:
        raise ValueError("Missing or invalid seed or clustered evidence")
    drift = _number(meta.get("drift"))
    if drift is None or not 0 <= drift <= 1:
        raise ValueError("Missing or invalid drift evidence")
    hashes = meta.get("sha256")
    if (
        not _hash(meta.get("logical_sha256"))
        or not isinstance(hashes, list)
        or not hashes
        or not all(map(_hash, hashes))
    ):
        raise ValueError("Missing or invalid dataset hashes")


_Identity = tuple[str, int, int, int, str | None]


@dataclass(frozen=True)
class _Measurements:
    seconds: dict[str, float]
    evidence: dict[_Identity, tuple[int | None, str | None, str | None]]
    fixed_mix_seconds: float | None


def _measurement_identity(query_id: str, query: Mapping[str, Any]) -> _Identity:
    iteration, stream, run = query.get("iter"), query.get("stream"), query.get("run", 1)
    if not (type(iteration) is int and iteration >= 0 and type(stream) is int and stream >= 0):
        raise ValueError(f"Missing or invalid measurement identity for {query_id}")
    test_type = query.get("test_type")
    if type(run) is not int or run not in (1, 2) or (test_type is not None and not isinstance(test_type, str)):
        raise ValueError(f"Invalid measurement phase for {query_id}")
    return query_id, iteration, stream, run, test_type


def _measurements(
    payload: Mapping[str, Any], validated_queries: list[str], *, base_only: bool = False
) -> _Measurements:
    queries = payload.get("queries")
    if not isinstance(queries, list):
        raise ValueError("Missing queries evidence")
    by_query: dict[str, list[float]] = {
        query_id: []
        for query_id in _SUPPORTED_QUERY_IDS
        if query_id in validated_queries and (not base_only or query_id != _EXPERIMENTAL_QUERY_ID)
    }
    if not by_query:
        raise ValueError("Missing measured query IDs")
    evidence: dict[_Identity, tuple[int | None, str | None, str | None]] = {}
    for query in queries:
        if not isinstance(query, Mapping):
            raise ValueError("Invalid query evidence")
        if query.get("run_type") == "warmup":
            continue
        query_id = query.get("id")
        if base_only and query_id == _EXPERIMENTAL_QUERY_ID:
            continue
        if not isinstance(query_id, str) or query_id not in _SUPPORTED_QUERY_IDS:
            raise ValueError(f"Unsupported measured query: {query_id!r}")
        if query_id not in by_query:
            raise ValueError(f"Measured query {query_id} missing from validated_queries")
        if query.get("run_type") != "measurement":
            raise ValueError(f"Unsupported run type for {query_id}")
        milliseconds = _positive(query.get("ms"))
        if query.get("status") != "SUCCESS" or milliseconds is None or not milliseconds / 1000:
            raise ValueError(f"Missing or unsuccessful measurement for {query_id}")
        identity = _measurement_identity(query_id, query)
        if identity in evidence:
            raise ValueError(f"Duplicate measurement for {query_id}: {identity[1:]}")
        rows, digest, fetch_mode = query.get("rows"), query.get("digest"), query.get("fetch_mode")
        if rows is not None and (type(rows) is not int or rows < 0):
            raise ValueError(f"Invalid result row count for {query_id}")
        if any(value is not None and not isinstance(value, str) for value in (digest, fetch_mode)):
            raise ValueError(f"Invalid result evidence for {query_id}")
        evidence[identity] = (rows, digest, fetch_mode)
        by_query[query_id].append(milliseconds / 1000)
    if missing := [query_id for query_id, samples in by_query.items() if not samples]:
        raise ValueError(f"Missing measurements for {', '.join(missing)}")
    base_ids = [query_id for query_id in _QUERY_IDS if query_id in by_query]
    if base_ids:
        repetitions = {identity[1:] for identity in evidence if identity[0] == base_ids[0]}
        base_evidence = (identity for identity in evidence if identity[0] != _EXPERIMENTAL_QUERY_ID)
        if sum(len(by_query[query_id]) for query_id in base_ids) != len(base_ids) * len(repetitions) or any(
            identity[1:] not in repetitions for identity in base_evidence
        ):
            raise ValueError("Mismatched measurement identities within the query mix")
    seconds = {query_id: median(samples) for query_id, samples in by_query.items()}
    mix = math.fsum(seconds[query_id] for query_id in _QUERY_IDS) if len(base_ids) == len(_QUERY_IDS) else None
    return _Measurements(seconds, evidence, mix)


def fixed_mix_seconds(payload: Mapping[str, Any]) -> float | None:
    try:
        meta = _metadata(payload)
        return _measurements(payload, meta["validated_queries"], base_only=True).fixed_mix_seconds
    except ValueError:
        return None


def _engine(payload: Mapping[str, Any]) -> tuple[str, str]:
    platform = _block(payload, "platform")
    name, version = platform.get("name"), platform.get("version")
    if (
        not isinstance(name, str)
        or not isinstance(version, str)
        or any(value.strip().lower() in {"", "unknown"} for value in (name, version))
    ):
        raise ValueError("Missing platform name or version evidence")
    return name, version


def _compare_metadata(
    baseline: Mapping[str, Any], candidate: Mapping[str, Any], left: Mapping[str, Any], right: Mapping[str, Any]
) -> str:
    for field in ("profile", "seed", "row_count", "logical_sha256", "threads", "cache_policy", "drift"):
        if left[field] != right[field]:
            raise ValueError(f"Mismatched {field}")
    for section, fields in (
        ("benchmark", ("id", "scale_factor", "test_type")),
        ("run", ("timing_method", "fetch_mode")),
    ):
        base_section, cand_section = _block(baseline, section), _block(candidate, section)
        for field in fields:
            if base_section.get(field) != cand_section.get(field):
                raise ValueError(f"Mismatched {section}.{field}")
    if not _block(baseline, "run").get("timing_method"):
        raise ValueError("Missing timing method evidence")

    axes = [field for field in _AXES if left[field] != right[field]]
    base_engine, cand_engine = _engine(baseline), _engine(candidate)
    identical_files = left["sha256"] == right["sha256"]
    if base_engine != cand_engine:
        if axes or not identical_files or left["table_mode"] != "external":
            raise ValueError("Cross-engine comparison requires external readers of identical files")
        return "platform"
    if len(axes) > 1:
        raise ValueError(f"Comparison changes more than one axis: {', '.join(axes)}")
    if (not axes or axes == ["table_mode"]) and not identical_files:
        raise ValueError("Mismatched source file hashes")
    return axes[0] if axes else "repeat"


def _ratio(numerator: float, denominator: float) -> float | None:
    if denominator <= 0:
        return None
    result = numerator / denominator
    return result if math.isfinite(result) else None


def _setup_report(
    left: Mapping[str, Any],
    right: Mapping[str, Any],
    base_seconds: float | None,
    cand_seconds: float | None,
    *,
    unit: str = "mix",
) -> dict[str, Any]:
    count_key = "payback_mixes" if unit == "mix" else "payback_executions"
    base_setup = _positive(left.get("setup_seconds"))
    cand_setup = _positive(right.get("setup_seconds"))
    report: dict[str, Any] = {
        "baseline_setup_seconds": base_setup,
        "candidate_setup_seconds": cand_setup,
        count_key: None,
        "status": "not_native",
    }
    if left["table_mode"] == right["table_mode"] == "external":
        return report
    if left["table_mode"] == "native" and right["table_mode"] == "external":
        report["payback_side"] = "baseline"
        base_setup, cand_setup = cand_setup, base_setup
        base_seconds, cand_seconds = cand_seconds, base_seconds
    else:
        report["payback_side"] = "candidate"
    if base_seconds is None or cand_seconds is None:
        report["status"] = "missing_fixed_mix"
        return report
    if base_setup is None or cand_setup is None:
        report["status"] = "missing_setup"
        return report
    savings = base_seconds - cand_seconds
    extra_setup = cand_setup - base_setup
    report["additional_setup_seconds"] = extra_setup
    report[f"savings_seconds_per_{unit}"] = savings
    if savings < 0 or (savings == 0 and extra_setup > 0):
        report["status"] = "no_sustained_payback"
    elif extra_setup <= 0:
        report["status"], report[count_key] = "no_extra_setup", 0
    elif (count := _ratio(extra_setup, savings)) is not None:
        report["status"], report[count_key] = "payback", max(1, math.ceil(count))
    else:
        report["status"] = "unrepresentable_payback"
    return report


def _storage_report(left: Mapping[str, Any], right: Mapping[str, Any]) -> dict[str, Any]:
    def bytes_per_row(meta: Mapping[str, Any]) -> float | None:
        size = meta.get("storage_bytes")
        measured_bytes = _positive(size)
        if type(size) is int and measured_bytes is not None:
            rows = _positive(meta["row_count"])
            return _ratio(measured_bytes, rows) if rows is not None else None
        return None

    base_bytes, cand_bytes = bytes_per_row(left), bytes_per_row(right)
    return {
        "baseline_bytes_per_row": base_bytes,
        "candidate_bytes_per_row": cand_bytes,
        "candidate_over_baseline": (
            _ratio(cand_bytes, base_bytes)
            if left["table_mode"] == right["table_mode"] and base_bytes is not None and cand_bytes is not None
            else None
        ),
    }


def _promoted_paths(meta: Mapping[str, Any]) -> list[list[str]] | None:
    paths = meta.get("promoted_paths")
    if not isinstance(paths, list) or len(paths) != len(meta["sha256"]):
        return None
    for group in paths:
        if not isinstance(group, list) or not all(isinstance(path, str) and path for path in group):
            return None
        if len(set(group)) != len(group):
            return None
    return paths


def build_comparison_report(baseline: Mapping[str, Any], candidate: Mapping[str, Any]) -> dict[str, Any]:
    left, right = _metadata(baseline), _metadata(candidate)
    axis = _compare_metadata(baseline, candidate, left, right)
    base = _measurements(baseline, left["validated_queries"])
    cand = _measurements(candidate, right["validated_queries"])
    if base.evidence != cand.evidence:
        raise ValueError("Mismatched query measurement identities or result evidence")
    per_query = {
        query_id: {
            "baseline_seconds": base.seconds[query_id],
            "candidate_seconds": cand.seconds[query_id],
            "native_ingest_break_even": _setup_report(
                left, right, base.seconds[query_id], cand.seconds[query_id], unit="execution"
            ),
            "baseline_over_candidate": _ratio(base.seconds[query_id], cand.seconds[query_id]),
        }
        for query_id in base.seconds
    }

    def contrast(numerator: str, denominator: str) -> dict[str, Any] | None:
        if numerator not in per_query or denominator not in per_query:
            return None
        return {
            "baseline": _ratio(base.seconds[numerator], base.seconds[denominator]),
            "candidate": _ratio(cand.seconds[numerator], cand.seconds[denominator]),
        }

    fixed_mix = None
    if base.fixed_mix_seconds is not None and cand.fixed_mix_seconds is not None:
        fixed_mix = {
            "baseline_seconds": base.fixed_mix_seconds,
            "candidate_seconds": cand.fixed_mix_seconds,
            "baseline_over_candidate": _ratio(base.fixed_mix_seconds, cand.fixed_mix_seconds),
        }
    return {
        "changed_axis": axis,
        "baseline_table_mode": left["table_mode"],
        "candidate_table_mode": right["table_mode"],
        "baseline_layout": left["layout"],
        "candidate_layout": right["layout"],
        "fixed_mix": fixed_mix,
        "per_query": per_query,
        "native_ingest_break_even": _setup_report(left, right, base.fixed_mix_seconds, cand.fixed_mix_seconds),
        "storage_efficiency": _storage_report(left, right),
        "projection_reconstruction": {
            "projection": per_query.get("SS08"),
            "reconstruction": per_query.get("SS17"),
        },
        "optimizer": {
            "flat": per_query.get("SS19"),
            "materialized_preprojection": per_query.get("SS20"),
            "flat_over_materialized": contrast("SS19", "SS20"),
        },
        "type_drift": per_query.get("SS15"),
        "flexibility": {"presence": per_query.get("SS16"), "dynamic_keys": per_query.get("SS18")},
        "shredding": {
            "bucket": per_query.get("SS09"),
            "mirror": per_query.get("SS10"),
            "mirror_over_bucket": contrast("SS10", "SS09"),
            "baseline_source_promoted_paths": _promoted_paths(left),
            "candidate_source_promoted_paths": _promoted_paths(right),
        },
    }
