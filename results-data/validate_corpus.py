#!/usr/bin/env python3

from __future__ import annotations

import collections
import datetime as _dt
import functools
import importlib.util
import json
import math
import pathlib
import re
import sys
from typing import NamedTuple

COMPANION_SUFFIXES = (".manifest.json", ".plans.json", ".tuning.json", ".applied.json", ".override.json")
LEGACY_MANIFEST_NAME = "submission-manifest.json"

MINIMUM_PLATFORMS_PER_COHORT = 3
TPCDI_BENCHMARK_ID = "tpcdi"
TPCDI_PRIMARY_METRIC = "tpc_di_rps"
DOCUMENTED_SHALLOW_COHORTS = {
    ("clickbench", "0.1"): frozenset({"bigquery", "snowflake"}),
    ("datavault", "0.01"): frozenset({"clickhouse-local^container"}),
    ("datavault", "0.1"): frozenset({"clickhouse-local^container"}),
    ("read_primitives", "0.01"): frozenset({"clickhouse-local^container", "datafusion"}),
    ("read_primitives", "0.1"): frozenset({"clickhouse-local^container", "datafusion"}),
    ("tpcds_obt", "1.0"): frozenset({"datafusion", "duckdb"}),
    ("tpchavoc", "0.01"): frozenset({"datafusion"}),
    ("tpchavoc", "0.1"): frozenset({"datafusion"}),
    ("tpchavoc", "1.0"): frozenset({"datafusion"}),
}
NON_CLEAN_VALIDATION_STATUSES = frozenset(
    {"failed", "interrupted", "timed_out", "partial", "error", "not_run", "not_validated", "uncertain", "unknown"}
)
NON_CLEAN_TRANSLATION_STATUSES = frozenset({"fallback", "failed"})
PHASE_ALIASES = {"standard": "power"}
EXECUTION_RUN_TYPES = frozenset({"measurement", "warmup"})
PASS_STATUSES = frozenset({"SUCCESS", "PASS", "pass", "success"})
KNOWN_LOGICAL_QUERY_COUNTS = {
    "tpch": 22,
    "tpch_skew": 22,
    "tpchavoc": 22,
    "tpcds": 99,
    "ssb": 13,
    "star_schema": 13,
    "clickbench": 43,
}
CANONICAL_TUNING_MODES = frozenset({"tuned", "tuned-fallback", "notuning", "auto", "custom"})
APPLIED_TUNING_STATUSES = frozenset({"applied_unverified", "applied_verified"})
POWER_SCORE_BENCHMARKS = frozenset({"tpch", "tpcds"})
THROUGHPUT_SCORE_BENCHMARKS = frozenset({"tpch", "tpcds"})
THROUGHPUT_PHASE = "throughput"
MINIMUM_THROUGHPUT_STREAMS = 2
THROUGHPUT_STREAM_QUERY_IDS = {
    "tpch": frozenset(str(number) for number in range(1, 23)),
    "tpcds": frozenset(str(number) for number in range(1, 100)),
}
KNOWN_DEFECTIVE_DATA = "known_defective_data"
TPCDS_VARIANT_BASES = ("14", "23", "24", "39")
THROUGHPUT_USABLE_STATUSES = frozenset({"SUCCESS", "PASS"})
UTC = _dt.timezone.utc
DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
EMPTY_EVIDENCE_EXEMPTIONS_PATH = pathlib.Path(__file__).parent / "empty-evidence-exemptions.json"
WILDCARD_QUERY = "*"
VALIDATION_CHECK_STATUSES = frozenset({"PASSED", "FAILED"})
VALIDATION_NOT_RUN = "NOT_RUN"
QUERY_RETURNED_ROWS = "returned rows"
QUERY_EMPTY = "empty in every result"
QUERY_NO_USABLE_RUN = "no successful run with a row count"
VALIDATOR_CHECKED = "query checks recorded"
VALIDATOR_PHASE_ONLY = "phase-level status only"
VALIDATOR_NOT_RUN = "declared not run"
VALIDATOR_ZERO_CHECKS = "zero checks"
VALIDATOR_ALL_ZERO = "all-zero counts"
VALIDATOR_UNAVAILABLE = "no validation evidence"
EXEMPT = "exempt"
QUERY_CATEGORIES = (QUERY_RETURNED_ROWS, QUERY_EMPTY, EXEMPT, QUERY_NO_USABLE_RUN)
VALIDATOR_CATEGORIES = (
    VALIDATOR_CHECKED,
    VALIDATOR_PHASE_ONLY,
    VALIDATOR_NOT_RUN,
    VALIDATOR_ZERO_CHECKS,
    VALIDATOR_ALL_ZERO,
    EXEMPT,
    VALIDATOR_UNAVAILABLE,
)
FLAGGED_VALIDATOR_CATEGORIES = frozenset({VALIDATOR_ZERO_CHECKS, VALIDATOR_ALL_ZERO})
TIMESTAMP_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d+)?(Z|[+-]\d{2}:\d{2})?$")


class NativeLayoutCohortKey(NamedTuple):
    benchmark: str
    scale_phase: str
    layout: str
    sequence: str
    proven: bool


CohortKey = tuple[str, str] | NativeLayoutCohortKey


class EmptyEvidenceExemptions(NamedTuple):
    queries: dict[tuple[str, str], str]
    validators: dict[str, str]


class EmptyEvidenceFindings(NamedTuple):
    result_count: int
    queries: dict[str, dict[str, list[str]]]
    validators: dict[str, dict[str, list[str]]]


class CorpusReadError(Exception):
    pass


class RecencyStats(NamedTuple):
    oldest: _dt.date
    newest: _dt.date
    oldest_age_days: int
    newest_age_days: int
    bundle_count: int


def discover_bundles(bundles_dir: pathlib.Path) -> list[pathlib.Path]:
    return sorted(
        path
        for path in bundles_dir.rglob("*.json")
        if path.name != LEGACY_MANIFEST_NAME and not path.name.endswith(COMPANION_SUFFIXES)
    )


def _load_bundle(bundle: pathlib.Path) -> dict:
    try:
        with open(bundle, encoding="utf-8") as handle:
            return json.load(handle)
    except Exception as exc:
        raise CorpusReadError(f"ERROR reading {bundle}: {exc}") from exc


