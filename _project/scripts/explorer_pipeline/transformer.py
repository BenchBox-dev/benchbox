from __future__ import annotations

import copy
import dataclasses
import datetime as _dt
import hashlib
import json
import logging
import math
import re
from collections import Counter
from collections.abc import Mapping
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, cast

from _project.scripts.explorer_pipeline import corpus_outcome
from _project.scripts.explorer_pipeline.models import (
    COMBINED_PHASE,
    KNOWN_DEFECT_RANKING_EXCLUSION,
    THROUGHPUT_PHASE,
    BasisAvailability,
    BundleContainerBlock,
    BundleDocument,
    BundleLogicalProfile,
    BundlePlatformRuntime,
    BundleTuningBlock,
    CorpusLaneScore,
    DetailResult,
    ExplorerEnvironment,
    ManifestEntry,
    PercentileStats,
    QueryDisplayTiming,
    QueryTiming,
    TimingEligibility,
    _platform_id,
    canonical_benchmark_slug,
    canonical_phase,
    get_ranking_config,
    primary_metric_value,
    ranking_exclusion_reason,
    timing_eligibility,
    variant_label,
)
from benchbox.core.benchmark_registry import get_benchmark_support_status
from benchbox.core.cost.estimate_gate import judge_runtime_estimate, recorded_cluster_inputs
from benchbox.core.cost.models import CostScope, CostStatus, DeploymentMetadata, NormalizedCost
from benchbox.core.cost.pricing import (
    PRICING_VERSION,
    resolve_databricks_dbu_price,
    resolve_databricks_warehouse_dbu_per_hour,
    resolve_snowflake_credit_price,
    resolve_snowflake_warehouse_credits_per_hour,
)
from benchbox.core.results import corpus_rule, corpus_score
from benchbox.core.results.anonymization import AnonymizationManager, find_public_path_leaks
from benchbox.core.results.canonical_json import canonical_companion_bytes
from benchbox.core.results.execution_variant import (
    published_variant_id,
    read_execution_environment,
    read_requested_variant,
)
from benchbox.core.results.hardware_class import CLASS_MANAGED, classify_hardware
from benchbox.core.results.release_history import resolve_benchbox_version
from benchbox.core.results.resource_settings import resource_settings
from benchbox.core.results.schema_policy import EXPLORER_INPUT_SCHEMA_POLICY, result_schema_version_value
from benchbox.core.results.status import bundle_failed_query_count, bundle_non_clean_reason, normalize_validation_status
from benchbox.core.tuning.modes import is_canonical_mode
from benchbox.validation.bundle import (
    APPLIED_COMPANION_MAX_BYTES,
    APPLIED_RECEIPT_MAX_ENTRIES,
    COMPANION_SUFFIXES,
    OVERRIDE_SUFFIX,
    TRANSLATOR_VERSION_NOT_APPLICABLE,
    accepted_override_rules,
    combined_evidence_defects,
    manifest_cpu_attestation,
    manifest_known_defect_reason,
    resolve_translator_version,
    throughput_stream_defects,
    unanonymized_plans_findings,
)

logger = logging.getLogger(__name__)

_UTC = _dt.timezone.utc
_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_TIMESTAMP_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d+)?(Z|[+-]\d{2}:\d{2})?$")


CLOSED_CPU_FAMILIES: frozenset[str] = frozenset(
    {
        "apple_silicon",
        "graviton",
        "intel_xeon",
        "intel_core",
        "amd_epyc",
        "amd_ryzen",
        "ampere_altra",
        "arm_neoverse",
        "unknown",
    }
)

_CPU_FAMILY_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bapple\s+(?:m\d|a\d)", re.IGNORECASE), "apple_silicon"),
    (re.compile(r"\bgraviton", re.IGNORECASE), "graviton"),
    (re.compile(r"\bxeon\b", re.IGNORECASE), "intel_xeon"),
    (re.compile(r"\b(?:intel.*core|core\(tm\))\b", re.IGNORECASE), "intel_core"),
    (re.compile(r"\bepyc\b", re.IGNORECASE), "amd_epyc"),
    (re.compile(r"\b(?:ryzen|threadripper)\b", re.IGNORECASE), "amd_ryzen"),
    (re.compile(r"\b(?:ampere|altra)\b", re.IGNORECASE), "ampere_altra"),
    (re.compile(r"\bneoverse\b", re.IGNORECASE), "arm_neoverse"),
)


def normalize_cpu_family(raw_model: str | None) -> str | None:
    if raw_model is None:
        return None
    cleaned = raw_model.strip()
    if not cleaned:
        return None
    for pattern, family in _CPU_FAMILY_PATTERNS:
        if pattern.search(cleaned):
            return family
    return "unknown"


class CompanionPrivacyError(Exception):
    pass


def _companion_path(bundle_path: Path, suffix: str) -> Path:
    return bundle_path.with_name(f"{bundle_path.stem}{suffix}")


def _redact_applied_dropped(payload: dict[str, Any], key: str = "dropped") -> None:
    dropped = payload.get(key)
    if dropped:
        count = len(dropped) if isinstance(dropped, list) else 1
        payload[key] = [{"redacted": True} for _ in range(count)]


def _sanitize_applied_drift_check(drift_check: Any) -> None:
    if not isinstance(drift_check, dict):
        return
    removed = False
    for key in ("errors", "warnings", "configuration_mismatches", "missing_tables", "extra_tables"):
        if key in drift_check:
            drift_check.pop(key, None)
            removed = True
    if removed:
        drift_check["drift_redacted"] = True


_REDACTED_APPLIED_SHAPE: dict[str, Any] = {"redacted": True, "reason": "unexpected_shape"}


def _sanitize_applied_entry(entry: dict[str, Any]) -> None:
    for key in ("statement", "diff", "detail", "evidence", "table", "name", "expected_columns", "observed_columns"):
        entry.pop(key, None)
    if "reason" in entry:
        entry.pop("reason", None)
        entry["reason_redacted"] = True
    entry["statement_redacted"] = True


def _sanitize_applied_observed(observed: dict[str, Any]) -> None:
    for key in ("table", "name", "columns", "evidence"):
        observed.pop(key, None)
    observed["redacted"] = True


def _sanitized_applied_container(value: Any, sanitize_item: Any) -> Any:
    if value is None:
        return None
    if not isinstance(value, list):
        return dict(_REDACTED_APPLIED_SHAPE)
    sanitized: list[Any] = []
    for item in value:
        if not isinstance(item, dict):
            sanitized.append(dict(_REDACTED_APPLIED_SHAPE))
            continue
        sanitize_item(item)
        sanitized.append(item)
    return sanitized


def _sanitize_applied_receipt(receipt: Any) -> Any:
    if receipt is None:
        return None
    if not isinstance(receipt, dict):
        return dict(_REDACTED_APPLIED_SHAPE)
    if "error" in receipt:
        receipt.pop("error", None)
        receipt["error_redacted"] = True
    if "entries" in receipt:
        receipt["entries"] = _sanitized_applied_container(receipt["entries"], _sanitize_applied_entry)
    if "observed" in receipt:
        receipt["observed"] = _sanitized_applied_container(receipt["observed"], _sanitize_applied_observed)
    _redact_applied_dropped(receipt)
    return receipt


def _sanitize_applied_companion(payload: dict[str, Any]) -> dict[str, Any]:
    sanitized = copy.deepcopy(payload)
    statements = sanitized.get("statements")
    if isinstance(statements, list):
        for entry in statements:
            if not isinstance(entry, dict):
                continue
            entry.pop("statement", None)
            entry.pop("error", None)
            entry.pop("table", None)
            entry["statement_redacted"] = True
    _redact_applied_dropped(sanitized)
    _sanitize_applied_drift_check(sanitized.get("drift_check"))
    if "receipt" in sanitized:
        sanitized["receipt"] = _sanitize_applied_receipt(sanitized["receipt"])
    return sanitized


def _load_companion_payload(bundle_path: Path, suffix: str) -> dict[str, Any] | None:
    source = _companion_path(bundle_path, suffix)
    if not source.exists():
        return None
    if source.is_symlink() or not source.is_file():
        logger.warning("Skipping non-regular companion %s", source)
        return None
    try:
        if suffix == ".applied.json" and source.stat().st_size > APPLIED_COMPANION_MAX_BYTES:
            logger.warning("Skipping oversized applied companion %s", source)
            return None
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError, RecursionError) as exc:
        logger.warning("Skipping malformed companion %s - %s: %s", source, type(exc).__name__, exc)
        return None

    if not isinstance(payload, dict):
        logger.warning("Skipping non-object companion %s", source)
        return None
    return payload


