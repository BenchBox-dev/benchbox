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

DATAGEN_COHORT_BENCHMARKS = frozenset({"tpcds_obt"})
DATAGEN_COHORT_BACKEND = "benchbox-datagen"
DATAGEN_COHORT_HASH_LENGTH = 8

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


def datagen_cohort_tag(
    benchmark_id: str | None,
    data_generator_backend: object,
    data_generation_hash: object,
) -> str | None:
    if _normalize_benchmark_id(benchmark_id) not in DATAGEN_COHORT_BENCHMARKS:
        return None
    if data_generator_backend != DATAGEN_COHORT_BACKEND:
        return None
    if not isinstance(data_generation_hash, str) or not data_generation_hash:
        return None
    return f"datagen-{data_generation_hash[:DATAGEN_COHORT_HASH_LENGTH]}"


def bundle_query_workload_tag(bundle: Mapping[str, Any]) -> str | None:
    benchmark_id = _benchmark_id_from_bundle(bundle)
    revisions, _ = effective_query_revisions(bundle)
    benchmark = bundle.get("benchmark")
    section = benchmark if isinstance(benchmark, Mapping) else {}
    tags = (
        query_workload_cohort_tag(benchmark_id, revisions),
        datagen_cohort_tag(benchmark_id, section.get("data_generator_backend"), section.get("data_generation_hash")),
    )
    return "+".join(tag for tag in tags if tag) or None


def stored_query_workload_tag(benchmark_id: str | None, metadata: Mapping[str, Any]) -> str | None:
    normalized = _normalize_benchmark_id(benchmark_id)
    revisions, _ = _effective_revisions_for(
        normalized,
        metadata.get("query_revisions") if isinstance(metadata, Mapping) else None,
    )
    tags = (
        query_workload_cohort_tag(normalized, revisions),
        datagen_cohort_tag(
            normalized,
            metadata.get("data_generator_backend") if isinstance(metadata, Mapping) else None,
            metadata.get("data_generation_hash") if isinstance(metadata, Mapping) else None,
        ),
    )
    return "+".join(tag for tag in tags if tag) or None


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