def _load_repo_module(name: str, relative_path: str):
    module_path = pathlib.Path(__file__).resolve().parents[1] / relative_path
    spec = importlib.util.spec_from_file_location(name, module_path)
    if spec is None or spec.loader is None or not module_path.is_file():
        raise CorpusReadError(f"ERROR cannot load {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


CORPUS_RULE = _load_repo_module("_benchbox_corpus_rule", "benchbox/core/results/corpus_rule.py")
CORPUS_SCORE = _load_repo_module("_benchbox_corpus_score", "benchbox/core/results/corpus_score.py")
COMPARISON_IDENTITY = _load_repo_module("_benchbox_comparison_identity", "benchbox/core/results/comparison_identity.py")


@functools.cache
def _load_bundle_validation():
    try:
        import benchbox.validation.bundle as bundle_validation

        return bundle_validation
    except ImportError:
        pass
    return _load_repo_module("_benchbox_validation_bundle", "benchbox/validation/bundle.py")


def _load_export_anonymized_errors():
    return _load_bundle_validation().export_anonymized_errors


def _require_translator_version(bundle: pathlib.Path, payload: dict) -> None:
    bundle_validation = _load_bundle_validation()
    try:
        bundle_validation.resolve_translator_version(payload, bundle)
    except bundle_validation.TranslatorVersionError as exc:
        raise CorpusReadError(f"ERROR translator version in {bundle}: {exc}") from exc


def unanonymized_bundle_errors(bundles: list[pathlib.Path]) -> list[str]:
    export_anonymized_errors = _load_export_anonymized_errors()
    errors: list[str] = []
    for bundle in bundles:
        try:
            payload = _load_bundle(bundle)
        except CorpusReadError as exc:
            errors.append(f"{bundle}: {exc}")
            continue
        errors.extend(f"{bundle}: {message}" for message in export_anonymized_errors(payload))
    return errors


def _phase_executed(phase: object) -> bool:
    if not isinstance(phase, dict) or not phase:
        return False
    return str(phase.get("status") or "").upper() != "NOT_RUN"


def bundle_phase(payload: dict) -> str:
    benchmark = payload.get("benchmark")
    declared = benchmark.get("test_type") if isinstance(benchmark, dict) else None
    if declared:
        normalized = str(declared).strip().lower()
        return PHASE_ALIASES.get(normalized, normalized) or "unknown"
    phases = payload.get("phases")
    if not isinstance(phases, dict):
        return "unknown"
    if _phase_executed(phases.get("power_test")):
        return "power"
    if _phase_executed(phases.get("throughput_test")):
        return "throughput"
    return "unknown"


def _configured_stream_count(payload: dict) -> int | None:
    for section_name in ("run", "config"):
        stream_count = _mapping(payload.get(section_name)).get("streams")
        if isinstance(stream_count, int) and not isinstance(stream_count, bool):
            return stream_count
        if isinstance(stream_count, float) and stream_count.is_integer():
            return int(stream_count)
    return None


def _throughput_stream_count_mismatch(payload: dict) -> tuple[int, int] | None:
    throughput = _mapping(_mapping(payload.get("phases")).get("throughput_test"))
    if str(throughput.get("status") or "").upper() != "COMPLETED":
        return None
    configured_count = _configured_stream_count(payload)
    stream_results = throughput.get("stream_results")
    if configured_count is None or not isinstance(stream_results, list):
        return None
    if len(stream_results) == configured_count:
        return None
    return configured_count, len(stream_results)


def _stream_id(raw: object) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float) and raw.is_integer():
        return int(raw)
    if isinstance(raw, str) and raw.strip().isascii() and raw.strip().isdigit():
        return int(raw.strip())
    return None


