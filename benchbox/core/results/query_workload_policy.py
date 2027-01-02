from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from itertools import chain
from typing import Any

from benchbox.core.results.release_history import resolve_benchbox_version

CLICKBENCH_BENCHMARK_ID = "clickbench"
CLICKBENCH_Q43_QUERY_ID = "Q43"
CLICKBENCH_Q43_REVISION_UNPAGINATED = "unpaginated"
CLICKBENCH_Q43_REVISION_LIMIT_OFFSET = "limit-10-offset-1000"
VECTOR_SEARCH_BENCHMARK_ID = "vector_search"
READ_PRIMITIVES_BENCHMARK_ID = "read_primitives"
READ_PRIMITIVES_UNIT_PRICE_QUERY_ID = "decimal_arithmetic"
READ_PRIMITIVES_UNIT_PRICE_REVISION_PLAIN = "plain-division"
READ_PRIMITIVES_UNIT_PRICE_REVISION_FIXED = "fixed-quotient"
_FIXED_QUOTIENT_ENGINES = frozenset({"polars", "datafusion", "pyspark", "lakesail"})
_FIXED_QUOTIENT_RELEASE = "0.6.1"
VECTOR_SEARCH_Q5_QUERY_ID = "Q5"
VECTOR_SEARCH_Q5_REVISION_EXACT_SCAN = "exact-scan"
VECTOR_SEARCH_Q5_REVISION_UNAVAILABLE = "not-supported"
VECTOR_SEARCH_Q5_REVISION_HNSW = "duckdb-hnsw"
VECTOR_SEARCH_Q5_REVISION_PGVECTOR_HNSW = "postgresql-pgvector-hnsw"
VECTOR_SEARCH_ANN_REVISIONS = (VECTOR_SEARCH_Q5_REVISION_HNSW, VECTOR_SEARCH_Q5_REVISION_PGVECTOR_HNSW)
_HNSW_SETTINGS_SUFFIX = r"(-ef_construction-[1-9][0-9]*)?(-ef_search-[1-9][0-9]*)?(-m-[1-9][0-9]*)?(?![\s\S])"
VECTOR_SEARCH_Q5_DUCKDB_PATTERN = f"^{VECTOR_SEARCH_Q5_REVISION_HNSW}{_HNSW_SETTINGS_SUFFIX}"
VECTOR_SEARCH_Q5_PGVECTOR_PATTERN = f"^{VECTOR_SEARCH_Q5_REVISION_PGVECTOR_HNSW}{_HNSW_SETTINGS_SUFFIX}"
VECTOR_SEARCH_POSTGRESQL_BACKEND = "postgresql"
VECTOR_SEARCH_COUNT_REVISION_SCALED = "vector-count-scaled"
VECTOR_SEARCH_COUNT_REVISION_UNVERIFIED = "vector-count-unverified"
VECTOR_SEARCH_COUNT_REVISION_BY_CONTRACT = {
    "scaled": VECTOR_SEARCH_COUNT_REVISION_SCALED,
    "unverified": VECTOR_SEARCH_COUNT_REVISION_UNVERIFIED,
}
THROUGHPUT_TEST_2_START_KEY = "throughput_test_2_start"
THROUGHPUT_TEST_2_START_TAGS = {"maintenance_test_end": "throughput-2-from-maintenance-end"}
VECTOR_SEARCH_WIDTH_REVISION = "vector-width"
VECTOR_SEARCH_WIDTH_UNKNOWN = "unknown"
_VECTOR_COUNT_REVISION_PATTERN = re.compile(
    "(?:"
    + "|".join((*VECTOR_SEARCH_COUNT_REVISION_BY_CONTRACT.values(), VECTOR_SEARCH_WIDTH_REVISION))
    + f")-(?:[1-9][0-9]*|{VECTOR_SEARCH_WIDTH_UNKNOWN})"
)
VECTOR_SEARCH_UNCHANGED_WIDTH = 128
VECTOR_SEARCH_COUNT_METADATA_KEY = "vector_count_revision"
_HAVOC_REVENUE_IDS = tuple(f"{q}_v{v}" for q in (6, 19) for v in range(1, 11))
_HAVOC_TWO_STAGE_ID = "1_v7"
_HAVOC_REVISED_IDS = (*_HAVOC_REVENUE_IDS, _HAVOC_TWO_STAGE_ID)

