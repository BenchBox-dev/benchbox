from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

CLICKBENCH_BENCHMARK_ID = "clickbench"
CLICKBENCH_Q43_QUERY_ID = "Q43"
CLICKBENCH_Q43_REVISION_UNPAGINATED = "unpaginated"
CLICKBENCH_Q43_REVISION_LIMIT_OFFSET = "limit-10-offset-1000"

CURRENT_QUERY_REVISIONS: dict[str, dict[str, str]] = {
    CLICKBENCH_BENCHMARK_ID: {
        CLICKBENCH_Q43_QUERY_ID: CLICKBENCH_Q43_REVISION_LIMIT_OFFSET,
    },
}

LEGACY_QUERY_REVISIONS: dict[str, dict[str, str]] = {
    CLICKBENCH_BENCHMARK_ID: {
        CLICKBENCH_Q43_QUERY_ID: CLICKBENCH_Q43_REVISION_UNPAGINATED,
    },
}

_TRANSITION_NOTES: dict[tuple[str, str], str] = {
    (CLICKBENCH_BENCHMARK_ID, CLICKBENCH_Q43_QUERY_ID): (
        "ClickBench Q43 added LIMIT 10 OFFSET 1000 to match upstream; "
        "pre-change and post-change Q43 timings are separated and excluded from direct deltas."
    ),
}


def _normalize_benchmark_id(value: object) -> str:
    return str(value or "").strip().lower()


def _benchmark_id_from_bundle(data: Mapping[str, Any]) -> str:
    benchmark = data.get("benchmark")
    if isinstance(benchmark, Mapping):
        return _normalize_benchmark_id(benchmark.get("id") or benchmark.get("name"))
    return ""


def _benchmark_id_from_result(result: Any) -> str:
    return _normalize_benchmark_id(getattr(result, "benchmark_id", None) or getattr(result, "benchmark_name", None))


def canonical_query_revision_key(benchmark_id: str | None, query_id: object) -> str:
    raw = str(query_id or "").strip()
    if not raw:
        return ""
    if _normalize_benchmark_id(benchmark_id) == CLICKBENCH_BENCHMARK_ID:
        stripped = raw[1:] if raw[:1].upper() == "Q" else raw
        if stripped.isdigit():
            return f"Q{int(stripped)}"
    return raw


def normalize_query_revisions(value: object, *, benchmark_id: str | None = None) -> dict[str, str] | None:
    if not isinstance(value, Mapping):
        return None
    normalized: dict[str, str] = {}
    for key, revision in value.items():
        if not isinstance(revision, str) or not revision.strip():
            continue
        canonical = canonical_query_revision_key(benchmark_id, key)
        if canonical:
            normalized[canonical] = revision.strip()
    return normalized or None


def current_query_revisions(benchmark_id: str | None) -> dict[str, str] | None:
    revisions = CURRENT_QUERY_REVISIONS.get(_normalize_benchmark_id(benchmark_id))
    return dict(revisions) if revisions else None


def _effective_revisions_for(
    benchmark_id: str,
    recorded_raw: object,
) -> tuple[dict[str, str], set[str]]:
    recorded = normalize_query_revisions(recorded_raw, benchmark_id=benchmark_id) or {}
    defaults = LEGACY_QUERY_REVISIONS.get(benchmark_id)
    if not defaults:
        return recorded, set()
    merged = dict(defaults)
    merged.update(recorded)
    inferred_keys = {key for key in defaults if key not in recorded}
    return merged, inferred_keys


def effective_query_revisions(data: Mapping[str, Any]) -> tuple[dict[str, str], bool]:
    benchmark = data.get("benchmark") if isinstance(data, Mapping) else None
    if not isinstance(benchmark, Mapping):
        return {}, False
    benchmark_id = _benchmark_id_from_bundle(data)
    revisions, inferred_keys = _effective_revisions_for(benchmark_id, benchmark.get("query_revisions"))
    return revisions, bool(inferred_keys)


def effective_results_query_revisions(result: Any) -> tuple[dict[str, str], bool]:
    benchmark_id = _benchmark_id_from_result(result)
    revisions, inferred_keys = _effective_revisions_for(benchmark_id, getattr(result, "query_revisions", None))
    return revisions, bool(inferred_keys)


def query_revisions_key(revisions: Mapping[str, str] | None) -> str:
    if not revisions:
        return ""
    return ",".join(f"{query_id}={revision}" for query_id, revision in sorted(revisions.items()))