def _logical_query_id(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    upper = text.upper()
    if upper.startswith("QUERY_"):
        text = text[6:]
    elif upper.startswith("QUERY"):
        text = text[5:]
    elif upper.startswith("Q") and len(text) > 1 and (text[1].isdigit() or text[1].islower()):
        text = text[1:]
    text = text.strip()
    if "." in text:
        base, _, extension = text.rpartition(".")
        if extension.isalpha():
            text = base.strip()
    if not text:
        return None
    match = re.fullmatch(r"(\d+)([A-Za-z]+)?", text)
    if match:
        digits, suffix = match.groups()
        return f"{digits}{suffix.lower() if suffix else ''}"
    return text


def _fold_tpcds_variants(observed: set[str]) -> set[str]:
    folded = set(observed)
    for base in TPCDS_VARIANT_BASES:
        folded.discard(base)
        if {f"{base}a", f"{base}b"} <= folded:
            folded.add(base)
    return folded


def _throughput_stream_ids(streams: list) -> list[int] | None:
    stream_ids: list[int] = []
    for entry in streams:
        stream_id = _stream_id(entry.get("stream_id")) if isinstance(entry, dict) else None
        if stream_id is None or entry.get("success") is not True:
            return None
        stream_ids.append(stream_id)
    return stream_ids if sorted(stream_ids) == list(range(1, len(stream_ids) + 1)) else None


def _usable_queries_by_stream(payload: dict) -> dict[int, set[str]] | None:
    rows = payload.get("queries")
    observed: dict[int, set[str]] = {}
    for row in rows if isinstance(rows, list) else []:
        data = _mapping(row)
        status = data.get("status")
        if not isinstance(status, str) or status.upper() not in THROUGHPUT_USABLE_STATUSES:
            continue
        try:
            duration = float(data.get("ms"))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(duration) or duration < 0.0:
            continue
        if str(data.get("run_type") or "measurement").strip().lower() != "measurement":
            continue
        query_id = _logical_query_id(data.get("id"))
        if query_id is None:
            continue
        stream_id = _stream_id(data.get("stream", data.get("stream_id", 0)))
        if stream_id is None:
            return None
        if stream_id != 0:
            observed.setdefault(stream_id, set()).add(query_id)
    return observed


def _throughput_streams_incomplete(payload: dict) -> bool:
    block = _mapping(_mapping(payload.get("phases")).get("throughput_test"))
    if str(block.get("status") or "").upper() != "COMPLETED":
        return False
    streams = block.get("stream_results")
    if not isinstance(streams, list) or not streams:
        return True
    stream_ids = _throughput_stream_ids(streams)
    if stream_ids is None:
        return True
    benchmark = CORPUS_SCORE.tpc_benchmark_id(payload)
    canonical = THROUGHPUT_STREAM_QUERY_IDS.get(benchmark or "")
    if canonical is None:
        return False
    observed = _usable_queries_by_stream(payload)
    if observed is None or len(stream_ids) < MINIMUM_THROUGHPUT_STREAMS:
        return True
    if benchmark == "tpcds":
        observed = {stream_id: _fold_tpcds_variants(ids) for stream_id, ids in observed.items()}
    if not set(observed) <= set(stream_ids):
        return True
    return any(not canonical <= observed.get(stream_id, set()) for stream_id in stream_ids)


def _throughput_streams_succeeded(payload: dict) -> bool:
    block = _mapping(_mapping(payload.get("phases")).get("throughput_test"))
    streams = block.get("stream_results")
    return (
        isinstance(streams, list)
        and bool(streams)
        and all(isinstance(stream, dict) and stream.get("success") is True for stream in streams)
    )


def _stream_count(payload: dict) -> int | None:
    phases = payload.get("phases")
    throughput = phases.get("throughput_test") if isinstance(phases, dict) else None
    streams = throughput.get("stream_results") if isinstance(throughput, dict) else None
    return len(streams) if isinstance(streams, list) and streams else None


def _int_or_none(value: object) -> int | None:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None


def _query_row_failed(query: object) -> bool:
    if not isinstance(query, dict):
        return False
    if str(query.get("run_type") or "measurement").strip().lower() != "measurement":
        return False
    status = query.get("status")
    return status is not None and str(status).upper() not in {"SUCCESS", "SKIPPED"}


def failed_query_count(payload: dict) -> int:
    summary = payload.get("summary")
    if isinstance(summary, dict):
        queries = summary.get("queries")
        if isinstance(queries, dict):
            failed = _int_or_none(queries.get("failed"))
            if failed is not None and failed > 0:
                return failed
            total = _int_or_none(queries.get("total"))
            passed = _int_or_none(queries.get("passed"))
            skipped = _int_or_none(queries.get("skipped")) or 0
            if total is not None and passed is not None and total > passed + skipped:
                return total - passed - skipped
    rows = payload.get("queries")
    if isinstance(rows, list):
        return sum(1 for row in rows if _query_row_failed(row))
    return 0


def _status_text(value: object) -> str | None:
    if isinstance(value, dict):
        value = value.get("status")
    if value is None:
        return None
    return str(value).strip().lower() or None


def _query_validation_failed(payload: dict) -> bool:
    rows = payload.get("queries")
    if not isinstance(rows, list):
        return False
    return any(
        isinstance(row, dict)
        and isinstance(evidence := row.get("row_count_validation"), dict)
        and str(evidence.get("status") or "").strip().upper() == "FAILED"
        for row in rows
    )


def _translation_status(payload: dict) -> str | None:
    execution = payload.get("execution")
    return _status_text(execution.get("translation")) if isinstance(execution, dict) else None


def bundle_validation_status(payload: dict) -> str | None:
    summary = payload.get("summary")
    if summary is not None and not isinstance(summary, dict):
        return None
    recorded = summary.get("validation") if isinstance(summary, dict) else None
    failed = failed_query_count(payload)
    if not isinstance(recorded, (str, dict)):
        return "partial" if failed else None
    status = _status_text(recorded)
    if status in {None, "passed"}:
        if failed:
            return "partial"
        if not _query_validation_failed(payload) and _translation_status(payload) in NON_CLEAN_TRANSLATION_STATUSES:
            return "uncertain"
    return status


def _mapping(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _query_timings(payload: dict) -> list[tuple[str, float, bool, str | None]]:
    rows = payload.get("queries")
    timings = []
    for row in rows if isinstance(rows, list) else []:
        data = _mapping(row)
        run_type = data.get("run_type")
        run_type = None if run_type is None else str(run_type)
        if run_type is not None and run_type not in EXECUTION_RUN_TYPES:
            continue
        raw = data.get("ms")
        if raw is None:
            raw = data.get("execution_time_ms") or 0.0
        try:
            duration = float(raw)
        except (TypeError, ValueError):
            duration = 0.0
        status = "fail" if "status" in data and data["status"] is None else data.get("status", "pass")
        query_id = str(data.get("id") or data.get("query_id", ""))
        timings.append((query_id, duration, status in PASS_STATUSES, run_type))
    return timings


def _display_timings(payload: dict) -> list[tuple[str, float | None, int]]:
    grouped: dict[str, list[tuple[float, bool, str | None]]] = {}
    for query_id, duration, passed, run_type in _query_timings(payload):
        grouped.setdefault(query_id, []).append((duration, passed, run_type))
    result = []
    for query_id, rows in grouped.items():
        passing = [(duration, run_type) for duration, passed, run_type in rows if passed]
        measurement = [duration for duration, run_type in passing if run_type == "measurement"]
        legacy = [duration for duration, run_type in passing if run_type is None]
        candidates = sorted(measurement or legacy)
        if not candidates:
            result.append((query_id, None, 0))
            continue
        middle = len(candidates) // 2
        if len(candidates) % 2:
            median = candidates[middle]
        else:
            median = (candidates[middle - 1] + candidates[middle]) / 2.0
        result.append((query_id, median, len(candidates)))
    return result


def _summary_query_total(payload: dict) -> int:
    try:
        return int(_mapping(_mapping(payload.get("summary")).get("queries")).get("total") or 0)
    except (TypeError, ValueError):
        return 0


def _logical_query_count(payload: dict, display: list[tuple[str, float | None, int]]) -> int:
    best = None
    rows = payload.get("queries")
    for row in rows if isinstance(rows, list) else []:
        skip = _mapping(_mapping(row).get("dataframe_skip_summary"))
        executed = _int_or_none(skip.get("executed_total"))
        skipped = _int_or_none(skip.get("skipped_total"))
        if executed is None or skipped is None:
            continue
        total = executed + skipped
        if total > 0 and (best is None or total > best):
            best = total
    if best is not None:
        return best
    raw = _summary_query_total(payload)
    observed = len({query_id for query_id, _, _ in display if query_id})
    if observed <= 0:
        return raw
    if raw <= observed:
        return raw or observed
    benchmark_id = CORPUS_RULE.normalize_benchmark_id(_mapping(payload.get("benchmark")).get("id"))
    known = KNOWN_LOGICAL_QUERY_COUNTS.get(benchmark_id or "")
    if known and observed <= known and raw % known == 0:
        return known
    if raw % observed == 0 and any(samples > 1 for _, _, samples in display):
        return observed
    return raw


def _valid_timing(value: float | None) -> bool:
    return value is not None and math.isfinite(float(value)) and float(value) > 0


def _timing_exclusion(display: list[tuple[str, float | None, int]], logical: int) -> str | None:
    valid = zero = missing = 0
    for _, value, _ in display:
        if _valid_timing(value):
            valid += 1
        elif value is not None and math.isfinite(float(value)) and float(value) == 0:
            zero += 1
        else:
            missing += 1
    missing += max(logical - len({query_id for query_id, _, _ in display}), 0)
    if valid <= 0:
        if logical <= 0:
            return "no_queries"
        if zero > 0 and missing == 0:
            return "zero_timings_only"
        if missing > 0 and zero == 0:
            return "missing_timings"
        return "no_valid_display_timing"
    if valid < 2:
        return "insufficient_valid_queries"
    if logical > 0 and valid * 2 < logical:
        return "insufficient_query_coverage"
    return None


def _tuning_mode(payload: dict) -> str | None:
    for section in ("config", "execution"):
        mode = _mapping(payload.get(section)).get("tuning_mode")
        if mode and str(mode) in CANONICAL_TUNING_MODES:
            return str(mode)
    return None


def _tuning_applied(payload: dict) -> bool:
    if _tuning_mode(payload) != "custom":
        return True
    status = _mapping(_mapping(payload.get("platform")).get("tuning")).get("validation_status")
    return bool(status) and str(status) in APPLIED_TUNING_STATUSES


def _power_score(payload: dict) -> float | None:
    return CORPUS_SCORE.power_at_size(payload)


def _throughput_phase_clean(payload: dict) -> bool:
    block = _mapping(_mapping(payload.get("phases")).get("throughput_test"))
    if str(block.get("status") or "").upper() != "COMPLETED":
        return False
    streams = block.get("stream_results")
    if not isinstance(streams, list) or not streams:
        return False
    if _throughput_stream_count_mismatch(payload) is not None:
        return False
    if _throughput_streams_incomplete(payload):
        return False
    if not _throughput_streams_succeeded(payload):
        return False
    return not block.get("errors") and not block.get("outstanding_work")


def _throughput_score(payload: dict) -> float | None:
    if COMPARISON_IDENTITY.data_layout(payload) is not None:
        clean = _load_bundle_validation().native_throughput_clean(payload)
    else:
        clean = _throughput_phase_clean(payload)
    if not clean:
        return None
    return CORPUS_SCORE.throughput_at_size(payload)


COMBINED_PHASE = "combined"
COMBINED_QPH_METRICS = {"tpch": "qphh_at_size", "tpcds": "qphds_at_size"}


def _combined_score(payload: dict) -> float | None:
    if _combined_evidence_defects(payload):
        return None
    return CORPUS_SCORE.combined_score(payload)


def _combined_evidence_defects(payload: dict) -> list[str]:
    return _load_bundle_validation().combined_evidence_defects(payload)


def _tpcdi_rps(payload: dict) -> float | None:
    value = _mapping(_mapping(payload.get("summary")).get("tpc_metrics")).get(TPCDI_PRIMARY_METRIC)
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _primary_metric_value(payload: dict, display: list[tuple[str, float | None, int]]) -> float | None:
    benchmark_id = CORPUS_SCORE.tpc_benchmark_id(payload)
    if CORPUS_RULE.normalize_benchmark_id(_mapping(payload.get("benchmark")).get("id")) == TPCDI_BENCHMARK_ID:
        return _tpcdi_rps(payload)
    phase = bundle_phase(payload)
    if phase == COMBINED_PHASE and benchmark_id in COMBINED_QPH_METRICS:
        return _combined_score(payload)
    if phase == THROUGHPUT_PHASE and benchmark_id in THROUGHPUT_SCORE_BENCHMARKS:
        return _throughput_score(payload)
    if benchmark_id in POWER_SCORE_BENCHMARKS:
        return _power_score(payload)
    values = [value for _, value, _ in display if value is not None and value > 0]
    return math.exp(math.fsum(math.log(item) for item in values) / len(values)) if values else None


def _primary_metric_reason(payload: dict, display: list[tuple[str, float | None, int]]) -> str | None:
    value = _primary_metric_value(payload, display)
    if value is None:
        return "missing_primary_metric"
    if not math.isfinite(float(value)) or float(value) <= 0:
        return "non_positive_primary_metric"
    return None


def sidecar_known_defects(bundle: pathlib.Path) -> list[str]:
    manifest_path = bundle.parent / f"{bundle.stem}.manifest.json"
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(payload, dict):
        return []
    recorded = payload.get("known_defects")
    if not isinstance(recorded, list):
        return []
    return [item for item in recorded if isinstance(item, str) and item]


def rule_outcome(payload: dict, bundle: pathlib.Path | None = None):
    known_defects = sidecar_known_defects(bundle) if bundle is not None else []
    return CORPUS_RULE.derive_outcome(
        CORPUS_RULE.facts_from_result(
            payload,
            known_defects=known_defects,
        )
    )


def _stream_reason(payload: dict) -> str | None:
    if _throughput_stream_count_mismatch(payload) is not None:
        return "stream_count_mismatch"
    if _throughput_streams_succeeded(payload) and _throughput_streams_incomplete(payload):
        return "incomplete_throughput_streams"
    return None


def _metric_reason(value: float | None) -> str | None:
    if value is None:
        return "missing_primary_metric"
    if not math.isfinite(float(value)) or float(value) <= 0:
        return "non_positive_primary_metric"
    return None


def _lane_reason(payload: dict, display: list[tuple[str, float | None, int]], lane: str) -> str | None:
    benchmark_id = CORPUS_SCORE.tpc_benchmark_id(payload)
    if lane == CORPUS_RULE.LANE_COMBINED:
        defects = _combined_evidence_defects(payload)
        return defects[0] if defects else _metric_reason(_combined_score(payload))
    if lane == CORPUS_RULE.LANE_THROUGHPUT and benchmark_id in THROUGHPUT_SCORE_BENCHMARKS:
        if COMPARISON_IDENTITY.data_layout(payload) is not None:
            return _metric_reason(_throughput_score(payload))
        return _stream_reason(payload) or _metric_reason(_throughput_score(payload))
    if lane in (CORPUS_RULE.LANE_POWER_ONLY, CORPUS_RULE.LANE_SUBSCALE) and benchmark_id in POWER_SCORE_BENCHMARKS:
        return _metric_reason(_power_score(payload))
    return _primary_metric_reason(payload, display)


def lane_reasons(payload: dict, bundle: pathlib.Path | None = None) -> dict[str, str | None]:
    display = _display_timings(payload)
    return {lane: _lane_reason(payload, display, lane) for lane in rule_outcome(payload, bundle).lanes}


def bundle_lanes(payload: dict, bundle: pathlib.Path | None = None) -> tuple[str, ...]:
    if COMPARISON_IDENTITY.native_input_format_unrecorded(payload):
        return ()
    if bundle is not None and sidecar_known_defects(bundle):
        return ()
    if admission_reason(payload, bundle) is not None:
        return ()
    return tuple(lane for lane, reason in lane_reasons(payload, bundle).items() if reason is None)


def admission_reason(payload: dict, bundle: pathlib.Path | None = None) -> str | None:
    if CORPUS_RULE.facts_from_result(payload).public_validation_refused:
        return "validation_not_clean"
    if failed_query_count(payload):
        return "failed_queries"
    if bundle_validation_status(payload) in NON_CLEAN_VALIDATION_STATUSES:
        return "validation_not_clean"
    if not _tuning_applied(payload):
        return "tuning_not_applied"
    platform_section = payload.get("platform")
    if isinstance(platform_section, dict):
        gateway = platform_section.get("gateway")
        if isinstance(gateway, dict) and gateway.get("routed"):
            return "gateway_routed"
    display = _display_timings(payload)
    timing = _timing_exclusion(display, _logical_query_count(payload, display))
    if timing is not None:
        return timing
    outcome = rule_outcome(payload, bundle)
    if outcome.lanes:
        reasons = [_lane_reason(payload, display, lane) for lane in outcome.lanes]
        if all(reason is not None for reason in reasons):
            return reasons[0]
        return None
    if not outcome.maintainer_admission:
        return outcome.held_reason or f"not_admitted_{outcome.class_name}"
    return None


def exclusion_reason(payload: dict, bundle: pathlib.Path | None = None) -> str | None:
    if bundle is not None and sidecar_known_defects(bundle):
        return KNOWN_DEFECTIVE_DATA
    if COMPARISON_IDENTITY.native_input_format_unrecorded(payload):
        return COMPARISON_IDENTITY.DATA_GENERATION_FORMAT_UNRECORDED
    reason = admission_reason(payload, bundle)
    outcome = rule_outcome(payload, bundle)
    if not outcome.lanes and (reason is None or reason == outcome.held_reason):
        metric_reason = _primary_metric_reason(payload, _display_timings(payload))
        if metric_reason is not None:
            return metric_reason
    if reason is not None:
        return reason
    if outcome.lanes:
        return None
    return outcome.held_reason or f"not_ranked_{outcome.class_name}"


def bundle_rankable(payload: dict, bundle: pathlib.Path | None = None) -> bool:
    return exclusion_reason(payload, bundle) is None


def cohort_phase_suffix(payload: dict) -> str:
    phase = bundle_phase(payload)
    if phase == "power":
        return ""
    streams = _stream_count(payload) if phase == "throughput" else None
    return f"#{phase}" if streams is None else f"#{phase}#{streams}streams"


def _cohort_key(payload: dict) -> CohortKey:
    try:
        benchmark_id = payload["benchmark"]["id"]
        scale_factor = str(payload["benchmark"].get("scale_factor", ""))
        if CORPUS_RULE.normalize_benchmark_id(benchmark_id) == TPCDI_BENCHMARK_ID:
            benchmark_id = TPCDI_BENCHMARK_ID
            scale_factor = str(float(scale_factor))
    except Exception as exc:
        raise CorpusReadError(f"ERROR missing cohort fields: {exc}") from exc
    return (benchmark_id, f"{scale_factor}{cohort_phase_suffix(payload)}")


_VARIANT_PLATFORM_SUFFIX_RE = re.compile(r"[-_]trust[-_](?:ci|community|local|unknown)", re.IGNORECASE)


def _variant_aware_identity(payload: dict, platform_name: str, bundle: pathlib.Path | None = None) -> str:
    try:
        from benchbox.core.results.execution_variant import published_variant_id
    except ModuleNotFoundError as exc:
        raise CorpusReadError(
            "execution-variant identity needs the full benchbox package (not mirrored to published-results); "
            f"run this gate from develop: {exc}"
        ) from exc

    base = _VARIANT_PLATFORM_SUFFIX_RE.sub("", platform_name).strip().lower().replace(" ", "-")
    return published_variant_id(payload, base, bundle)


def _comparison_identity(bundle: pathlib.Path, payload: dict):
    try:
        variant = _variant_aware_identity(payload, str(payload["platform"]["name"]), bundle)
        return COMPARISON_IDENTITY.comparison_identity(payload, variant)
    except Exception as exc:
        raise CorpusReadError(f"ERROR reading platform identity from {bundle}: {exc}") from exc


def parse_run_date(payload: dict, *, bundle: pathlib.Path | None = None) -> _dt.date:
    label = f" in {bundle}" if bundle is not None else ""
    try:
        timestamp = payload["run"]["timestamp"]
    except Exception as exc:
        raise CorpusReadError(f"ERROR missing run.timestamp{label}: {exc}") from exc
    if not isinstance(timestamp, str):
        raise CorpusReadError(f"ERROR unparseable run.timestamp{label}: {timestamp!r}")

    if DATE_RE.fullmatch(timestamp):
        try:
            return _dt.date.fromisoformat(timestamp)
        except ValueError as exc:
            raise CorpusReadError(f"ERROR unparseable run.timestamp{label}: {timestamp!r}") from exc

    if not TIMESTAMP_RE.fullmatch(timestamp):
        raise CorpusReadError(f"ERROR unparseable run.timestamp{label}: {timestamp!r}")
    try:
        parsed = _dt.datetime.fromisoformat(f"{timestamp[:-1]}+00:00" if timestamp.endswith("Z") else timestamp)
    except ValueError as exc:
        raise CorpusReadError(f"ERROR unparseable run.timestamp{label}: {timestamp!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).date()


def utc_today() -> _dt.date:
    return _dt.datetime.now(UTC).date()


def age_days(run_date: _dt.date, *, as_of: _dt.date | None = None) -> int:
    as_of = as_of or utc_today()
    return (as_of - run_date).days


def _stats_from_dates(dates: list[_dt.date], *, as_of: _dt.date) -> RecencyStats:
    oldest = min(dates)
    newest = max(dates)
    return RecencyStats(
        oldest=oldest,
        newest=newest,
        oldest_age_days=age_days(oldest, as_of=as_of),
        newest_age_days=age_days(newest, as_of=as_of),
        bundle_count=len(dates),
    )


def _declares_execution_class(payload: dict, bundle: pathlib.Path) -> bool:
    environment = _mapping(payload.get("environment"))
    if "execution_class" in environment or "execution_class" in _mapping(environment.get("client_host")):
        return True
    try:
        sidecar = json.loads((bundle.parent / f"{bundle.stem}.manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(sidecar, dict) and "execution_class" in sidecar


def lane_cohort_key(payload: dict, lane: str) -> CohortKey:
    layout = COMPARISON_IDENTITY.data_layout(payload)
    benchmark_id, scale = _cohort_key(payload)
    scale = scale.split("#", 1)[0]
    if lane == CORPUS_RULE.LANE_COMBINED:
        scale = f"{scale}#{COMBINED_PHASE}"
    elif lane == CORPUS_RULE.LANE_THROUGHPUT:
        streams = (
            CORPUS_RULE.throughput_stream_count(payload, CORPUS_SCORE.reported_run(payload))
            if layout is not None
            else _stream_count(payload)
        )
        scale += f"#{THROUGHPUT_PHASE}" + ("" if streams is None else f"#{streams}streams")
    elif lane == CORPUS_RULE.LANE_OWN:
        _, scale = _cohort_key(payload)
    if layout is None:
        return benchmark_id, scale
    benchmark_id = COMPARISON_IDENTITY.native_parquet_benchmark(benchmark_id)
    number, separator, phase = scale.partition("#")
    scale = f"{float(number)}{separator}{phase}"
    sequence = (
        "spec-sequence" if _mapping(payload.get("benchmark")).get("power_stream_policy") == "spec-sequence" else ""
    )
    return NativeLayoutCohortKey(benchmark_id, scale, layout.selector, sequence, layout.proven)


def cohort_platforms(bundles: list[pathlib.Path]) -> dict[CohortKey, set[str]]:
    cohorts: collections.defaultdict[CohortKey, set[str]] = collections.defaultdict(set)
    for bundle in bundles:
        payload = _load_bundle(bundle)
        mismatch = _throughput_stream_count_mismatch(payload) if bundle_phase(payload) == THROUGHPUT_PHASE else None
        if mismatch is not None:
            configured_count, recorded_count = mismatch
            raise CorpusReadError(
                f"ERROR throughput stream count mismatch in {bundle}: configured={configured_count}, "
                f"stream_results={recorded_count}"
            )
        _require_translator_version(bundle, payload)
        if _declares_execution_class(payload, bundle):
            _comparison_identity(bundle, payload)
        if COMPARISON_IDENTITY.native_input_format_unrecorded(payload):
            continue
        lanes = bundle_lanes(payload, bundle)
        if not lanes:
            cohorts[lane_cohort_key(payload, CORPUS_RULE.LANE_OWN)]
            continue
        identity = _comparison_identity(bundle, payload).cohort_key
        for lane in lanes:
            key = lane_cohort_key(payload, lane)
            setting = (
                COMPARISON_IDENTITY.native_layout_setting(identity, _tuning_mode(payload))
                if isinstance(key, NativeLayoutCohortKey)
                else identity
            )
            cohorts[key].add(setting)
    return dict(cohorts)


def native_reference_cohorts(cohorts: dict[CohortKey, set[str]]) -> dict[CohortKey, set[str]]:
    return {
        key: settings
        for key, settings in cohorts.items()
        if isinstance(key, NativeLayoutCohortKey)
        and settings
        and (not key.proven or len(settings) < COMPARISON_IDENTITY.MINIMUM_NATIVE_LAYOUT_SETTINGS)
    }


def cohort_recency(
    bundles: list[pathlib.Path],
    *,
    as_of: _dt.date | None = None,
) -> tuple[RecencyStats | None, dict[CohortKey, RecencyStats], list[str]]:
    as_of = as_of or utc_today()
    by_cohort: collections.defaultdict[CohortKey, list[_dt.date]] = collections.defaultdict(list)
    all_dates: list[_dt.date] = []
    warnings: list[str] = []
    for bundle in bundles:
        payload = _load_bundle(bundle)
        try:
            run_date = parse_run_date(payload, bundle=bundle)
        except CorpusReadError as exc:
            warnings.append(str(exc).replace("ERROR", "WARN", 1))
            continue
        key = _cohort_key(payload)
        by_cohort[key].append(run_date)
        all_dates.append(run_date)
    per_cohort = {key: _stats_from_dates(dates, as_of=as_of) for key, dates in by_cohort.items()}
    overall = _stats_from_dates(all_dates, as_of=as_of) if all_dates else None
    return overall, per_cohort, warnings


def format_recency_report(
    overall: RecencyStats | None,
    per_cohort: dict[CohortKey, RecencyStats],
    *,
    as_of: _dt.date,
) -> str:
    lines = [
        "Recency (from run.timestamp; informational only — age does not fail "
        "the depth gate and does not affect ranking eligibility):",
        f"  as_of={as_of.isoformat()}",
    ]
    if overall is None:
        lines.append("  Overall: no parseable run timestamps")
        return "\n".join(lines)
    lines.append(
        "  Overall: "
        f"oldest={overall.oldest.isoformat()} ({overall.oldest_age_days} days), "
        f"newest={overall.newest.isoformat()} ({overall.newest_age_days} days), "
        f"{overall.bundle_count} bundles"
    )
    lines.append("  Cohorts:")
    for key, stats in sorted(per_cohort.items()):
        lines.append(
            f"    {key[0]} SF={key[1]}: "
            f"oldest={stats.oldest.isoformat()} ({stats.oldest_age_days} days), "
            f"newest={stats.newest.isoformat()} ({stats.newest_age_days} days), "
            f"{stats.bundle_count} bundles"
        )
    return "\n".join(lines)


def shallow_cohorts(cohorts: dict[CohortKey, set[str]]) -> dict[CohortKey, set[str]]:
    return {key: platforms for key, platforms in cohorts.items() if 0 < len(platforms) < MINIMUM_PLATFORMS_PER_COHORT}


def documented_shallow_cohorts(
    bundles: list[pathlib.Path], cohorts: dict[CohortKey, set[str]]
) -> dict[CohortKey, set[str]]:
    shallow = shallow_cohorts(cohorts)
    documented: dict[CohortKey, set[str]] = {
        key: platforms for key, platforms in shallow.items() if key[0] == TPCDI_BENCHMARK_ID
    }
    for bundle in bundles:
        if not sidecar_known_defects(bundle):
            continue
        key = _cohort_key(_load_bundle(bundle))
        if key in shallow and DOCUMENTED_SHALLOW_COHORTS.get(key) == shallow[key]:
            documented[key] = shallow[key]
    return documented


def unranked_cohorts(cohorts: dict[CohortKey, set[str]]) -> list[CohortKey]:
    return sorted(key for key, platforms in cohorts.items() if not platforms)


def _exemption_entries(path: pathlib.Path, raw: object, section: str, *keys: str) -> list[tuple[str, ...]]:
    entries = _mapping(raw).get(section)
    if not isinstance(entries, list):
        raise CorpusReadError(f"ERROR reading {path}: {section} must be a list")
    fields = (*keys, "reason")
    parsed = []
    for entry in entries:
        values = tuple(_mapping(entry).get(field) for field in fields)
        if not all(isinstance(value, str) and value.strip() for value in values):
            raise CorpusReadError(f"ERROR reading {path}: every {section} entry needs {', '.join(fields)}")
        parsed.append(values)
    return parsed


def load_empty_evidence_exemptions(path: pathlib.Path | None = None) -> EmptyEvidenceExemptions:
    path = path or EMPTY_EVIDENCE_EXEMPTIONS_PATH
    raw = _load_bundle(path)
    queries = {
        (benchmark, query): reason
        for benchmark, query, reason in _exemption_entries(path, raw, "queries", "benchmark", "query")
    }
    validators = dict(_exemption_entries(path, raw, "validators", "result"))
    return EmptyEvidenceExemptions(queries, validators)


def _benchmark_id(payload: dict) -> str:
    benchmark = payload.get("benchmark")
    raw = benchmark.get("id") if isinstance(benchmark, dict) else benchmark
    return str(raw) if raw else "unknown"


def _validator_category(payload: dict) -> str:
    rows = payload.get("queries")
    evidence = [
        _mapping(row["row_count_validation"])
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, dict) and "row_count_validation" in row
    ]
    checks = [item for item in evidence if str(item.get("status")).upper() in VALIDATION_CHECK_STATUSES]
    phase_status = _mapping(_mapping(payload.get("phases")).get("validation")).get("status")
    if checks:
        counts = [_int_or_none(item.get(field)) for item in checks for field in ("expected", "actual")]
        recorded = [count for count in counts if count is not None]
        return VALIDATOR_ALL_ZERO if recorded and not any(recorded) else VALIDATOR_CHECKED
    if str(phase_status).upper() == VALIDATION_NOT_RUN:
        return VALIDATOR_NOT_RUN
    if evidence:
        return VALIDATOR_ZERO_CHECKS
    return VALIDATOR_PHASE_ONLY if phase_status else VALIDATOR_UNAVAILABLE


def _query_has_rows(payload: dict) -> dict[str, bool | None]:
    has_rows: dict[str, bool | None] = {}
    rows = payload.get("queries")
    for row in rows if isinstance(rows, list) else []:
        data = _mapping(row)
        query_id = str(data.get("id") or data.get("query_id") or "")
        if not query_id:
            continue
        has_rows.setdefault(query_id, None)
        run_type = data.get("run_type")
        if run_type is not None and str(run_type) not in EXECUTION_RUN_TYPES:
            continue
        count = _int_or_none(data.get("rows"))
        if count is None or data.get("status") not in PASS_STATUSES:
            continue
        has_rows[query_id] = bool(has_rows[query_id]) or count != 0
    return has_rows


def _merge_has_rows(current: bool | None, new: bool | None) -> bool | None:
    if current is None:
        return new
    if new is None:
        return current
    return current or new


def _query_category(has_rows: bool | None, exempt: bool) -> str:
    if has_rows is None:
        return QUERY_NO_USABLE_RUN
    if has_rows:
        return QUERY_RETURNED_ROWS
    return EXEMPT if exempt else QUERY_EMPTY


def _categorized() -> dict[str, dict[str, list[str]]]:
    return collections.defaultdict(lambda: collections.defaultdict(list))


def empty_evidence_findings(bundles: list[pathlib.Path], exemptions: EmptyEvidenceExemptions) -> EmptyEvidenceFindings:
    query_has_rows: dict[tuple[str, str], bool | None] = {}
    validators = _categorized()
    for bundle in bundles:
        payload = _load_bundle(bundle)
        benchmark = _benchmark_id(payload)
        for query_id, has_rows in _query_has_rows(payload).items():
            key = (benchmark, query_id)
            query_has_rows[key] = _merge_has_rows(query_has_rows.get(key), has_rows)
        category = _validator_category(payload)
        if category in FLAGGED_VALIDATOR_CATEGORIES and bundle.name in exemptions.validators:
            validators[EXEMPT][benchmark].append(f"{bundle.name}: {category}")
        else:
            validators[category][benchmark].append(bundle.name)
    queries = _categorized()
    for (benchmark, query_id), has_rows in sorted(query_has_rows.items()):
        exempt = (benchmark, query_id) in exemptions.queries or (benchmark, WILDCARD_QUERY) in exemptions.queries
        queries[_query_category(has_rows, exempt)][benchmark].append(query_id)
    return EmptyEvidenceFindings(
        len(bundles),
        {category: dict(items) for category, items in queries.items()},
        {category: dict(items) for category, items in validators.items()},
    )


def _total(findings: dict[str, list[str]]) -> int:
    return sum(len(items) for items in findings.values())


def _category_summary(categorized: dict[str, dict[str, list[str]]], categories: tuple[str, ...]) -> str:
    return ", ".join(f"{category} {_total(categorized.get(category, {}))}" for category in categories)


def _category_listing(categorized: dict[str, dict[str, list[str]]], category: str) -> list[str]:
    findings = categorized.get(category, {})
    if not findings:
        return []
    return [
        f"    {category}: {_total(findings)}",
        *(f"      {benchmark} ({len(items)}): {', '.join(items)}" for benchmark, items in sorted(findings.items())),
    ]


def format_empty_evidence_report(findings: EmptyEvidenceFindings) -> str:
    query_pairs = sum(_total(items) for items in findings.queries.values())
    return "\n".join(
        [
            f"EMPTY EVIDENCE (warn-only; never changes the exit status) over {findings.result_count} results:",
            f"  Queries ({query_pairs} benchmark/query pairs): {_category_summary(findings.queries, QUERY_CATEGORIES)}",
            *_category_listing(findings.queries, QUERY_EMPTY),
            *_category_listing(findings.queries, EXEMPT),
            f"  Validation evidence ({findings.result_count} results): "
            f"{_category_summary(findings.validators, VALIDATOR_CATEGORIES)}",
            *_category_listing(findings.validators, VALIDATOR_ZERO_CHECKS),
            *_category_listing(findings.validators, VALIDATOR_ALL_ZERO),
            *_category_listing(findings.validators, EXEMPT),
            f"  Exemption reasons: {EMPTY_EVIDENCE_EXEMPTIONS_PATH.name}",
        ]
    )


def main(bundles_dir: pathlib.Path | None = None, *, as_of: _dt.date | None = None) -> int:
    bundles_dir = bundles_dir or pathlib.Path(__file__).parent / "bundles"
    as_of = as_of or utc_today()
    bundles = discover_bundles(bundles_dir)
    print(f"Found {len(bundles)} bundles")

    try:
        unanonymized = unanonymized_bundle_errors(bundles)
    except CorpusReadError as exc:
        print(exc)
        return 1
    if unanonymized:
        print(f"ERROR: {len(unanonymized)} anonymization finding(s); unanonymized bundles cannot merge:")
        for message in unanonymized:
            print(f"  {message}")
        return 1

    try:
        cohorts = cohort_platforms(bundles)
    except CorpusReadError as exc:
        print(exc)
        return 1

    references = native_reference_cohorts(cohorts)

    print("\nCohorts:")
    for key, platforms in sorted(cohorts.items()):
        if not platforms:
            status = "UNRANKED (no rankable bundles; no ranking published)"
        elif key in references:
            status = "REFERENCE ONLY"
        elif len(platforms) >= MINIMUM_PLATFORMS_PER_COHORT:
            status = "OK"
        else:
            status = "WARN (<3 identities)"
        suffix = (
            f" layout={key.layout} sequence={key.sequence or 'warm'}" if isinstance(key, NativeLayoutCohortKey) else ""
        )
        print(f"  {key[0]} SF={key[1]}{suffix}: {len(platforms)} identities ({sorted(platforms)}) [{status}]")

    try:
        overall, per_cohort, recency_warnings = cohort_recency(bundles, as_of=as_of)
    except CorpusReadError as exc:
        print(f"WARN recency skipped: {exc}")
        overall, per_cohort, recency_warnings = None, {}, []
    for warning in recency_warnings:
        print(warning)

    print()
    print(format_recency_report(overall, per_cohort, as_of=as_of))

    try:
        print()
        print(format_empty_evidence_report(empty_evidence_findings(bundles, load_empty_evidence_exemptions())))
    except CorpusReadError as exc:
        print(f"WARN empty-evidence report skipped: {exc}")

    low = shallow_cohorts(cohorts)
    low = {key: platforms for key, platforms in low.items() if key not in references}
    documented_low = documented_shallow_cohorts(bundles, cohorts)
    unexpected = {key: platforms for key, platforms in low.items() if documented_low.get(key) != platforms}
    if unexpected:
        print(
            f"\nWARN: {len(unexpected)} cohort(s) have <3 comparison identities: "
            f"{ {k: len(v) for k, v in unexpected.items()} }"
        )
        return 1
    if low:
        print(f"\nDOCUMENTED SHALLOW: {len(low)} cohort(s) below the floor (known-defective exclusions or TPC-DI):")
        for key, platforms in sorted(low.items()):
            print(f"  {key[0]} SF={key[1]}: {sorted(platforms)}")
    if references:
        print("\nREFERENCE ONLY: native Parquet ranking requires complete provenance and three comparable settings.")

    unranked = unranked_cohorts(cohorts)
    if unranked:
        print(f"\nUNRANKED: {len(unranked)} cohort(s) have no rankable bundle and publish no ranking: {unranked}")
    ranked = len(cohorts) - len(unranked) - len(references)
    if low:
        print(
            f"\n{ranked - len(low)} ranked cohort(s) meet the >={MINIMUM_PLATFORMS_PER_COHORT}-identity "
            f"depth criterion; {len(low)} documented shallow cohort(s) listed above."
        )
    else:
        print(f"\nAll {ranked} ranked cohort(s) meet the >={MINIMUM_PLATFORMS_PER_COHORT}-identity depth criterion.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