CURRENT_QUERY_REVISIONS: dict[str, dict[str, str]] = {
    "tpchavoc": dict.fromkeys(_HAVOC_REVISED_IDS, "r2"),
    CLICKBENCH_BENCHMARK_ID: {
        CLICKBENCH_Q43_QUERY_ID: CLICKBENCH_Q43_REVISION_LIMIT_OFFSET,
    },
    VECTOR_SEARCH_BENCHMARK_ID: {
        VECTOR_SEARCH_Q5_QUERY_ID: VECTOR_SEARCH_Q5_REVISION_HNSW,
    },
}

DATAFRAME_QUERY_REVISIONS: dict[str, dict[str, str]] = {
    READ_PRIMITIVES_BENCHMARK_ID: {
        READ_PRIMITIVES_UNIT_PRICE_QUERY_ID: READ_PRIMITIVES_UNIT_PRICE_REVISION_PLAIN,
    },
}

LEGACY_QUERY_REVISIONS: dict[str, dict[str, str]] = {
    "tpchavoc": dict.fromkeys(_HAVOC_REVISED_IDS, "r1"),
    CLICKBENCH_BENCHMARK_ID: {
        CLICKBENCH_Q43_QUERY_ID: CLICKBENCH_Q43_REVISION_UNPAGINATED,
    },
    VECTOR_SEARCH_BENCHMARK_ID: {
        VECTOR_SEARCH_Q5_QUERY_ID: VECTOR_SEARCH_Q5_REVISION_EXACT_SCAN,
    },
}

_TRANSITION_NOTES: dict[tuple[str, str], str] = {
    **dict.fromkeys(
        (("tpchavoc", key) for key in _HAVOC_REVENUE_IDS),
        "TPC-Havoc Q6 and Q19 SQL now bind run inputs and use explicit bounds. "
        "Re-run older SQL baselines; these timings are excluded from direct deltas.",
    ),
    ("tpchavoc", _HAVOC_TWO_STAGE_ID): (
        "TPC-Havoc 1_v7 SQL changed from array aggregation to two-stage aggregation; "
        "pre-change and post-change 1_v7 timings are separated and excluded from direct deltas."
    ),
    (CLICKBENCH_BENCHMARK_ID, CLICKBENCH_Q43_QUERY_ID): (
        "ClickBench Q43 added LIMIT 10 OFFSET 1000 to match upstream; "
        "pre-change and post-change Q43 timings are separated and excluded from direct deltas."
    ),
    (VECTOR_SEARCH_BENCHMARK_ID, VECTOR_SEARCH_Q5_QUERY_ID): (
        "Vector Search Q5 changed from an exact scan repeating Q1 to a verified DuckDB HNSW search; "
        "pre-change and post-change Q5 timings are separated and excluded from direct deltas."
    ),
    (READ_PRIMITIVES_BENCHMARK_ID, READ_PRIMITIVES_UNIT_PRICE_QUERY_ID): (
        "Read Primitives decimal_arithmetic in DataFrame mode changed from a fixed-point unit price to plain "
        "division; pre-change and post-change timings are separated and excluded from direct deltas."
    ),
}
_ANN_ENGINE_TRANSITION_NOTE = (
    "Vector Search Q5 ran on different ANN engines (DuckDB vss HNSW and PostgreSQL pgvector HNSW); "
    "their timings are separated and never pooled in direct deltas or rankings."
)
_HNSW_SETTINGS_TRANSITION_NOTE = (
    "Vector Search Q5 used different HNSW settings ({baseline} vs {current}), which change recall as well as "
    "latency; the timings are separated. Read each latency with its own recall."
)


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
    benchmark = _normalize_benchmark_id(benchmark_id)
    if benchmark == "tpchavoc":
        from benchbox.core.results.query_normalizer import normalize_query_id

        return normalize_query_id(raw)
    if benchmark in (CLICKBENCH_BENCHMARK_ID, VECTOR_SEARCH_BENCHMARK_ID):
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


def vector_search_q5_revision(vector_search: object) -> str:
    backend = vector_search.get("backend") if isinstance(vector_search, Mapping) else None
    if backend == VECTOR_SEARCH_POSTGRESQL_BACKEND:
        return VECTOR_SEARCH_Q5_REVISION_PGVECTOR_HNSW
    return VECTOR_SEARCH_Q5_REVISION_HNSW


def hnsw_tuned_revision(revision: str, settings: Mapping[str, int] | None) -> str:
    return "-".join([revision, *(f"{name}-{value}" for name, value in sorted((settings or {}).items()))])


def ann_engine_revision(revision: str | None) -> str | None:
    return next(
        (base for base in VECTOR_SEARCH_ANN_REVISIONS if revision == base or (revision or "").startswith(f"{base}-")),
        None,
    )