def stored_query_revisions_key(benchmark_id: str | None, metadata: Mapping[str, Any]) -> str:
    normalized = _normalize_benchmark_id(benchmark_id)
    if normalized == "tpcds_obt":
        return stored_query_workload_tag(normalized, metadata) or ""
    revisions, _ = _effective_revisions_for(
        normalized,
        metadata.get("query_revisions") if isinstance(metadata, Mapping) else None,
    )
    return query_revisions_key(revisions)


def query_workload_cohort_tag(benchmark_id: str | None, revisions: Mapping[str, str] | None) -> str | None:
    if not revisions:
        return None
    normalized = _normalize_benchmark_id(benchmark_id)
    legacy = LEGACY_QUERY_REVISIONS.get(normalized, {})
    changed = [
        f"{query_id.lower()}-{revision}"
        for query_id, revision in sorted(revisions.items())
        if legacy.get(query_id) != revision
    ]
    return "+".join(changed) if changed else None


def bundle_query_workload_tag(bundle: Mapping[str, Any]) -> str | None:
    benchmark_id = _benchmark_id_from_bundle(bundle)
    revisions, _ = effective_query_revisions(bundle)
    tag = query_workload_cohort_tag(benchmark_id, revisions)
    if benchmark_id != "tpcds_obt":
        return tag
    from benchbox.core.results.corpus_rule import (
        RETAINED_LEGACY_OBT_DIGESTS,
        RETAINED_OBT_NO_REFERENCE_DIGESTS,
        obt_archive_digest,
    )

    digest = obt_archive_digest(bundle)
    if digest in RETAINED_LEGACY_OBT_DIGESTS or digest in RETAINED_OBT_NO_REFERENCE_DIGESTS:
        return tag
    config = bundle.get("config")
    seed = config.get("seed") if isinstance(config, Mapping) else None
    identity = _obt_generation_identity(bundle)
    if identity is None:
        return tag
    parts = [tag] if tag else []
    parts.extend(identity)
    phases = bundle.get("phases")
    if isinstance(phases, Mapping):
        power = phases.get("power_test")
        if isinstance(power, Mapping) and str(power.get("status")).upper() == "COMPLETED":
            parts.append(f"seed-{seed}" if seed is not None else "seed-default")
        second = phases.get("power_test_2")
        if isinstance(second, Mapping) and str(second.get("status")).upper() == "COMPLETED":
            parts.append("power_test_2")
        for name in ("throughput_test", "throughput_test_2"):
            block = phases.get(name)
            if isinstance(block, Mapping) and str(block.get("status")).upper() == "COMPLETED":
                streams = block.get("stream_results")
                if isinstance(streams, list):
                    parts.append(f"{name}-{len(streams)}")
    return "+".join(parts) or None


def _obt_generation_identity(bundle: Mapping[str, Any]) -> list[str] | None:
    validation = bundle.get("validation")
    checks = validation.get("stream_checks") if isinstance(validation, Mapping) else None
    references = checks.get("references") if isinstance(checks, Mapping) else None
    receipt = references[0] if isinstance(references, list) and len(references) == 1 else None
    benchmark = bundle.get("benchmark")
    query_generation = receipt.get("query_generation_hash") if isinstance(receipt, Mapping) else None
    layout = benchmark.get("data_generation_hash") if isinstance(benchmark, Mapping) else None
    if not (isinstance(query_generation, str) and query_generation and isinstance(layout, str) and layout):
        return None
    return [f"qgen-{query_generation[:12]}", f"layout-{layout[:12]}"]


def stored_query_workload_tag(benchmark_id: str | None, metadata: Mapping[str, Any]) -> str | None:
    normalized = _normalize_benchmark_id(benchmark_id)
    if normalized == "tpcds_obt":
        return metadata.get("obt_workload")
    revisions, _ = _effective_revisions_for(
        normalized,
        metadata.get("query_revisions") if isinstance(metadata, Mapping) else None,
    )
    return query_workload_cohort_tag(normalized, revisions)


def _transition_reason(
    benchmark_id: str,
    query_id: str,
    baseline_revision: str | None,
    current_revision: str | None,
) -> str:
    note = _TRANSITION_NOTES.get((benchmark_id, query_id))
    if note:
        return note
    return (
        f"Query {query_id} changed workload revision ({baseline_revision or 'unspecified'} "
        f"vs {current_revision or 'unspecified'}); timings are separated and excluded from direct deltas."
    )