def _plan_entry_is_captured(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    plan = entry.get("plan")
    if isinstance(plan, str):
        return bool(plan.strip())
    return isinstance(plan, dict) and bool(plan)


def _companion_has_captured_plans(bundle_path: Path) -> bool:
    payload = _load_companion_payload(bundle_path, ".plans.json")
    if payload is None:
        return False
    queries = payload.get("queries")
    if not isinstance(queries, dict):
        return False
    return any(_plan_entry_is_captured(entry) for entry in queries.values())


def _public_companion_bytes(
    bundle_path: Path,
    suffix: str,
    anonymizer: AnonymizationManager,
    primary: dict[str, Any] | None = None,
) -> bytes | None:
    if suffix not in COMPANION_SUFFIXES:
        raise ValueError(f"unsupported explorer companion suffix: {suffix}")

    payload = _load_companion_payload(bundle_path, suffix)
    if payload is None:
        return None

    if suffix == ".tuning.json":
        public_payload = anonymizer.anonymize_tuning_payload(payload)
    elif suffix == ".applied.json":
        public_payload = _sanitize_applied_companion(anonymizer.anonymize_result_payload(payload))
    elif suffix == ".plans.json":
        public_payload = anonymizer.anonymize_result_payload(payload, plan_primary=primary or {})
        if unanonymized_plans_findings(public_payload, primary=primary):
            raise CompanionPrivacyError("public plans diagnostic check failed")
    else:
        public_payload = anonymizer.anonymize_result_payload(payload)

    leaks = find_public_path_leaks(public_payload)
    if leaks:
        raise CompanionPrivacyError(
            f"public {suffix.removesuffix('.json').lstrip('.')} privacy check failed for fields: "
            + ", ".join(sorted(set(leaks)))
        )
    return canonical_companion_bytes(_companion_path(bundle_path, suffix).name, public_payload)


_PASS_STATUSES = {"SUCCESS", "PASS", "pass", "success"}
_ALLOWED_EXECUTION_RUN_TYPES: frozenset[str] = frozenset({"measurement", "warmup"})
_COST_MODEL_SOURCE = "benchbox.core.cost.pricing"
_COST_SCOPES: frozenset[str] = frozenset({"compute_only", "compute_plus_storage"})
_COST_STATUSES: frozenset[str] = frozenset(
    {"normalized", "not_applicable_local", "unavailable", "estimated", "not_comparable_gateway"}
)
_KNOWN_LOGICAL_QUERY_COUNTS: dict[str, int] = {
    "tpch": 22,
    "tpch_skew": 22,
    "tpchavoc": 22,
    "tpcds": 99,
    "ssb": 13,
    "star_schema": 13,
    "clickbench": 43,
}


def _load_bundle(bundle_path: Path) -> tuple[dict[str, Any], bytes]:
    raw = bundle_path.read_bytes()
    data = json.loads(raw)
    _ensure_explorer_input_schema(data)
    return data, raw


_DAMAGED_READ_PRIMITIVE_QUERY_IDS = frozenset(
    {
        "ualify_row_number",
        "ualify_dense_rank",
        "ualify_percentile",
        "ualify_ntile",
        "ualify_cume_dist",
        "ualify_lag_lead",
    }
)


def _repairable_queries(data: dict[str, Any]) -> list[Any] | None:
    benchmark = data.get("benchmark")
    queries = data.get("queries")
    if not isinstance(benchmark, dict) or not isinstance(queries, list):
        return None
    if canonical_benchmark_slug(str(benchmark.get("id", ""))) != "read_primitives":
        return None
    return queries


def _query_id_repairs(data: dict[str, Any]) -> tuple[str, ...]:
    queries = _repairable_queries(data)
    if queries is None:
        return ()
    damaged = {
        value
        for row in queries
        if isinstance(row, dict)
        for key, value in row.items()
        if key in ("id", "query_id") and value in _DAMAGED_READ_PRIMITIVE_QUERY_IDS
    }
    return tuple(f"{value}→q{value}" for value in sorted(damaged))


def _query_id_repairs_display(data: dict[str, Any]) -> str | None:
    return "; ".join(_query_id_repairs(data)) or None


def _repair_damaged_query_ids(data: dict[str, Any]) -> dict[str, Any]:
    queries = _repairable_queries(data)
    if queries is None:
        return data

    repaired_queries = []
    for row in queries:
        if isinstance(row, dict):
            row = {
                key: f"q{value}" if key in ("id", "query_id") and value in _DAMAGED_READ_PRIMITIVE_QUERY_IDS else value
                for key, value in row.items()
            }
        repaired_queries.append(row)
    return {**data, "queries": repaired_queries}


def _parse_bundle(data: dict[str, Any]) -> BundleDocument:
    return BundleDocument.model_validate(_repair_damaged_query_ids(data))


def _ensure_explorer_input_schema(data: dict[str, Any]) -> None:
    decision = EXPLORER_INPUT_SCHEMA_POLICY.evaluate(result_schema_version_value(data))
    if not decision.accepted:
        raise ValueError(decision.error_message())


def _sha256_prefix(raw: bytes, length: int = 8) -> str:
    return hashlib.sha256(raw).hexdigest()[:length]


def _utc_run_date_from_timestamp(timestamp: object) -> str:
    if not isinstance(timestamp, str):
        raise ValueError(f"run.timestamp must be a string, got {timestamp!r}")
    if _DATE_RE.fullmatch(timestamp):
        try:
            return _dt.date.fromisoformat(timestamp).isoformat()
        except ValueError as exc:
            raise ValueError(f"invalid run.timestamp: {timestamp!r}") from exc
    if not _TIMESTAMP_RE.fullmatch(timestamp):
        raise ValueError(f"invalid run.timestamp: {timestamp!r}")
    try:
        parsed = _dt.datetime.fromisoformat(f"{timestamp[:-1]}+00:00" if timestamp.endswith("Z") else timestamp)
    except ValueError as exc:
        raise ValueError(f"invalid run.timestamp: {timestamp!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_UTC)
    return parsed.astimezone(_UTC).date().isoformat()


def _run_date_from_timestamp(timestamp: object) -> str:
    _utc_run_date_from_timestamp(timestamp)
    assert isinstance(timestamp, str)
    return timestamp[:10].replace("-", "")


def _driver_version(bundle: BundleDocument) -> str | None:
    execution = bundle.execution
    is_duckdb = str(bundle.platform.name).lower() == "duckdb"
    if is_duckdb:
        for key in (
            "driver_version_resolved",
            "driver_version_requested",
            "driver_resolved_version",
            "driver_requested_version",
        ):
            val = getattr(execution, key)
            if val and isinstance(val, str):
                return val
        client_version = bundle.platform.client_version
        if client_version and isinstance(client_version, str) and client_version != "unknown":
            return client_version
    for key in (
        "driver_version_actual",
        "driver_version_resolved",
        "driver_version_requested",
        "driver_actual_version",
        "driver_resolved_version",
        "driver_requested_version",
    ):
        val = getattr(execution, key)
        if val and isinstance(val, str):
            return val
    return None


def _power_score(bundle_data: Mapping[str, Any]) -> tuple[float | None, str | None]:
    power = corpus_score.power_at_size(bundle_data)
    return power, corpus_score.SCORE_DERIVED_FROM_TIMINGS if power is not None else None


def _configured_stream_count(bundle: BundleDocument) -> int | None:
    for section in (bundle.run, bundle.config):
        stream_count = getattr(section, "streams", None)
        if isinstance(stream_count, int) and not isinstance(stream_count, bool):
            return stream_count
        if isinstance(stream_count, float) and stream_count.is_integer():
            return int(stream_count)
    return None


def _throughput_blocks(bundle: BundleDocument) -> list[Any]:
    names = (
        ("throughput_test", "throughput_test_2")
        if bundle.phases.get("power_test_2") is not None
        else ("throughput_test",)
    )
    return [block for name in names if (block := bundle.phases.get(name)) is not None]


def _throughput_stream_count_mismatch(bundle: BundleDocument) -> bool:
    configured_count = _configured_stream_count(bundle)
    for block in _throughput_blocks(bundle):
        if str(block.status or "").upper() != "COMPLETED":
            continue
        streams = block.stream_results
        if configured_count is not None and isinstance(streams, list) and len(streams) != configured_count:
            return True
    return False


def _throughput_streams_succeeded(bundle: BundleDocument) -> bool:
    blocks = _throughput_blocks(bundle)
    return bool(blocks) and all(
        isinstance(block.stream_results, list)
        and bool(block.stream_results)
        and all(isinstance(stream, dict) and stream.get("success") is True for stream in block.stream_results)
        for block in blocks
    )


def _throughput_streams_incomplete(bundle_data: Mapping[str, Any]) -> bool:
    return bool(throughput_stream_defects(cast(dict[str, Any], bundle_data)))


def _throughput_stream_exclusion(
    bundle: BundleDocument, bundle_data: Mapping[str, Any], test_type: str | None, reason: str | None
) -> str | None:
    if reason not in (None, "missing_primary_metric") or canonical_phase(test_type) != THROUGHPUT_PHASE:
        return reason
    if _throughput_stream_count_mismatch(bundle):
        return "stream_count_mismatch"
    if _throughput_streams_succeeded(bundle) and _throughput_streams_incomplete(bundle_data):
        return "incomplete_throughput_streams"
    return reason


def _throughput_phase_clean(bundle: BundleDocument, bundle_data: Mapping[str, Any]) -> bool:
    blocks = _throughput_blocks(bundle)
    if not blocks or bundle.phases.get("throughput_test") is None:
        return False
    for block in blocks:
        if str(block.status or "").upper() != "COMPLETED":
            return False
        streams = block.stream_results
        if not isinstance(streams, list) or not streams:
            return False
        if block.errors or block.outstanding_work:
            return False
    if _throughput_stream_count_mismatch(bundle):
        return False
    if _throughput_streams_incomplete(bundle_data):
        return False
    return _throughput_streams_succeeded(bundle)


def _throughput_at_size(bundle: BundleDocument, bundle_data: Mapping[str, Any]) -> float | None:
    if not _throughput_phase_clean(bundle, bundle_data):
        return None
    return corpus_score.throughput_at_size(bundle_data)


_COMBINED_QPH_BY_BENCHMARK = {"tpch": "qphh_at_size", "tpcds": "qphds_at_size"}


def _raw_tpc_metrics(bundle_data: Mapping[str, Any]) -> Mapping[str, Any]:
    summary = bundle_data.get("summary")
    metrics = summary.get("tpc_metrics") if isinstance(summary, Mapping) else None
    return metrics if isinstance(metrics, Mapping) else {}


def _tpc_di_rps(bundle_data: Mapping[str, Any]) -> float | None:
    value = _raw_tpc_metrics(bundle_data).get("tpc_di_rps")
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _combined_defects(bundle_data: Mapping[str, Any], test_type: str | None) -> list[str]:
    if canonical_phase(test_type) != COMBINED_PHASE:
        return []
    return combined_evidence_defects(cast(dict[str, Any], bundle_data))


def _qph_columns(bundle_data: Mapping[str, Any], test_type: str | None, benchmark: str) -> dict[str, float | None]:
    columns: dict[str, float | None] = {"qphh_at_size": None, "qphds_at_size": None}
    metric = _COMBINED_QPH_BY_BENCHMARK.get(canonical_benchmark_slug(benchmark))
    if metric is None or canonical_phase(test_type) != COMBINED_PHASE or _combined_defects(bundle_data, test_type):
        return columns
    columns[metric] = corpus_score.combined_score(bundle_data)
    return columns


def _combined_exclusion(bundle_data: Mapping[str, Any], test_type: str | None, reason: str | None) -> str | None:
    if reason not in (None, "missing_primary_metric"):
        return reason
    defects = _combined_defects(bundle_data, test_type)
    return defects[0] if defects else reason


def _load_scope(bundle_data: Mapping[str, Any]) -> list[str] | None:
    scope = _raw_tpc_metrics(bundle_data).get("load_scope")
    components = scope.get("components") if isinstance(scope, Mapping) else None
    if not isinstance(components, list):
        return None
    return [component for component in components if isinstance(component, str)]


def _recorded_transactional_steps(bundle_data: Mapping[str, Any]) -> dict[str, bool]:
    steps: dict[str, bool] = {}

    def note(step: object, flag: object) -> None:
        if isinstance(step, str) and step and isinstance(flag, bool):
            steps[step] = steps.get(step, True) and flag

    phases = bundle_data.get("phases")
    if not isinstance(phases, Mapping):
        return steps
    for power_name, throughput_name in corpus_rule.TPCH_RUN_PHASES.values():
        power = phases.get(power_name)
        for function in (power.get("refresh_functions") if isinstance(power, Mapping) else None) or []:
            if isinstance(function, Mapping):
                note(function.get("function"), function.get("transactional"))
        throughput = phases.get(throughput_name)
        refresh_stream = throughput.get("refresh_stream") if isinstance(throughput, Mapping) else None
        for pair in (refresh_stream.get("pairs") if isinstance(refresh_stream, Mapping) else None) or []:
            for function in (pair.get("functions") if isinstance(pair, Mapping) else None) or []:
                if isinstance(function, Mapping):
                    note(function.get("function"), function.get("transactional"))
    for name in ("maintenance_test", "maintenance_test_2"):
        block = phases.get(name)
        for operation in (block.get("operations") if isinstance(block, Mapping) else None) or []:
            if isinstance(operation, Mapping):
                note(operation.get("operation"), operation.get("transactional"))
    return steps


def _transactional_steps(bundle_data: Mapping[str, Any]) -> dict[str, bool] | None:
    return _recorded_transactional_steps(bundle_data) or None


def _stream_count(bundle: BundleDocument, test_type: str | None) -> int | None:
    if canonical_phase(test_type) != THROUGHPUT_PHASE:
        return None
    block = bundle.phases.get("throughput_test")
    streams = block.stream_results if block is not None else None
    return len(streams) if isinstance(streams, list) and streams else None


def _geomean_ms(bundle: BundleDocument) -> float | None:
    values: list[float] = []
    for q in bundle.queries:
        if q.run_type is not None and q.run_type != "measurement":
            continue
        duration_ms_raw = q.ms if q.ms is not None else q.execution_time_ms
        if duration_ms_raw is None:
            continue
        try:
            ms = float(duration_ms_raw)
        except (TypeError, ValueError):
            continue
        if ms > 0:
            values.append(ms)
    if not values:
        return None
    return math.exp(sum(math.log(v) for v in values) / len(values))


_FUNDING_SOURCES = ("employer", "personal", "free-trial", "vendor-sponsored", "grant", "unspecified")


def _funding(bundle: BundleDocument) -> str:
    token = str(bundle.provenance.funding or "").strip().lower()
    return token if token in _FUNDING_SOURCES else "unspecified"


def _platform_version(bundle: BundleDocument) -> str | None:
    val = bundle.platform.version
    return str(val) if val and val != "unknown" and "[REDACTED]" not in str(val) else None


_NON_LINUX_CONTAINER_HOSTS = frozenset({"Darwin", "Windows"})


def _container_os(bundle: BundleDocument) -> str | None:
    recorded = getattr(bundle.environment.container, "os", None)
    if isinstance(recorded, str) and recorded.strip():
        return recorded.strip().capitalize()
    os_name = bundle.environment.os
    family = os_name.split(maxsplit=1)[0] if isinstance(os_name, str) and os_name.strip() else None
    return "Linux" if family in _NON_LINUX_CONTAINER_HOSTS else family


def _variant_info(
    bundle: BundleDocument, bundle_data: Mapping[str, Any], bundle_path: Path | None = None
) -> tuple[str, str, str, str | None, bool]:
    platform = bundle.platform
    platform_name = str(platform.name)
    variant_id = published_variant_id(bundle_data, _platform_id(platform_name), bundle_path)
    requested = read_requested_variant(bundle_data)[1]
    gateway_raw = getattr(platform, "gateway", None)
    gateway = gateway_raw if isinstance(gateway_raw, Mapping) else {}
    routed = bool(gateway.get("routed", False))
    gateway_name = gateway.get("name")
    gateway_name = str(gateway_name) if gateway_name else None
    label = variant_label(
        platform_name,
        variant_id=variant_id,
        requested_execution_engine=requested,
        gateway_name=gateway_name,
        gateway_routed=routed,
        container_os=_container_os(bundle),
        container_host_os=read_execution_environment(bundle_data, bundle_path).get("container_host_os"),
    )
    return variant_id, label, requested, gateway_name, routed


_EXECUTION_MODES = frozenset({"sql", "dataframe"})


def _translator_columns(bundle_data: Any, bundle_path: Path, execution_mode: str | None) -> dict[str, str | None]:
    resolved = resolve_translator_version(bundle_data, bundle_path)
    if execution_mode == "dataframe":
        return {
            "translator_version": None,
            "translator_fork_sha": None,
            "translator_version_source": TRANSLATOR_VERSION_NOT_APPLICABLE,
        }
    return {
        "translator_version": resolved.get("version"),
        "translator_fork_sha": resolved.get("fork_sha"),
        "translator_version_source": resolved["source"],
    }


def _execution_mode(bundle: BundleDocument) -> str | None:
    if corpus_rule.normalize_benchmark_id(bundle.benchmark.id) == "tpcdi":
        return corpus_rule.consistent_tpcdi_mode(
            bundle.config.mode,
            bundle.execution.mode,
            bundle.config.execution_mode,
            bundle.execution.execution_mode,
            bundle.platform.config.execution_mode,
        )
    candidates: list[Any] = [
        bundle.config.execution_mode,
        bundle.platform.config.execution_mode,
        bundle.config.mode,
        bundle.execution.execution_mode,
    ]
    for node in candidates:
        if node and str(node).lower() in _EXECUTION_MODES:
            return str(node).lower()
    return None


def _tuning_mode(bundle: BundleDocument) -> str | None:
    config = bundle.config
    if config.tuning_mode and is_canonical_mode(str(config.tuning_mode)):
        return str(config.tuning_mode)
    execution = bundle.execution
    if execution.tuning_mode and is_canonical_mode(str(execution.tuning_mode)):
        return str(execution.tuning_mode)
    return None


def _tuning_hash(bundle: BundleDocument) -> str | None:
    mode = _tuning_mode(bundle)
    config = bundle.config
    tuning_detail: dict[str, Any] | None = None
    raw_detail = config.tuning_config or config.tuning
    if isinstance(raw_detail, dict):
        tuning_detail = raw_detail
    if mode is None and tuning_detail is None:
        return None
    payload = json.dumps({"mode": mode, "detail": tuning_detail}, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()[:8]


def _tuning_summary(bundle: BundleDocument) -> BundleTuningBlock:
    return bundle.platform.tuning


def _requested_config_hash(bundle: BundleDocument) -> str | None:
    summary = _tuning_summary(bundle)
    return summary.requested_config_hash


def _applied_ledger_hash(bundle: BundleDocument) -> str | None:
    summary = _tuning_summary(bundle)
    return summary.applied_ledger_hash


def _tuning_validation_status(bundle: BundleDocument) -> str | None:
    summary = _tuning_summary(bundle)
    return summary.validation_status


def _has_requested_tuning(bundle: BundleDocument | None) -> bool:
    if bundle is None:
        return False
    return bool(bundle.platform.tuning.requested)


def _inline_applied_receipt(bundle: BundleDocument | None) -> Any:
    if bundle is None:
        return None
    return bundle.platform.tuning.applied.receipt


def _companion_applied_receipt(bundle_path: Path) -> tuple[Any, bool]:
    companion = bundle_path.with_name(f"{bundle_path.stem}.applied.json")
    try:
        companion_size = companion.stat().st_size
    except (OSError, ValueError):
        return None, False
    if companion_size > APPLIED_COMPANION_MAX_BYTES:
        marker = json.dumps(
            {
                "entries": [],
                "original_byte_count": companion_size,
                "truncated": True,
                "truncation_reason": "byte_limit",
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return marker, True
    try:
        payload = json.loads(companion.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, False
    if not isinstance(payload, dict):
        return None, False
    return payload.get("receipt"), False


def _override_display(bundle_path: Path) -> dict[str, Any]:
    empty: dict[str, Any] = {
        "override_rules": [],
        "override_evidence": None,
        "override_approver": None,
        "override_expires": None,
    }
    accepted, _errors = accepted_override_rules(bundle_path)
    if not accepted:
        return empty
    try:
        payload = json.loads(bundle_path.with_name(f"{bundle_path.stem}{OVERRIDE_SUFFIX}").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty
    if not isinstance(payload, dict):
        return empty
    return {
        "override_rules": sorted(accepted),
        "override_evidence": payload.get("evidence") if isinstance(payload.get("evidence"), str) else None,
        "override_approver": payload.get("approver") if isinstance(payload.get("approver"), str) else None,
        "override_expires": payload.get("expires") if isinstance(payload.get("expires"), str) else None,
    }


def _sidecar_known_defects(bundle_path: Path) -> list[str]:
    manifest_path = bundle_path.parent / f"{bundle_path.stem}.manifest.json"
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


def _applied_receipt(bundle_path: Path, bundle: BundleDocument | None = None) -> str | None:
    receipt = _inline_applied_receipt(bundle)
    if receipt is None:
        receipt, already_serialized = _companion_applied_receipt(bundle_path)
        if already_serialized:
            return receipt
    if receipt is None:
        return None
    if isinstance(receipt, dict) and isinstance(receipt.get("entries"), list):
        entries = receipt["entries"]
        if len(entries) > APPLIED_RECEIPT_MAX_ENTRIES:
            receipt = {
                **receipt,
                "entries": entries[:APPLIED_RECEIPT_MAX_ENTRIES],
                "original_entry_count": len(entries),
                "truncated": True,
                "truncation_reason": "entry_limit",
            }
    try:
        return json.dumps(receipt, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        return None


def _tuning_policy_generation(bundle: BundleDocument) -> str | None:
    summary = _tuning_summary(bundle)
    return summary.tuning_policy_generation


def _template_evidence(bundle: BundleDocument) -> str | None:
    summary = _tuning_summary(bundle)
    return summary.template_evidence


def _logical_profile(bundle: BundleDocument) -> BundleLogicalProfile | None:
    return bundle.platform.tuning.logical_profile


def _physical_mechanisms(bundle: BundleDocument) -> list[str] | None:
    profile = _logical_profile(bundle)
    if profile is None:
        return None
    mechanisms = profile.physical_mechanisms
    if mechanisms is None:
        return []
    if not isinstance(mechanisms, list):
        return []
    return [str(item) for item in mechanisms]


def _physical_rendering_id(bundle: BundleDocument) -> str | None:
    profile = _logical_profile(bundle)
    if profile is None:
        return None
    val = profile.physical_rendering_id
    return str(val) if val else None


def _phase_executed(phase: Any) -> bool:
    if phase is None:
        return False
    evidence = phase.model_dump(exclude_unset=True)
    return bool(evidence) and str(evidence.get("status") or "").upper() != "NOT_RUN"


def _test_type(bundle: BundleDocument) -> str | None:
    if bundle.benchmark.test_type:
        return bundle.benchmark.test_type
    if _phase_executed(bundle.phases.get("power_test")):
        return "power"
    if _phase_executed(bundle.phases.get("throughput_test")):
        return "throughput"
    return None


def _validation_status(bundle: BundleDocument, raw: dict[str, Any]) -> str | None:
    val = bundle.summary.validation
    failed_queries = bundle_failed_query_count(raw)
    raw_summary = raw.get("summary")
    if raw_summary is not None and not isinstance(raw_summary, dict):
        return None
    if isinstance(val, str):
        normalized = normalize_validation_status(val)
        if failed_queries and normalized in {None, "passed"}:
            return "partial"
        if _translation_uncertain(raw, normalized):
            return "uncertain"
        return normalized
    if isinstance(val, dict):
        s = val.get("status")
        normalized = normalize_validation_status(s)
        if failed_queries and normalized in {None, "passed"}:
            return "partial"
        if _translation_uncertain(raw, normalized):
            return "uncertain"
        return normalized
    if failed_queries:
        return "partial"
    return None


def _translation_uncertain(data: dict[str, Any], validation_status: str | None) -> bool:
    if validation_status not in {None, "passed"}:
        return False
    reason = bundle_non_clean_reason(data)
    return bool(reason and reason.startswith("translation_status="))


def _bundle_gateway_routed(bundle: BundleDocument) -> bool:
    gateway = getattr(bundle.platform, "gateway", None)
    return isinstance(gateway, Mapping) and bool(gateway.get("name")) and gateway.get("routed") is True


def _gateway_not_comparable_cost() -> NormalizedCost:
    return NormalizedCost(
        normalized_cost_usd=None,
        cost_model_version=PRICING_VERSION,
        cost_model_source=_COST_MODEL_SOURCE,
        cost_scope="compute_only",
        cost_status="not_comparable_gateway",
        billing_unit="unknown",
        pricing_region="unknown",
    )


def _unavailable_normalized_cost() -> NormalizedCost:
    return NormalizedCost(
        normalized_cost_usd=None,
        cost_model_version=PRICING_VERSION,
        cost_model_source=_COST_MODEL_SOURCE,
        cost_scope="compute_only",
        cost_status="unavailable",
        billing_unit="unknown",
        pricing_region="unknown",
    )


def _raw_normalized_cost_block(bundle: BundleDocument) -> dict[str, Any] | None:
    if bundle.normalized_cost is not None:
        return bundle.normalized_cost

    cost = bundle.cost
    if cost is None:
        return None

    for key in ("normalized_cost", "normalized"):
        raw = cost.get(key)
        if isinstance(raw, dict):
            return raw

    normalized_keys = {
        "normalized_cost_usd",
        "cost_model_version",
        "cost_model_source",
        "cost_scope",
        "cost_status",
    }
    if normalized_keys.intersection(cost):
        return cost

    return None


def _decimal_or_none(val: Any) -> Decimal | None:
    try:
        parsed = Decimal(str(val)) if val is not None else None
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Invalid normalized_cost_usd value: {val!r}") from exc
    if parsed is not None and not parsed.is_finite():
        raise ValueError(f"Invalid normalized_cost_usd value: {val!r}")
    return parsed


def _deployment_metadata(raw: Any) -> DeploymentMetadata:
    if not isinstance(raw, dict):
        return DeploymentMetadata()
    node_count = raw.get("node_count")
    return DeploymentMetadata(
        cloud_provider=raw.get("cloud_provider"),
        cloud_region=raw.get("cloud_region"),
        instance_type=raw.get("instance_type"),
        warehouse_size=raw.get("warehouse_size"),
        node_count=int(node_count) if node_count is not None else None,
        cluster_size=raw.get("cluster_size"),
        storage_format=raw.get("storage_format"),
        storage_tier=raw.get("storage_tier"),
    )


def _require_cost_choice(raw: dict[str, Any], key: str, choices: frozenset[str]) -> str:
    value = raw.get(key)
    if value not in choices:
        raise ValueError(f"Normalized cost field {key!r} must be one of {sorted(choices)}; got {value!r}")
    return str(value)


def _require_cost_string(raw: dict[str, Any], key: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"Normalized cost field {key!r} must be a non-empty string")
    return value


def _cost_unavailability_reasons(raw: dict[str, Any]) -> tuple[str, ...]:
    value = raw.get("unavailability_reasons", [])
    if not isinstance(value, list) or any(not isinstance(reason, str) or not reason.strip() for reason in value):
        raise ValueError("Normalized cost field 'unavailability_reasons' must be a list of non-empty strings")
    return tuple(value)


def _cost_estimate_assumptions(raw: dict[str, Any]) -> tuple[str, ...]:
    value = raw.get("cost_estimate_assumptions", [])
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ValueError("Normalized cost field 'cost_estimate_assumptions' must be a list of non-empty strings")
    return tuple(value)


def _optional_cost_string(raw: dict[str, Any], key: str) -> str | None:
    value = raw.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Normalized cost field {key!r} must be a non-empty string when present")
    return value


def _normalized_cost_from_block(raw: dict[str, Any]) -> NormalizedCost:
    return NormalizedCost(
        normalized_cost_usd=_decimal_or_none(raw.get("normalized_cost_usd")),
        cost_model_version=_require_cost_string(raw, "cost_model_version"),
        cost_model_source=_require_cost_string(raw, "cost_model_source"),
        cost_scope=cast(CostScope, _require_cost_choice(raw, "cost_scope", _COST_SCOPES)),
        cost_status=cast(CostStatus, _require_cost_choice(raw, "cost_status", _COST_STATUSES)),
        billing_unit=_require_cost_string(raw, "billing_unit"),
        pricing_region=_require_cost_string(raw, "pricing_region"),
        deployment=_deployment_metadata(raw.get("deployment")),
        unavailability_reasons=_cost_unavailability_reasons(raw),
        estimated_cost_usd=_decimal_or_none(raw.get("estimated_cost_usd")),
        cost_estimate_method=_optional_cost_string(raw, "cost_estimate_method"),
        cost_estimate_source=_optional_cost_string(raw, "cost_estimate_source"),
        cost_estimate_pricing_date=_optional_cost_string(raw, "cost_estimate_pricing_date"),
        cost_estimate_assumptions=_cost_estimate_assumptions(raw),
    )


def _bundle_value(block: Any, key: str) -> Any:
    value = getattr(block, key, None)
    if value is not None:
        return value
    extra = getattr(block, "model_extra", None)
    return extra.get(key) if isinstance(extra, dict) else None


def _canonical_cost_region(value: Any) -> str | None:
    region = _string_or_none(value)
    if region is None:
        return None
    normalized = region.strip().lower().replace("_", "-")
    if normalized.startswith("aws-"):
        return normalized.removeprefix("aws-")
    return normalized


_SNOWFLAKE_ESTIMATE_CREDIT_USD = Decimal("2.00")
_SNOWFLAKE_ESTIMATE_PRICING_DATE = "2026-10-09"
_DATABRICKS_ESTIMATE_DBU_USD = Decimal("0.70")
_DATABRICKS_ESTIMATE_PRICING_DATE = "2026-10-13"


def _bundle_cluster_inputs(compute: Any) -> dict[str, int | None]:
    return recorded_cluster_inputs(
        _bundle_value(compute, "min_cluster_count"), _bundle_value(compute, "max_cluster_count")
    )


def _cluster_assumption(inputs: dict[str, int | None]) -> str:
    if not inputs:
        return "A single warehouse cluster is assumed because the bundle does not record a cluster count."
    return f"The estimate bills {inputs['cluster_count']} warehouse cluster(s) from bundle metadata."


def _median_measured_seconds_per_query(bundle: BundleDocument) -> Decimal | None:
    timings = _query_timings(bundle)
    measured = [timing for timing in timings if timing.run_type == "measurement"]
    if not measured and timings and all(timing.run_type is None for timing in timings):
        measured = timings
    if not measured or any(timing.status != "pass" for timing in measured):
        return None
    if any(timing.duration_ms is None or timing.duration_ms <= 0 for timing in measured):
        return None
    by_query: dict[str, list[Decimal]] = {}
    for timing in measured:
        by_query.setdefault(timing.query_id, []).append(Decimal(str(timing.duration_ms)) / Decimal("1000"))
    if not by_query:
        return None
    total = Decimal("0")
    for durations in by_query.values():
        ordered = sorted(durations)
        midpoint = len(ordered) // 2
        if len(ordered) % 2 == 1:
            total += ordered[midpoint]
        else:
            total += (ordered[midpoint - 1] + ordered[midpoint]) / Decimal("2")
    return total


def _has_complete_measured_queries(bundle: BundleDocument) -> bool:
    timings = _query_timings(bundle)
    display_timings = _build_display_timings(timings)
    logical_query_count = _logical_query_count(bundle, display_timings)
    contract = timing_eligibility(display_timings, logical_query_count)
    return (
        contract.missing_query_count == 0
        and contract.zero_timing_count == 0
        and contract.comparison_exclusion_reason is None
    )


def _observed_cloud_and_region(bundle: BundleDocument) -> tuple[str | None, str | None]:
    cloud_block = bundle.platform.cloud
    deployment_block = bundle.platform.deployment
    return (
        _first_string(
            _bundle_value(cloud_block, "provider"),
            _bundle_value(deployment_block, "cloud_provider"),
        ),
        _first_string(
            _bundle_value(cloud_block, "region"),
            _bundle_value(cloud_block, "location"),
            _bundle_value(deployment_block, "cloud_region"),
        ),
    )


def _snowflake_reference_assumptions(
    size: str,
    observed_size: str | None,
    cluster_inputs: dict[str, int | None],
    generation: str | None,
    observed_cloud: str | None,
    observed_region: str | None,
) -> list[str]:
    assumptions = [
        "This timing-derived reference scenario is not metered usage, an actual cost, or a bill estimate.",
        "One median runtime per query is summed, so iteration and stream multiplicity does not scale the estimate.",
        "Concurrent query runtimes are summed independently, so overlap can overstate single-warehouse wall-clock consumption.",
        "Startup, minimum billing, idle/auto-stop time, scaling overhead, discounts, and non-compute charges are excluded.",
        "Historical rates are not reconstructed; the selected reference rate is applied to this run's recorded timings.",
    ]
    if observed_size is None:
        assumptions.append(f"Warehouse size is assumed to be {size} because the bundle does not record it.")
    else:
        assumptions.append(f"Warehouse size {size} comes from bundle metadata.")
    assumptions.append(_cluster_assumption(cluster_inputs))
    if generation is None:
        assumptions.append("A generation 1 warehouse is assumed because the bundle does not record a generation.")
    if observed_cloud is None:
        assumptions.append("AWS is used as the reference cloud because the bundle does not record a cloud provider.")
    if observed_region is None:
        assumptions.append("AWS us-east-2 is used as the reference region because the bundle does not record a region.")
    return assumptions


def _estimated_databricks_normalized_cost(bundle: BundleDocument) -> NormalizedCost | None:
    if not _has_complete_measured_queries(bundle):
        return None
    runtime = _median_measured_seconds_per_query(bundle)
    if runtime is None:
        return None

    compute = bundle.platform.compute
    deployment_block = bundle.platform.deployment
    warehouse_type = _string_or_none(_bundle_value(compute, "warehouse_type"))
    if warehouse_type is None or warehouse_type.lower() != "serverless":
        return None
    observed_size = _first_string(
        _bundle_value(compute, "warehouse_size"),
        _bundle_value(deployment_block, "warehouse_size"),
    )
    if observed_size is None:
        return None
    size_rate = resolve_databricks_warehouse_dbu_per_hour(observed_size)
    cluster_inputs = _bundle_cluster_inputs(compute)
    execution_mode = _execution_mode(bundle)
    verdict = judge_runtime_estimate(
        "databricks",
        {
            "execution_mode": execution_mode,
            "cluster_size_dbu_per_hour": None if execution_mode == "dataframe" else size_rate.value,
            **cluster_inputs,
        },
    )
    observed_cloud, observed_region = _observed_cloud_and_region(bundle)
    cloud = observed_cloud.lower() if observed_cloud else "aws"
    price_rate = resolve_databricks_dbu_price(
        cloud, "premium", "sql_serverless", _canonical_cost_region(observed_region) or "us-east-2"
    )
    if (
        verdict.refusals
        or price_rate.value is None
        or price_rate.fallback_used
        or price_rate.resolved_key != ("aws", "premium", "sql_serverless")
        or Decimal(str(price_rate.value)) != _DATABRICKS_ESTIMATE_DBU_USD
    ):
        return None
    amount = (
        runtime * Decimal(str(size_rate.value)) * verdict.cluster_count * _DATABRICKS_ESTIMATE_DBU_USD / Decimal("3600")
    ).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    assumptions = [
        "This timing-derived reference scenario is not metered usage, an actual cost, or a bill estimate.",
        "One median runtime per query is summed, so iteration and stream multiplicity does not scale the estimate.",
        "Concurrent query runtimes are summed independently, so overlap can overstate single-warehouse wall-clock consumption.",
        "Startup, minimum billing, idle/auto-stop time, scaling overhead, discounts, and non-compute charges are excluded.",
        "Historical rates are not reconstructed; the selected reference rate is applied to this run's recorded timings.",
        f"Warehouse size {observed_size} comes from bundle metadata.",
        _cluster_assumption(cluster_inputs),
        f"Databricks SQL Serverless {observed_size} rate is {size_rate.value} DBU/hour.",
        f"Databricks SQL Serverless list rate is ${price_rate.value}/DBU, effective {_DATABRICKS_ESTIMATE_PRICING_DATE}.",
        "The estimate is restricted to the verified AWS SQL Serverless rate cell; other clouds, warehouse types, or unknown sizes refuse to estimate.",
        "The current list rate is applied retrospectively; the historical plan, negotiated rate, and invoice amount are unknown.",
        "AWS SQL Serverless list rate is $0.70/DBU for every plan tier, so the unrecorded contract tier does not change the estimate.",
        "Photon and Serverless compute are included in the SQL Serverless DBU rate; no separate cloud instance charge applies.",
    ]
    if observed_cloud is None:
        assumptions.append("AWS is used as the reference cloud because the bundle does not record a cloud provider.")
    if observed_region is None:
        assumptions.append("AWS us-east-2 is used as the reference region because the bundle does not record a region.")
    return NormalizedCost(
        normalized_cost_usd=None,
        cost_model_version=PRICING_VERSION,
        cost_model_source=_COST_MODEL_SOURCE,
        cost_scope="compute_only",
        cost_status="estimated",
        billing_unit="dbu",
        pricing_region=_canonical_cost_region(observed_region) or "us-east-2",
        deployment=DeploymentMetadata(
            cloud_provider=observed_cloud.lower() if observed_cloud else None,
            cloud_region=_canonical_cost_region(observed_region),
            warehouse_size=observed_size,
        ),
        estimated_cost_usd=amount,
        cost_estimate_method="sum of per-query median runtime hours × warehouse DBU per hour × USD per DBU",
        cost_estimate_source=(
            "https://www.databricks.com/product/pricing/databricks-sql; "
            "https://docs.databricks.com/aws/en/resources/pricing (SQL Serverless SKU DBU/hour)"
        ),
        cost_estimate_pricing_date=_DATABRICKS_ESTIMATE_PRICING_DATE,
        cost_estimate_assumptions=tuple(assumptions),
    )


def _estimated_normalized_cost(bundle: BundleDocument) -> NormalizedCost | None:
    platform = (bundle.platform.name or "").strip().lower()
    if platform == "databricks":
        return _estimated_databricks_normalized_cost(bundle)
    if platform == "snowflake":
        return _estimated_snowflake_normalized_cost(bundle)
    return None


def _estimated_snowflake_normalized_cost(bundle: BundleDocument) -> NormalizedCost | None:
    if not _has_complete_measured_queries(bundle):
        return None
    runtime = _median_measured_seconds_per_query(bundle)
    if runtime is None:
        return None
    runtime_seconds = runtime

    compute = bundle.platform.compute
    deployment_block = bundle.platform.deployment
    compute_type = _string_or_none(_bundle_value(compute, "warehouse_type"))
    configured_type = _string_or_none(_bundle_value(bundle.platform.config, "warehouse_type"))
    generation = _string_or_none(_bundle_value(compute, "generation"))
    observed_size = _first_string(
        _bundle_value(compute, "warehouse_size"),
        _bundle_value(deployment_block, "warehouse_size"),
    )
    observed_cloud, observed_region = _observed_cloud_and_region(bundle)
    cloud = observed_cloud.lower() if observed_cloud else "aws"
    region = _canonical_cost_region(observed_region) or "us-east-2"
    size = observed_size or "X-Small"
    cluster_inputs = _bundle_cluster_inputs(compute)
    gate_config: dict[str, Any] = dict(cluster_inputs)
    if compute_type or configured_type:
        gate_config["warehouse_type"] = compute_type or configured_type
    if generation:
        gate_config["warehouse_generation"] = generation
    verdict = judge_runtime_estimate("snowflake", gate_config)
    if verdict.refusals:
        return None
    assumptions = _snowflake_reference_assumptions(
        size, observed_size, cluster_inputs, generation, observed_cloud, observed_region
    )
    config_extra = getattr(bundle.platform.config, "model_extra", None)
    observed_edition = _bundle_value(bundle.platform.config, "edition") or (
        config_extra.get("edition") if isinstance(config_extra, dict) else None
    )
    edition = _string_or_none(observed_edition) or "standard"
    if observed_edition is None:
        assumptions.append("Standard edition is assumed because the bundle does not record the contracted edition.")
    size_rate = resolve_snowflake_warehouse_credits_per_hour(size)
    price_rate = resolve_snowflake_credit_price(edition, cloud, region)
    if (
        size_rate.value is None
        or size_rate.fallback_used
        or price_rate.value is None
        or price_rate.fallback_used
        or price_rate.resolved_key[:2] != ("standard", "aws")
        or not price_rate.resolved_key[2].startswith("us-")
        or Decimal(str(price_rate.value)) != _SNOWFLAKE_ESTIMATE_CREDIT_USD
    ):
        return None
    amount = (
        runtime_seconds
        * Decimal(str(size_rate.value))
        * verdict.cluster_count
        * _SNOWFLAKE_ESTIMATE_CREDIT_USD
        / Decimal("3600")
    ).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    assumptions.extend(
        [
            f"Snowflake standard credit rate is ${price_rate.value}/credit from the current Service Consumption Table, effective {_SNOWFLAKE_ESTIMATE_PRICING_DATE}.",
            f"Snowflake {size} standard warehouse rate is {size_rate.value} credit/hour.",
            "The estimate is restricted to the published standard/AWS commercial US region rates; any pricing-table drift or other edition, cloud, or region refuses to estimate.",
            "The current list rate is applied retrospectively; the historical edition, negotiated rate, and invoice amount are unknown.",
        ]
    )
    return NormalizedCost(
        normalized_cost_usd=None,
        cost_model_version=PRICING_VERSION,
        cost_model_source=_COST_MODEL_SOURCE,
        cost_scope="compute_only",
        cost_status="estimated",
        billing_unit="credit",
        pricing_region=region,
        deployment=DeploymentMetadata(
            cloud_provider=observed_cloud.lower() if observed_cloud else None,
            cloud_region=_canonical_cost_region(observed_region),
            warehouse_size=observed_size,
        ),
        estimated_cost_usd=amount,
        cost_estimate_method="sum of per-query median runtime hours × warehouse credits per hour × USD per credit",
        cost_estimate_source=(
            "https://www.snowflake.com/legal-files/CreditConsumptionTable.pdf; "
            "https://www.snowflake.com/en/pricing-options/calculator/"
        ),
        cost_estimate_pricing_date=_SNOWFLAKE_ESTIMATE_PRICING_DATE,
        cost_estimate_assumptions=tuple(assumptions),
    )


def _normalized_cost(bundle: BundleDocument) -> NormalizedCost:
    raw = _raw_normalized_cost_block(bundle)
    if _bundle_gateway_routed(bundle):
        recorded = _normalized_cost_from_block(raw) if raw is not None else None
        if recorded is not None and recorded.cost_status == "not_comparable_gateway":
            return recorded
        return _gateway_not_comparable_cost()
    prior_reasons: tuple[str, ...] = ()
    if raw is not None:
        normalized = _normalized_cost_from_block(raw)
        if normalized.cost_status != "unavailable":
            return normalized
        prior_reasons = normalized.unavailability_reasons
    estimate = _estimated_normalized_cost(bundle)
    if estimate is not None:
        if prior_reasons:
            provenance = (
                "Recorded normalized-cost verdict was 'unavailable' "
                f"({'; '.join(prior_reasons)}); this timing-derived estimate does not replace that verdict."
            )
            return dataclasses.replace(
                estimate, cost_estimate_assumptions=(provenance, *estimate.cost_estimate_assumptions)
            )
        return estimate
    return _normalized_cost_from_block(raw) if raw is not None else _unavailable_normalized_cost()


def _cost_usd_alias(cost: NormalizedCost) -> float | None:
    if cost.cost_usd is None:
        return None
    return float(cost.cost_usd)


def _string_or_none(raw: Any) -> str | None:
    if raw is None:
        return None
    value = str(raw).strip()
    return value or None


def _first_string(*values: Any) -> str | None:
    for value in values:
        parsed = _string_or_none(value)
        if parsed is not None:
            return parsed
    return None


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _managed_service_size(bundle_data: Mapping[str, Any]) -> str | None:
    compute = _mapping(_mapping(bundle_data.get("platform")).get("compute"))
    return _first_string(
        compute.get("size"),
        compute.get("warehouse_size"),
        compute.get("cluster_size"),
        compute.get("node_type"),
        compute.get("worker_shape"),
        compute.get("serverless_slots"),
        compute.get("rpu"),
        compute.get("edition"),
    )


_SERVER_ENDPOINT_CLASSES = frozenset({"localhost_port", "remote_host", "cloud_endpoint"})


def _effective_runtime_type(bundle_data: Mapping[str, Any], environment: Mapping[str, Any]) -> Any:
    runtime = _mapping(environment.get("platform_runtime")).get("runtime_type")
    if runtime not in (None, "unknown"):
        return runtime
    deployment = _mapping(_mapping(bundle_data.get("platform")).get("deployment"))
    return "remote_server" if deployment.get("endpoint_class") in _SERVER_ENDPOINT_CLASSES else runtime


def _hardware_columns(bundle_data: Mapping[str, Any], bundle_path: Path) -> dict[str, Any]:
    environment = _mapping(bundle_data.get("environment"))
    host = _mapping(environment.get("client_host"))
    execution = read_execution_environment(bundle_data, bundle_path)
    attestation = manifest_cpu_attestation(bundle_path)
    recorded_model = environment.get("cpu_model") or host.get("cpu_model")
    provenance = environment.get("cpu_identity_provenance") or host.get("cpu_identity_provenance")
    sidecar_model = attestation["cpu_model"] if attestation else None
    if provenance == "user_attested" and isinstance(recorded_model, str) and recorded_model.strip():
        sidecar_model, recorded_model = recorded_model, None
    classified = classify_hardware(
        cpu_model=recorded_model,
        cpu_count=environment.get("cpu_count") or host.get("cpu_count"),
        cpu_vendor=environment.get("cpu_vendor") or host.get("cpu_vendor"),
        execution_class=execution.get("execution_class"),
        container_host_os=execution.get("container_host_os"),
        runtime_type=_effective_runtime_type(bundle_data, environment),
        attested_cpu_model=sidecar_model,
    )
    version, version_basis = resolve_benchbox_version(
        _mapping(bundle_data.get("export")).get("benchbox_version"), _mapping(bundle_data.get("run")).get("timestamp")
    )
    return {
        "hardware_class": classified.hardware_class,
        "hardware_score": classified.score,
        "hardware_basis": classified.basis,
        "hardware_table_version": classified.table_version,
        "service_size": _managed_service_size(bundle_data) if classified.hardware_class == CLASS_MANAGED else None,
        "benchbox_version": version,
        "benchbox_version_basis": version_basis,
    }


def _deployment_class_from_contract(bundle: BundleDocument) -> str | None:
    environment = bundle.environment
    runtime = environment.platform_runtime
    deployment = bundle.platform.deployment

    runtime_type = _string_or_none(runtime.runtime_type)
    deployment_type = _string_or_none(deployment.deployment_type)
    endpoint_class = _string_or_none(deployment.endpoint_class)

    runtime_key = runtime_type.lower() if runtime_type else None
    deployment_key = deployment_type.lower() if deployment_type else None
    endpoint_key = endpoint_class.lower() if endpoint_class else None

    if runtime_key in {"managed_cloud", "serverless"}:
        return "cloud"
    if deployment_key in {"managed_cloud", "serverless"} or endpoint_key == "cloud_endpoint":
        return "cloud"
    if runtime_key in {"local_process", "dataframe_process", "docker_container"}:
        return "local"
    if deployment_key == "embedded" or endpoint_key in {"embedded_process", "localhost_port"}:
        return "local"
    if endpoint_key == "remote_host":
        return "remote"
    if runtime_key == "unknown" or deployment_key == "unknown" or endpoint_key == "unknown":
        return "unavailable"
    if runtime_key or deployment_key or endpoint_key:
        return "unavailable"
    return None


def _has_normalized_environment_contract(bundle: BundleDocument) -> bool:
    environment = bundle.environment
    platform = bundle.platform
    runtime_present = environment.platform_runtime != BundlePlatformRuntime()
    container_present = environment.container != BundleContainerBlock()
    platform_present = any(
        getattr(platform, key) != type(getattr(platform, key))()
        for key in ("deployment", "cloud", "compute", "storage")
    )
    return runtime_present or container_present or platform_present


def _legacy_environment_facets_from_cost(normalized_cost: NormalizedCost) -> dict[str, str | None]:
    deployment = normalized_cost.deployment
    cloud_provider = _string_or_none(deployment.cloud_provider)
    cloud_region = _string_or_none(deployment.cloud_region)
    instance_or_warehouse = _first_string(
        deployment.instance_type,
        deployment.warehouse_size,
        deployment.cluster_size,
        deployment.node_count,
    )
    storage_format = _string_or_none(deployment.storage_format)

    deployment_class: str | None = None
    if normalized_cost.cost_status == "not_applicable_local":
        deployment_class = "local"
    elif cloud_provider or cloud_region:
        deployment_class = "cloud"
    elif normalized_cost.cost_status == "unavailable":
        deployment_class = "unavailable"

    return {
        "deployment_class": deployment_class,
        "cloud_provider": cloud_provider,
        "cloud_region": cloud_region,
        "instance_or_warehouse": instance_or_warehouse,
        "storage_format": storage_format,
    }


def _environment_facets(
    bundle: BundleDocument,
    *,
    normalized_cost: NormalizedCost | None = None,
) -> dict[str, str | None]:
    platform = bundle.platform
    cloud = platform.cloud
    compute = platform.compute
    storage = platform.storage

    facets = {
        "deployment_class": _deployment_class_from_contract(bundle),
        "cloud_provider": _string_or_none(cloud.provider),
        "cloud_region": _first_string(cloud.region, cloud.location),
        "instance_or_warehouse": _first_string(
            compute.node_type,
            compute.warehouse_size,
            compute.warehouse,
            compute.cluster_id,
            compute.cluster_name,
            compute.rpu,
            compute.serverless_slots,
            compute.worker_shape,
            compute.driver_shape,
        ),
        "storage_format": _string_or_none(storage.table_format),
    }
    if _has_normalized_environment_contract(bundle) or normalized_cost is None:
        return facets
    if normalized_cost.cost_status == "estimated":
        return facets
    return _legacy_environment_facets_from_cost(normalized_cost)


def _benchmark_support_status(benchmark_id: str) -> str | None:
    try:
        status = get_benchmark_support_status(benchmark_id)
    except (KeyError, ValueError):
        return None
    return status


def _phase_durations(bundle: BundleDocument) -> dict[str, float] | None:
    result: dict[str, float] = {}
    for phase_name, phase_data in bundle.phases.items():
        duration_ms = phase_data.duration_ms
        if duration_ms is not None:
            try:
                result[str(phase_name)] = float(duration_ms) / 1000.0
            except (TypeError, ValueError):
                pass
    return result if result else None


def _compute_percentile(values: list[float], p: float) -> float:
    sorted_vals = sorted(values)
    n = len(sorted_vals)
    if n == 1:
        return sorted_vals[0]
    k = (p / 100.0) * (n - 1)
    f = int(math.floor(k))
    c = int(math.ceil(k))
    if f == c:
        return sorted_vals[int(k)]
    return sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f)


def _platform_percentile_stats(display_timings: list[QueryDisplayTiming]) -> PercentileStats | None:
    values = [dt.display_ms for dt in display_timings if dt.display_ms is not None and dt.display_ms > 0]
    if not values:
        return None
    return PercentileStats(
        p50=_compute_percentile(values, 50),
        p90=_compute_percentile(values, 90),
        p95=_compute_percentile(values, 95),
        p99=_compute_percentile(values, 99),
    )


def _query_timings(bundle: BundleDocument) -> list[QueryTiming]:
    timings: list[QueryTiming] = []
    for q in bundle.queries:
        if q.run_type is not None and q.run_type not in _ALLOWED_EXECUTION_RUN_TYPES:
            continue
        duration_ms_raw = q.ms if q.ms is not None else (q.execution_time_ms or 0.0)
        try:
            duration_ms = float(duration_ms_raw)
        except (TypeError, ValueError):
            duration_ms = 0.0
        status = "pass" if q.status in _PASS_STATUSES else "fail"
        timings.append(
            QueryTiming(
                query_id=q.query_id,
                duration_ms=duration_ms,
                status=status,
                run_type=q.run_type,
                iter=int(q.iter) if q.iter is not None else None,
                stream=int(q.stream) if q.stream is not None else None,
            )
        )
    return timings


def _query_display_ms(query_timings: list[QueryTiming]) -> tuple[float | None, int]:
    passing = [t for t in query_timings if t.status == "pass"]
    if not passing:
        return None, 0
    measurement = [t for t in passing if t.run_type == "measurement"]
    legacy_unlabelled = [t for t in passing if t.run_type is None]
    candidates = measurement if measurement else legacy_unlabelled
    if not candidates:
        return None, 0
    durations = sorted(t.duration_ms for t in candidates)
    mid = len(durations) // 2
    if len(durations) % 2 == 1:
        return durations[mid], len(candidates)
    return (durations[mid - 1] + durations[mid]) / 2.0, len(candidates)


def _build_display_timings(timings: list[QueryTiming]) -> list[QueryDisplayTiming]:
    seen: dict[str, list[QueryTiming]] = {}
    for t in timings:
        seen.setdefault(t.query_id, []).append(t)
    result: list[QueryDisplayTiming] = []
    for qid, qid_timings in seen.items():
        display_ms, sample_count = _query_display_ms(qid_timings)
        result.append(QueryDisplayTiming(query_id=qid, display_ms=display_ms, sample_count=sample_count))
    return result


def _compute_basis_availability(queries: list[QueryTiming]) -> BasisAvailability:
    warmup_passing = [q for q in queries if q.run_type == "warmup" and q.status == "pass"]
    has_warmup = len(warmup_passing) > 0
    warmup_status = "available" if has_warmup else "no_warmup_recorded"

    measurement_queries = [q for q in queries if q.run_type == "measurement" or q.run_type is None]
    query_pass_counts: dict[str, int] = {q.query_id: 0 for q in measurement_queries}
    for q in measurement_queries:
        if q.status == "pass":
            query_pass_counts[q.query_id] += 1

    if query_pass_counts:
        counts = list(query_pass_counts.values())
        count_freq = Counter(counts)
        nominal_count = sorted(count_freq.items(), key=lambda x: (x[1], x[0]), reverse=True)[0][0]
        varying_pass_queries = {qid: cnt for qid, cnt in sorted(query_pass_counts.items()) if cnt != nominal_count}
    else:
        nominal_count = 0
        varying_pass_queries = {}

    available_bases: list[str] = ["default"]
    unavailable_bases: dict[str, str] = {}

    if has_warmup:
        available_bases.append("warmup")
    else:
        unavailable_bases["warmup"] = "no_warmup_recorded"

    if nominal_count > 0:
        available_bases.append("all_warm")
        for p in range(1, nominal_count + 1):
            available_bases.append(f"warm_pass_{p}")
    else:
        unavailable_bases["all_warm"] = "no_measurement_executions"

    return BasisAvailability(
        has_warmup=has_warmup,
        measurement_pass_count=nominal_count,
        warmup_status=warmup_status,
        available_bases=available_bases,
        unavailable_bases=unavailable_bases,
        query_pass_counts=query_pass_counts,
        varying_pass_queries=varying_pass_queries,
    )


def _display_geomean_ms(display_timings: list[QueryDisplayTiming]) -> float | None:
    values = [dt.display_ms for dt in display_timings if dt.display_ms is not None and dt.display_ms > 0]
    if not values:
        return None
    return math.exp(sum(math.log(v) for v in values) / len(values))


def _summary_query_count(bundle: BundleDocument) -> int:
    total = bundle.summary.queries.total
    try:
        return int(total or 0)
    except (TypeError, ValueError):
        return 0


def _logical_query_count(bundle: BundleDocument, display_timings: list[QueryDisplayTiming]) -> int:
    dataframe_skip_total = _dataframe_skip_logical_query_count(bundle)
    if dataframe_skip_total is not None:
        return dataframe_skip_total

    raw_query_count = _summary_query_count(bundle)
    observed_query_count = len({timing.query_id for timing in display_timings if timing.query_id})
    if observed_query_count <= 0:
        return raw_query_count
    if raw_query_count <= observed_query_count:
        return raw_query_count or observed_query_count

    benchmark = str(bundle.benchmark.id)
    known_count = _KNOWN_LOGICAL_QUERY_COUNTS.get(benchmark)
    if known_count and observed_query_count <= known_count and raw_query_count % known_count == 0:
        return known_count

    if raw_query_count % observed_query_count == 0 and any(timing.sample_count > 1 for timing in display_timings):
        return observed_query_count

    return raw_query_count


def _bundle_timing_eligibility(
    data: dict[str, Any], bundle: BundleDocument, display_timings: list[QueryDisplayTiming]
) -> TimingEligibility:
    coverage = corpus_score.tpcds_full_spec_timing_coverage(data)
    if coverage is None:
        return timing_eligibility(display_timings, _logical_query_count(bundle, display_timings))
    return timing_eligibility(
        [QueryDisplayTiming(query_id=qid, display_ms=ms, sample_count=count) for qid, ms, count in coverage],
        corpus_score.POWER_QUERY_COUNTS["tpcds"],
    )


def _dataframe_skip_logical_query_count(bundle: BundleDocument) -> int | None:
    best_total: int | None = None
    for query in bundle.queries:
        summary = query.dataframe_skip_summary
        if not isinstance(summary, dict):
            continue
        executed = _int_or_none(summary.get("executed_total"))
        skipped = _int_or_none(summary.get("skipped_total"))
        if executed is None or skipped is None:
            continue
        total = executed + skipped
        if total > 0 and (best_total is None or total > best_total):
            best_total = total
    return best_total


def _int_or_none(value: Any) -> int | None:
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


def _to_finite_float_or_none(value: Any) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(value)
        return parsed if math.isfinite(parsed) else None
    except (ValueError, TypeError):
        return None


def _resource_settings(platform: str, bundle_data: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return resource_settings(
        _platform_id(platform),
        _mapping(bundle_data.get("platform")).get("raw_config"),
        _mapping(bundle_data.get("run")).get("timestamp"),
    )


def _detail_environment(
    bundle: BundleDocument, bundle_data: Mapping[str, Any], bundle_path: Path
) -> ExplorerEnvironment:
    env = bundle.environment
    provided = dict(env.model_extra or {})
    for key in ("os", "arch", "cpu_count", "memory_gb", "python", "cpu_model", "cpu_identity_provenance"):
        if key in env.model_fields_set:
            provided[key] = getattr(env, key)
    for key in ("platform_runtime", "container", "client_link"):
        if key in env.model_fields_set:
            provided[key] = getattr(env, key).model_dump(exclude_unset=True)
    if "environment" in bundle.model_fields_set:
        raw_cpu = env.cpu_model
        cleaned_cpu = raw_cpu.strip() if isinstance(raw_cpu, str) else None
        if cleaned_cpu:
            provided["cpu_model"] = cleaned_cpu
            provided["cpu_family"] = normalize_cpu_family(cleaned_cpu)
        else:
            provided["cpu_model"] = None
            provided["cpu_family"] = None
        attestation = manifest_cpu_attestation(bundle_path)
        if not cleaned_cpu and attestation:
            provided["cpu_model"] = attestation["cpu_model"]
            provided["cpu_family"] = normalize_cpu_family(attestation["cpu_model"])
            provided["cpu_identity_provenance"] = "user_attested"

    link = env.client_link
    overhead = link.statement_overhead_ms
    provided["client_region"] = _string_or_none(link.client_region)
    provided["client_cloud"] = _string_or_none(link.client_cloud)
    provided["link_status"] = _string_or_none(link.collection_status)
    provided["statement_overhead_min_ms"] = _to_finite_float_or_none(overhead.min)
    provided["statement_overhead_median_ms"] = _to_finite_float_or_none(overhead.median)
    provided.update(read_execution_environment(bundle_data, bundle_path))
    return ExplorerEnvironment(**provided)


class BundleTransformer:
    def load_bundle(self, bundle_path: Path) -> dict[str, Any]:
        data, _ = _load_bundle(bundle_path)
        return data

    def load_bundle_full(self, bundle_path: Path) -> tuple[dict[str, Any], bytes]:
        return _load_bundle(bundle_path)

    def result_id_from_bundle(
        self,
        bundle_path: Path,
        data: dict[str, Any] | None = None,
        *,
        raw: bytes | None = None,
    ) -> str:
        if data is not None and raw is not None:
            _ensure_explorer_input_schema(data)
            bundle_data, file_raw = data, raw
        elif data is not None:
            _ensure_explorer_input_schema(data)
            bundle_data, file_raw = data, bundle_path.read_bytes()
        else:
            bundle_data, file_raw = _load_bundle(bundle_path)
        bundle = _parse_bundle(bundle_data)

        raw_benchmark = bundle_data.get("benchmark", {})
        raw_benchmark = raw_benchmark if isinstance(raw_benchmark, dict) else {}
        benchmark = bundle.benchmark.id
        platform = str(bundle.platform.name).lower().replace(" ", "-")
        scale_factor = raw_benchmark.get("scale_factor", 0.0)
        run_date = _run_date_from_timestamp(bundle.run.timestamp)
        sha_prefix = _sha256_prefix(file_raw)
        return f"{benchmark}-{platform}-sf{scale_factor}-{run_date}-{sha_prefix}"

    def to_manifest_entry(
        self,
        bundle_path: Path,
        *,
        trust_label: str = "maintainer-run",
        visibility: str = "public-curated",
        result_id: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> ManifestEntry:
        bundle_data = data if data is not None else self.load_bundle(bundle_path)
        _ensure_explorer_input_schema(bundle_data)
        bundle = _parse_bundle(bundle_data)
        rid = result_id or self.result_id_from_bundle(bundle_path, data=bundle_data)

        benchmark = bundle.benchmark.id
        scale_factor = float(bundle.benchmark.scale_factor)
        platform = str(bundle.platform.name)
        run_date = _utc_run_date_from_timestamp(bundle.run.timestamp)
        total_duration_s = float(bundle.run.total_duration_ms) / 1000.0

        query_count = _summary_query_count(bundle)
        failed_query_count = bundle_failed_query_count(bundle_data)

        timings = _query_timings(bundle)
        display_timings = _build_display_timings(timings)
        timing_contract = _bundle_timing_eligibility(bundle_data, bundle, display_timings)
        normalized_cost = _normalized_cost(bundle)
        facet_cost = normalized_cost if _raw_normalized_cost_block(bundle) is not None else None
        environment_facets = _environment_facets(bundle, normalized_cost=facet_cost)
        override = _override_display(bundle_path)
        test_type = _test_type(bundle)
        variant = _variant_info(bundle, bundle_data, bundle_path)
        execution_mode = _execution_mode(bundle)
        translator = _translator_columns(bundle_data, bundle_path, execution_mode)
        hardware = _hardware_columns(bundle_data, bundle_path)
        power_score, power_score_source = _power_score(bundle_data)
        entry = ManifestEntry(
            result_id=rid,
            benchmark=benchmark,
            scale_factor=scale_factor,
            platform=platform,
            platform_id=_platform_id(platform),
            variant_id=variant[0],
            variant_label=variant[1],
            requested_execution_engine=variant[2],
            gateway_name=variant[3],
            gateway_routed=variant[4],
            driver_version=_driver_version(bundle),
            run_date=run_date,
            power_score=power_score,
            throughput_at_size=_throughput_at_size(bundle, bundle_data),
            tpc_di_rps=_tpc_di_rps(bundle_data),
            **_qph_columns(bundle_data, test_type, str(benchmark)),
            load_scope=_load_scope(bundle_data),
            transactional_steps=_transactional_steps(bundle_data),
            stream_count=_stream_count(bundle, test_type),
            total_duration_s=total_duration_s,
            geomean_ms=_geomean_ms(bundle),
            display_geomean_ms=_display_geomean_ms(display_timings),
            query_count=int(query_count),
            logical_query_count=timing_contract.logical_query_count,
            has_display_timing=timing_contract.has_display_timing,
            valid_query_count=timing_contract.valid_query_count,
            missing_query_count=timing_contract.missing_query_count,
            zero_timing_count=timing_contract.zero_timing_count,
            display_exclusion_reason=timing_contract.display_exclusion_reason,
            comparison_exclusion_reason=timing_contract.comparison_exclusion_reason,
            trust_label=trust_label,
            visibility=visibility,
            funding=_funding(bundle),
            platform_version=_platform_version(bundle),
            execution_mode=execution_mode,
            tuning_mode=_tuning_mode(bundle),
            tuning_hash=_tuning_hash(bundle),
            requested_config_hash=_requested_config_hash(bundle),
            applied_ledger_hash=_applied_ledger_hash(bundle),
            tuning_validation_status=_tuning_validation_status(bundle),
            applied_receipt=_applied_receipt(bundle_path, bundle),
            override_rules=override["override_rules"],
            override_evidence=override["override_evidence"],
            override_approver=override["override_approver"],
            override_expires=override["override_expires"],
            query_id_repairs=_query_id_repairs_display(bundle_data),
            tuning_policy_generation=_tuning_policy_generation(bundle),
            template_evidence=_template_evidence(bundle),
            test_type=test_type,
            validation_status=_validation_status(bundle, bundle_data),
            failed_query_count=failed_query_count,
            benchmark_support_status=_benchmark_support_status(canonical_benchmark_slug(str(benchmark))),
            cost_usd=_cost_usd_alias(normalized_cost),
            normalized_cost=normalized_cost,
            deployment_class=environment_facets["deployment_class"],
            cloud_provider=environment_facets["cloud_provider"],
            cloud_region=environment_facets["cloud_region"],
            instance_or_warehouse=environment_facets["instance_or_warehouse"],
            storage_format=environment_facets["storage_format"],
            power_score_source=power_score_source,
            basis_availability=_compute_basis_availability(timings),
            **translator,
            **hardware,
        )
        outcome = corpus_outcome.derive_outcome(
            bundle_data,
            bundle_path,
            validation_status=entry.validation_status,
            failed_query_count=failed_query_count,
        )
        entry = entry.model_copy(
            update=corpus_outcome.corpus_columns(
                outcome,
                bundle_data,
                variant_id=entry.variant_id,
                recorded_observed_engine=bundle.platform.execution_engine.observed,
                validation_status=entry.validation_status,
                failed_query_count=failed_query_count,
            )
        )
        lane_entries, reason = self._ranking_reason(entry, outcome, bundle_data)
        entry = entry.model_copy(
            update={
                "lane_scores": [
                    CorpusLaneScore(
                        lane=lane,
                        score=primary_metric_value(
                            lane_entry,
                            get_ranking_config(
                                canonical_benchmark_slug(benchmark), lane_entry.test_type
                            ).primary_metric,
                        ),
                        score_source=outcome.score_source,
                    )
                    for lane, lane_entry in lane_entries.items()
                ]
            }
        )
        defect_reason = None
        if _sidecar_known_defects(bundle_path):
            reason = KNOWN_DEFECT_RANKING_EXCLUSION
            defect_reason = manifest_known_defect_reason(bundle_path)
        return entry.model_copy(update={"ranking_exclusion_reason": reason, "known_defect_reason": defect_reason})

    def _ranking_reason(
        self, entry: ManifestEntry, outcome: corpus_rule.Outcome, bundle_data: dict[str, Any]
    ) -> tuple[dict[str, ManifestEntry], str | None]:
        lane_entries = {lane: self.lane_entry(entry, lane, bundle_data) for lane in outcome.lanes}
        if not lane_entries:
            return lane_entries, ranking_exclusion_reason(entry) or corpus_outcome.unranked_reason(outcome)
        reasons = [lane_entry.ranking_exclusion_reason for lane_entry in lane_entries.values()]
        return lane_entries, None if None in reasons else reasons[0]

    def lane_entry(self, entry: ManifestEntry, lane: str, bundle_data: dict[str, Any]) -> ManifestEntry:
        phase = corpus_outcome.lane_phase(lane, bundle_data)
        slug = canonical_benchmark_slug(entry.benchmark)
        updates: dict[str, Any] = {"test_type": phase, "ranking_lane": lane, "stream_count": None}
        if phase == THROUGHPUT_PHASE:
            updates["throughput_at_size"] = _throughput_at_size(_parse_bundle(bundle_data), bundle_data)
            updates["stream_count"] = corpus_rule.executed_stream_count(bundle_data)
        if phase == COMBINED_PHASE:
            updates.update(_qph_columns(bundle_data, phase, slug))
        candidate = entry.model_copy(update=updates)
        reason = ranking_exclusion_reason(candidate, get_ranking_config(slug, phase).primary_metric)
        reason = _throughput_stream_exclusion(_parse_bundle(bundle_data), bundle_data, phase, reason)
        reason = _combined_exclusion(bundle_data, phase, reason)
        return candidate.model_copy(update={"ranking_exclusion_reason": reason})

    def lane_entries(self, entry: ManifestEntry, bundle_data: dict[str, Any]) -> list[ManifestEntry]:
        if not entry.corpus_lanes:
            return [entry]
        return [self.lane_entry(entry, lane, bundle_data) for lane in entry.corpus_lanes]

    def to_detail_result(
        self,
        bundle_path: Path,
        result_id: str,
        *,
        trust_label: str = "maintainer-run",
        visibility: str = "public-curated",
        bundle_download_url: str = "",
        data: dict[str, Any] | None = None,
    ) -> DetailResult:
        bundle_data = data if data is not None else self.load_bundle(bundle_path)
        _ensure_explorer_input_schema(bundle_data)
        bundle = _parse_bundle(bundle_data)

        benchmark = bundle.benchmark.id
        scale_factor = float(bundle.benchmark.scale_factor)
        platform = str(bundle.platform.name)
        run_date = _utc_run_date_from_timestamp(bundle.run.timestamp)
        total_duration_s = float(bundle.run.total_duration_ms) / 1000.0
        environment = _detail_environment(bundle, bundle_data, bundle_path)
        stem = bundle_path.stem
        has_plans = _companion_has_captured_plans(bundle_path)
        has_tuning = _has_requested_tuning(bundle) or bundle_path.with_name(f"{stem}.tuning.json").exists()
        override = _override_display(bundle_path)

        timings = _query_timings(bundle)
        display_timings = _build_display_timings(timings)
        query_count = _summary_query_count(bundle)
        timing_contract = _bundle_timing_eligibility(bundle_data, bundle, display_timings)
        normalized_cost = _normalized_cost(bundle)
        test_type = _test_type(bundle)
        variant = _variant_info(bundle, bundle_data, bundle_path)
        resolve_translator_version(bundle_data, bundle_path)
        power_score, power_score_source = _power_score(bundle_data)
        detail = DetailResult(
            result_id=result_id,
            benchmark=benchmark,
            scale_factor=scale_factor,
            platform=platform,
            platform_id=_platform_id(platform),
            variant_id=variant[0],
            variant_label=variant[1],
            requested_execution_engine=variant[2],
            gateway_name=variant[3],
            gateway_routed=variant[4],
            driver_version=_driver_version(bundle),
            run_date=run_date,
            total_duration_s=total_duration_s,
            geomean_ms=_geomean_ms(bundle),
            display_geomean_ms=_display_geomean_ms(display_timings),
            power_score=power_score,
            throughput_at_size=_throughput_at_size(bundle, bundle_data),
            **_qph_columns(bundle_data, test_type, str(benchmark)),
            load_scope=_load_scope(bundle_data),
            transactional_steps=_transactional_steps(bundle_data),
            stream_count=_stream_count(bundle, test_type),
            has_display_timing=timing_contract.has_display_timing,
            logical_query_count=timing_contract.logical_query_count,
            valid_query_count=timing_contract.valid_query_count,
            missing_query_count=timing_contract.missing_query_count,
            zero_timing_count=timing_contract.zero_timing_count,
            display_exclusion_reason=timing_contract.display_exclusion_reason,
            comparison_exclusion_reason=timing_contract.comparison_exclusion_reason,
            environment=environment,
            resource_settings=_resource_settings(platform, bundle_data),
            queries=timings,
            display_timings=display_timings,
            has_plans=has_plans,
            has_tuning=has_tuning,
            bundle_download_url=bundle_download_url,
            trust_label=trust_label,
            visibility=visibility,
            platform_version=_platform_version(bundle),
            execution_mode=_execution_mode(bundle),
            tuning_mode=_tuning_mode(bundle),
            tuning_hash=_tuning_hash(bundle),
            requested_config_hash=_requested_config_hash(bundle),
            applied_ledger_hash=_applied_ledger_hash(bundle),
            tuning_validation_status=_tuning_validation_status(bundle),
            applied_receipt=_applied_receipt(bundle_path, bundle),
            override_rules=override["override_rules"],
            override_evidence=override["override_evidence"],
            override_approver=override["override_approver"],
            override_expires=override["override_expires"],
            query_id_repairs=_query_id_repairs_display(bundle_data),
            tuning_policy_generation=_tuning_policy_generation(bundle),
            template_evidence=_template_evidence(bundle),
            test_type=test_type,
            validation_status=_validation_status(bundle, bundle_data),
            failed_query_count=bundle_failed_query_count(bundle_data),
            cost_usd=_cost_usd_alias(normalized_cost),
            normalized_cost=normalized_cost,
            power_score_source=power_score_source,
            phase_durations=_phase_durations(bundle),
            physical_mechanisms=_physical_mechanisms(bundle),
            physical_rendering_id=_physical_rendering_id(bundle),
            basis_availability=_compute_basis_availability(timings),
        )
        manifest_peer = ManifestEntry(
            result_id=result_id,
            benchmark=benchmark,
            scale_factor=scale_factor,
            platform=platform,
            platform_id=_platform_id(platform),
            driver_version=_driver_version(bundle),
            run_date=run_date,
            power_score=detail.power_score,
            throughput_at_size=detail.throughput_at_size,
            qphh_at_size=detail.qphh_at_size,
            qphds_at_size=detail.qphds_at_size,
            stream_count=detail.stream_count,
            test_type=detail.test_type,
            total_duration_s=total_duration_s,
            geomean_ms=detail.geomean_ms,
            display_geomean_ms=detail.display_geomean_ms,
            query_count=int(query_count),
            logical_query_count=detail.logical_query_count,
            has_display_timing=detail.has_display_timing,
            valid_query_count=detail.valid_query_count,
            missing_query_count=detail.missing_query_count,
            zero_timing_count=detail.zero_timing_count,
            display_exclusion_reason=detail.display_exclusion_reason,
            comparison_exclusion_reason=detail.comparison_exclusion_reason,
            trust_label=trust_label,
            visibility=visibility,
            tuning_mode=detail.tuning_mode,
            tuning_validation_status=detail.tuning_validation_status,
            validation_status=detail.validation_status,
            failed_query_count=detail.failed_query_count,
            compliance_class=detail.compliance_class,
            gateway_routed=detail.gateway_routed,
        )
        outcome = corpus_outcome.derive_outcome(
            bundle_data,
            bundle_path,
            validation_status=detail.validation_status,
            failed_query_count=detail.failed_query_count,
        )
        _, reason = self._ranking_reason(manifest_peer, outcome, bundle_data)
        defect_reason = None
        if _sidecar_known_defects(bundle_path):
            reason = KNOWN_DEFECT_RANKING_EXCLUSION
            defect_reason = manifest_known_defect_reason(bundle_path)
        return detail.model_copy(
            update={
                "ranking_exclusion_reason": reason,
                "known_defect_reason": defect_reason,
                "compliance_class": corpus_outcome.compliance_class(
                    outcome,
                    bundle_data,
                    validation_status=detail.validation_status,
                    failed_query_count=detail.failed_query_count,
                ),
            }
        )


__all__ = ["BundleTransformer"]