def vector_recall_text(vector_search: object, query_revisions: Mapping[str, str] | None) -> str | None:
    if not isinstance(vector_search, Mapping) or "recall_at_10" not in vector_search:
        return None
    revision = (query_revisions or {}).get(VECTOR_SEARCH_Q5_QUERY_ID) or "revision not recorded"
    probes = _recall_probes(vector_search)
    return f"{vector_search['recall_at_10']:.1%} over {probes} probe{'' if probes == 1 else 's'} ({revision})"


def _recall_probes(vector_search: Mapping[str, Any]) -> int:
    return vector_search.get("recall_probes", 1)


def bundle_vector_recall(data: Mapping[str, Any]) -> str | None:
    benchmark = data.get("benchmark")
    if not isinstance(benchmark, Mapping):
        return None
    return vector_recall_text(benchmark.get("vector_search"), effective_query_revisions(data)[0])


def vector_recall_comparison(baseline: Mapping[str, Any], current: Mapping[str, Any]) -> dict[str, str | None] | None:
    recall = {"baseline": bundle_vector_recall(baseline), "current": bundle_vector_recall(current)}
    if not any(recall.values()):
        return None
    if (
        all(recall.values())
        and len({_recall_probes(data["benchmark"]["vector_search"]) for data in (baseline, current)}) > 1
    ):
        recall["note"] = "not comparable: recall was measured on different numbers of probes"
    return recall


def is_pgvector_q5_revision(revision: str | None) -> bool:
    return re.fullmatch(VECTOR_SEARCH_Q5_PGVECTOR_PATTERN, revision or "") is not None


def current_query_revisions(
    benchmark_id: str | None,
    vector_search: object = None,
    *,
    platform: str | None = None,
    hnsw_settings: Mapping[str, int] | None = None,
    mode: str | None = None,
) -> dict[str, str] | None:
    normalized = _normalize_benchmark_id(benchmark_id)
    mode_revisions = DATAFRAME_QUERY_REVISIONS if mode == "dataframe" and _had_fixed_quotient(platform) else {}
    revisions = mode_revisions.get(normalized) or CURRENT_QUERY_REVISIONS.get(normalized)
    if not revisions:
        return None
    revisions = dict(revisions)
    if normalized == VECTOR_SEARCH_BENCHMARK_ID:
        if (platform or "").lower() == VECTOR_SEARCH_POSTGRESQL_BACKEND:
            revisions[VECTOR_SEARCH_Q5_QUERY_ID] = VECTOR_SEARCH_Q5_REVISION_PGVECTOR_HNSW
        elif vector_search is None and platform and platform.lower() not in {"duckdb", "ducklake"}:
            revisions[VECTOR_SEARCH_Q5_QUERY_ID] = VECTOR_SEARCH_Q5_REVISION_UNAVAILABLE
        else:
            revisions[VECTOR_SEARCH_Q5_QUERY_ID] = vector_search_q5_revision(vector_search)
        if revisions[VECTOR_SEARCH_Q5_QUERY_ID] in VECTOR_SEARCH_ANN_REVISIONS:
            revisions[VECTOR_SEARCH_Q5_QUERY_ID] = hnsw_tuned_revision(
                revisions[VECTOR_SEARCH_Q5_QUERY_ID], hnsw_settings
            )
    return revisions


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
    parts = (query_revisions_key(revisions), stored_vector_count_revision(metadata))
    return ",".join(part for part in parts if part)


def query_workload_cohort_tag(benchmark_id: str | None, revisions: Mapping[str, str] | None) -> str | None:
    if not revisions:
        return None
    normalized = _normalize_benchmark_id(benchmark_id)
    legacy = LEGACY_QUERY_REVISIONS.get(normalized) or DATAFRAME_QUERY_REVISIONS.get(normalized, {})
    changed = [
        f"{query_id.lower()}-{revision}"
        for query_id, revision in sorted(revisions.items())
        if legacy.get(query_id) != revision
    ]
    return "+".join(changed) if changed else None


def vector_search_count_tag(bundle: Mapping[str, Any]) -> str | None:
    from benchbox.core.results import corpus_rule
    from benchbox.core.results.integrity_validator import vector_count_contract

    benchmark = bundle.get("benchmark")
    if not isinstance(benchmark, Mapping) or not corpus_rule.is_vector_search_section(benchmark):
        return None
    width = benchmark.get("dimensions", VECTOR_SEARCH_UNCHANGED_WIDTH)
    if width == VECTOR_SEARCH_UNCHANGED_WIDTH:
        return None
    contract = vector_count_contract(dict(benchmark)) or ""
    revision = VECTOR_SEARCH_COUNT_REVISION_BY_CONTRACT.get(contract, VECTOR_SEARCH_WIDTH_REVISION)
    return f"{revision}-{width if type(width) is int and width > 0 else VECTOR_SEARCH_WIDTH_UNKNOWN}"