def find_query_revision_transitions(
    baseline: Mapping[str, Any],
    current: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    baseline_benchmark = _benchmark_id_from_bundle(baseline)
    current_benchmark = _benchmark_id_from_bundle(current)
    if baseline_benchmark and current_benchmark and baseline_benchmark != current_benchmark:
        return {}
    benchmark_id = baseline_benchmark or current_benchmark
    baseline_section = baseline.get("benchmark") if isinstance(baseline, Mapping) else None
    current_section = current.get("benchmark") if isinstance(current, Mapping) else None
    base_revs, base_inferred = _effective_revisions_for(
        benchmark_id,
        baseline_section.get("query_revisions") if isinstance(baseline_section, Mapping) else None,
    )
    curr_revs, curr_inferred = _effective_revisions_for(
        benchmark_id,
        current_section.get("query_revisions") if isinstance(current_section, Mapping) else None,
    )
    transitions: dict[str, dict[str, Any]] = {}
    for query_id in sorted(set(base_revs) | set(curr_revs)):
        base_rev = base_revs.get(query_id)
        curr_rev = curr_revs.get(query_id)
        if base_rev == curr_rev:
            continue
        transitions[query_id] = {
            "query_id": query_id,
            "baseline_revision": base_rev,
            "current_revision": curr_rev,
            "baseline_inferred": query_id in base_inferred,
            "current_inferred": query_id in curr_inferred,
            "reason": _transition_reason(benchmark_id, query_id, base_rev, curr_rev),
        }
    return transitions


def find_results_query_revision_transitions(results: Sequence[Any]) -> dict[str, dict[str, Any]]:
    if len(results) < 2:
        return {}
    benchmark_ids = {_benchmark_id_from_result(result) for result in results if _benchmark_id_from_result(result)}
    if len(benchmark_ids) > 1:
        return {}
    benchmark_id = next(iter(benchmark_ids), "")
    per_result = [effective_results_query_revisions(result)[0] for result in results]
    all_keys = sorted({key for revisions in per_result for key in revisions})
    transitions: dict[str, dict[str, Any]] = {}
    for query_id in all_keys:
        distinct = {revisions.get(query_id) for revisions in per_result}
        if len(distinct) <= 1:
            continue
        revisions_by_platform = {
            str(getattr(result, "platform", f"run_{index}")): revisions.get(query_id)
            for index, (result, revisions) in enumerate(zip(results, per_result, strict=True))
        }
        ordered_revisions = sorted({rev or "unspecified" for rev in distinct})
        transitions[query_id] = {
            "query_id": query_id,
            "revisions": ordered_revisions,
            "revisions_by_platform": revisions_by_platform,
            "reason": _transition_reason(
                benchmark_id,
                query_id,
                ordered_revisions[0],
                ordered_revisions[-1],
            ),
        }
    return transitions


def match_query_transition(
    transitions: Mapping[str, dict[str, Any]],
    benchmark_id: str | None,
    query_id: object,
) -> dict[str, Any] | None:
    if not transitions:
        return None
    canonical = canonical_query_revision_key(benchmark_id, query_id)
    return transitions.get(canonical) or transitions.get(str(query_id))


def check_query_workload_compatibility(
    baseline: Mapping[str, Any],
    current: Mapping[str, Any],
) -> dict[str, Any]:
    transitions = find_query_revision_transitions(baseline, current)
    if not transitions:
        return {
            "status": "compatible",
            "compatible": True,
            "separated_queries": [],
            "transitions": {},
            "warning": None,
        }
    parts = []
    for query_id, detail in transitions.items():
        base_label = detail["baseline_revision"] or "unspecified"
        if detail["baseline_inferred"]:
            base_label += " (pre-transition historical bundle)"
        curr_label = detail["current_revision"] or "unspecified"
        if detail["current_inferred"]:
            curr_label += " (pre-transition historical bundle)"
        parts.append(f"{query_id} ({base_label} vs {curr_label})")
    warning = (
        "Workload transition detected for "
        + ", ".join(parts)
        + "; affected query timings are separated while unchanged queries remain comparable."
    )
    return {
        "status": "partial",
        "compatible": True,
        "separated_queries": sorted(transitions),
        "transitions": transitions,
        "warning": warning,
    }