def stored_vector_count_revision(metadata: Mapping[str, Any]) -> str | None:
    revision = metadata.get(VECTOR_SEARCH_COUNT_METADATA_KEY) if isinstance(metadata, Mapping) else None
    if revision in VECTOR_SEARCH_COUNT_REVISION_BY_CONTRACT.values():
        return f"{revision}-{VECTOR_SEARCH_WIDTH_UNKNOWN}"
    return revision if isinstance(revision, str) and _VECTOR_COUNT_REVISION_PATTERN.fullmatch(revision) else None


def vector_width_unknown(workload_tag: str | None) -> bool:
    return (workload_tag or "").endswith(f"-{VECTOR_SEARCH_WIDTH_UNKNOWN}")


def recorded_throughput_test_2_start(bundle: Mapping[str, Any]) -> object:
    summary = bundle.get("summary")
    metrics = summary.get("tpc_metrics") if isinstance(summary, Mapping) else None
    return metrics.get(THROUGHPUT_TEST_2_START_KEY) if isinstance(metrics, Mapping) else None


def _throughput_test_2_start_tag(start: object) -> str | None:
    return THROUGHPUT_TEST_2_START_TAGS.get(start) if isinstance(start, str) else None


def bundle_query_workload_tag(bundle: Mapping[str, Any]) -> str | None:
    benchmark_id = _benchmark_id_from_bundle(bundle)
    revisions, _ = effective_query_revisions(bundle)
    tags = (
        query_workload_cohort_tag(benchmark_id, revisions),
        vector_search_count_tag(bundle),
        _throughput_test_2_start_tag(recorded_throughput_test_2_start(bundle)),
    )
    return "+".join(tag for tag in tags if tag) or None


def stored_query_workload_tag(
    benchmark_id: str | None, metadata: Mapping[str, Any], metric: str | None = None
) -> str | None:
    normalized = _normalize_benchmark_id(benchmark_id)
    revisions, _ = _effective_revisions_for(
        normalized,
        metadata.get("query_revisions") if isinstance(metadata, Mapping) else None,
    )
    start = metadata.get(THROUGHPUT_TEST_2_START_KEY) if metric == "qph_at_size" else None
    tags = (
        query_workload_cohort_tag(normalized, revisions),
        stored_vector_count_revision(metadata),
        _throughput_test_2_start_tag(start),
    )
    return "+".join(tag for tag in tags if tag) or None


def _transition_reason(
    benchmark_id: str,
    query_id: str,
    baseline_revision: str | None,
    current_revision: str | None,
) -> str:
    if benchmark_id == VECTOR_SEARCH_BENCHMARK_ID and query_id == VECTOR_SEARCH_Q5_QUERY_ID:
        engines = (ann_engine_revision(baseline_revision), ann_engine_revision(current_revision))
        if all(engines):
            if engines[0] != engines[1]:
                return _ANN_ENGINE_TRANSITION_NOTE
            return _HNSW_SETTINGS_TRANSITION_NOTE.format(baseline=baseline_revision, current=current_revision)
    if benchmark_id == VECTOR_SEARCH_BENCHMARK_ID and VECTOR_SEARCH_Q5_REVISION_UNAVAILABLE in (
        baseline_revision,
        current_revision,
    ):
        return "Q5 is unavailable on an exact-only platform. No indexed timing or recall can be compared."
    note = _TRANSITION_NOTES.get((benchmark_id, query_id))
    if note:
        return note
    return (
        f"Query {query_id} changed workload revision ({baseline_revision or 'unspecified'} "
        f"vs {current_revision or 'unspecified'}); timings are separated and excluded from direct deltas."
    )


def _havoc_coverage(rows: Iterable[Any]) -> set[str] | None:
    keys: set[str] = set()
    for row in rows:
        if isinstance(row, Mapping):
            raw = row.get("id") or row.get("query_id") or row.get("query")
        else:
            raw = getattr(row, "query_id", None)
        key = canonical_query_revision_key("tpchavoc", raw)
        if not key:
            return None
        keys.add(key)
    return keys or None


def _had_fixed_quotient(platform: object) -> bool:
    return str(platform or "").lower().removesuffix("-df") in _FIXED_QUOTIENT_ENGINES


def _compared_revisions(
    benchmark_id: str,
    recorded: object,
    platform: object,
    dataframe: bool,
    version: str | None,
) -> tuple[dict[str, str], set[str]]:
    revisions, inferred = _effective_revisions_for(benchmark_id, recorded)
    if benchmark_id != READ_PRIMITIVES_BENCHMARK_ID:
        return revisions, inferred
    stamp = revisions.pop(READ_PRIMITIVES_UNIT_PRICE_QUERY_ID, None)
    if stamp is None and dataframe and _had_fixed_quotient(platform) and version in (None, _FIXED_QUOTIENT_RELEASE):
        revisions[READ_PRIMITIVES_UNIT_PRICE_QUERY_ID] = READ_PRIMITIVES_UNIT_PRICE_REVISION_FIXED
        inferred.add(READ_PRIMITIVES_UNIT_PRICE_QUERY_ID)
    return revisions, inferred


def compared_bundle_revisions(data: Mapping[str, Any], benchmark_id: str) -> tuple[dict[str, str], set[str]]:
    benchmark = data.get("benchmark")
    platform = data.get("platform")
    platform = platform if isinstance(platform, Mapping) else {}
    config = data.get("config")
    config = config if isinstance(config, Mapping) else {}
    mode = config.get("execution_mode") or config.get("mode")
    export = data.get("export")
    run = data.get("run")
    version, _ = resolve_benchbox_version(
        export.get("benchbox_version") if isinstance(export, Mapping) else None,
        run.get("timestamp") if isinstance(run, Mapping) else None,
    )
    return _compared_revisions(
        benchmark_id,
        benchmark.get("query_revisions") if isinstance(benchmark, Mapping) else None,
        platform.get("name"),
        mode == "dataframe" or str(platform.get("variant", "")).endswith("-df"),
        version,
    )


def _compared_result_revisions(result: Any, benchmark_id: str) -> dict[str, str]:
    data = getattr(result, "_corpus_rule_data", None)
    if data is not None:
        return compared_bundle_revisions(data, benchmark_id)[0]
    info = getattr(result, "platform_info", None) or {}
    mode = (getattr(result, "execution_metadata", None) or {}).get("mode") or info.get("execution_mode")
    return _compared_revisions(
        benchmark_id,
        getattr(result, "query_revisions", None),
        getattr(result, "platform", None),
        mode == "dataframe" or str(info.get("variant", "")).endswith("-df"),
        None,
    )[0]


def stored_comparison_metadata(
    benchmark_id: str,
    metadata: Mapping[str, Any],
    platform: str,
    timestamp: str,
) -> Mapping[str, Any]:
    if benchmark_id != READ_PRIMITIVES_BENCHMARK_ID:
        return metadata
    info = metadata.get("platform_info") or {}
    version, _ = resolve_benchbox_version(metadata.get("benchbox_version"), timestamp)
    dataframe = info.get("execution_mode") == "dataframe" or str(info.get("variant", "")).endswith("-df")
    revisions, _ = _compared_revisions(benchmark_id, metadata.get("query_revisions"), platform, dataframe, version)
    return {**metadata, "query_revisions": revisions}


def find_query_revision_transitions(
    baseline: Mapping[str, Any],
    current: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    baseline_benchmark = _benchmark_id_from_bundle(baseline)
    current_benchmark = _benchmark_id_from_bundle(current)
    if baseline_benchmark and current_benchmark and baseline_benchmark != current_benchmark:
        return {}
    benchmark_id = baseline_benchmark or current_benchmark
    base_revs, base_inferred = compared_bundle_revisions(baseline, benchmark_id)
    curr_revs, curr_inferred = compared_bundle_revisions(current, benchmark_id)
    transitions: dict[str, dict[str, Any]] = {}
    candidates = base_revs.keys() | curr_revs.keys()
    if benchmark_id == "tpchavoc":
        for bundle in (baseline, current):
            coverage = _havoc_coverage(bundle.get("queries") or ())
            if coverage is not None:
                candidates.intersection_update(coverage)
    for query_id in sorted(candidates):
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
    per_result = [_compared_result_revisions(result, benchmark_id) for result in results]
    candidates = {key for revisions in per_result for key in revisions}
    if benchmark_id == "tpchavoc":
        for result in results:
            rows = chain(getattr(result, "query_results", None) or (), getattr(result, "per_query_timings", None) or ())
            coverage = _havoc_coverage(rows)
            if coverage is not None:
                candidates.intersection_update(coverage)
    transitions: dict[str, dict[str, Any]] = {}
    for query_id in sorted(candidates):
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
