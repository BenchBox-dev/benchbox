from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

TIMING_FIELDS_SCHEMA_VERSION = (2, 4)
QUERY_TIMING_FIELDS = ("request_count", "result_bytes", "platform_timing")
RUN_TIMING_FIELDS = ("timing_method", "net_estimate_status", "platform_timing")
CLIENT_LINK_TIMING_FIELDS = ("probed_at", "platform_timing")

KNOWN_TIMING_METHODS = frozenset({1, 2})
NET_ESTIMATE_MIN_TIMING_METHOD = 2
NETWORKED_ENDPOINT_CLASSES = frozenset({"localhost_port", "remote_host", "cloud_endpoint"})
NET_ESTIMATE_ELIGIBLE_STATUS = "eligible"
NET_ESTIMATE_STATUSES = frozenset(
    {
        "eligible",
        "embedded",
        "endpoint_unknown",
        "timing_method",
        "probe_samples",
        "probe_unverified",
        "floor_suspect",
    }
)
EXTERNAL_SCAN_FIGURES = ("external_scan_bytes", "external_scan_rows", "external_scan_files")
PLATFORM_TIMING_VALID_STATUS = "valid"
PLATFORM_TIMING_REASON_STATUSES = frozenset({"suspect", "unavailable"})
PLATFORM_TIMING_STATUSES = frozenset({PLATFORM_TIMING_VALID_STATUS, *PLATFORM_TIMING_REASON_STATUSES})
PLATFORM_TIMING_DEFINITIONS = frozenset({"server_complete", "includes_fetch"})
PLATFORM_TIMING_FIELDS = frozenset(
    {"source", "requests", "platform_ms", "queue_ms", "compile_ms", "exec_ms", "cache_hit", "status", "reason"}
)
PLATFORM_TIMING_DURATION_FIELDS = ("platform_ms", "queue_ms", "compile_ms", "exec_ms")
PLATFORM_REQUEST_FIELDS = frozenset({"id", "attempt", "kind", "fields"})
PLATFORM_REQUEST_KINDS = frozenset({"query", "begin", "commit", "setup"})
RUN_PLATFORM_TIMING_FIELDS = frozenset({"source", "definition", "coverage"})
THROUGHPUT_LOOKUP_SKIPPED = "skipped during throughput stream to preserve stream timing"


def _is_number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def _is_non_negative_int(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value >= 0


def _non_empty_string(value: Any) -> bool:
    return isinstance(value, str) and value.strip() != ""


def _request_problems(index: int, request: Any) -> list[str]:
    prefix = f"requests[{index}]"
    if not isinstance(request, Mapping):
        return [f"{prefix} must be an object"]
    problems = [f"{prefix} has unknown field {key!r}" for key in sorted(set(request) - PLATFORM_REQUEST_FIELDS)]
    request_id = request.get("id")
    if request_id is not None and not _non_empty_string(request_id):
        problems.append(f"{prefix}.id must be a non-empty string")
    attempt = request.get("attempt")
    if not _is_non_negative_int(attempt) or attempt < 1:
        problems.append(f"{prefix}.attempt must be a positive int")
    kind = request.get("kind")
    if not isinstance(kind, str) or kind not in PLATFORM_REQUEST_KINDS:
        problems.append(f"{prefix}.kind must be one of {sorted(PLATFORM_REQUEST_KINDS)}")
    fields = request.get("fields")
    if not isinstance(fields, Mapping):
        problems.append(f"{prefix}.fields must be an object")
    else:
        for name, value in fields.items():
            if not isinstance(name, str):
                problems.append(f"{prefix}.fields keys must be strings")
            elif value is not None and not isinstance(value, bool) and not _is_number(value):
                problems.append(f"{prefix}.fields.{name} must be a finite number, boolean or null")
            elif _is_number(value) and value < 0:
                problems.append(f"{prefix}.fields.{name} must be non-negative, got {value!r}")
    return problems


def platform_timing_problems(value: Any) -> list[str]:
    if not isinstance(value, Mapping):
        return ["must be an object"]
    problems = [f"has unknown field {key!r}" for key in sorted(set(value) - PLATFORM_TIMING_FIELDS)]
    status = value.get("status")
    if not isinstance(status, str) or status not in PLATFORM_TIMING_STATUSES:
        problems.append(f"status must be one of {sorted(PLATFORM_TIMING_STATUSES)}, got {status!r}")
    source = value.get("source")
    if source is not None and not _non_empty_string(source):
        problems.append("source must be a non-empty string")
    for key in PLATFORM_TIMING_DURATION_FIELDS:
        duration = value.get(key)
        if duration is not None and (not _is_number(duration) or duration < 0):
            problems.append(f"{key} must be a non-negative finite number, got {duration!r}")
    if status == PLATFORM_TIMING_VALID_STATUS and value.get("platform_ms") is None:
        problems.append("status 'valid' requires platform_ms")
    reason = value.get("reason")
    if isinstance(status, str) and status in PLATFORM_TIMING_REASON_STATUSES and not _non_empty_string(reason):
        problems.append(f"status {status!r} requires a reason")
    elif reason is not None and not _non_empty_string(reason):
        problems.append("reason must be a non-empty string")
    cache_hit = value.get("cache_hit")
    if cache_hit is not None and not isinstance(cache_hit, bool):
        problems.append("cache_hit must be a boolean")
    requests = value.get("requests")
    if requests is not None:
        if not isinstance(requests, list):
            problems.append("requests must be a list")
        else:
            for index, request in enumerate(requests):
                problems.extend(_request_problems(index, request))
    return problems


def run_timing_problems(run: Mapping[str, Any]) -> list[str]:
    problems: list[str] = []
    timing_method = run.get("timing_method")
    if timing_method is not None and (type(timing_method) is not int or timing_method not in KNOWN_TIMING_METHODS):
        problems.append(f"timing_method must be one of {sorted(KNOWN_TIMING_METHODS)}, got {timing_method!r}")
    net_estimate_status = run.get("net_estimate_status")
    if net_estimate_status is not None and (
        not isinstance(net_estimate_status, str) or net_estimate_status not in NET_ESTIMATE_STATUSES
    ):
        problems.append(
            f"net_estimate_status must be one of {sorted(NET_ESTIMATE_STATUSES)}, got {net_estimate_status!r}"
        )
    platform_timing = run.get("platform_timing")
    if platform_timing is None:
        return problems
    if not isinstance(platform_timing, Mapping):
        return [*problems, "platform_timing must be an object"]
    problems.extend(
        f"platform_timing has unknown field {key!r}"
        for key in sorted(set(platform_timing) - RUN_PLATFORM_TIMING_FIELDS)
    )
    if not _non_empty_string(platform_timing.get("source")):
        problems.append("platform_timing.source must be a non-empty string")
    definition = platform_timing.get("definition")
    if not isinstance(definition, str) or definition not in PLATFORM_TIMING_DEFINITIONS:
        problems.append(
            f"platform_timing.definition must be one of {sorted(PLATFORM_TIMING_DEFINITIONS)}, got {definition!r}"
        )
    coverage = platform_timing.get("coverage")
    if not _is_number(coverage) or not 0 <= coverage <= 1:
        problems.append(f"platform_timing.coverage must be a number from 0 to 1, got {coverage!r}")
    return problems


def net_estimate_problems(payload: Mapping[str, Any]) -> list[str]:
    run = payload.get("run")
    if not isinstance(run, Mapping) or run.get("net_estimate_status") != NET_ESTIMATE_ELIGIBLE_STATUS:
        return []
    problems: list[str] = []
    timing_method = run.get("timing_method")
    if type(timing_method) is not int or timing_method < NET_ESTIMATE_MIN_TIMING_METHOD:
        problems.append(
            f"net_estimate_status 'eligible' requires timing_method {NET_ESTIMATE_MIN_TIMING_METHOD} or later, "
            f"got {timing_method!r}"
        )
    platform = payload.get("platform")
    deployment = platform.get("deployment") if isinstance(platform, Mapping) else None
    endpoint_class = deployment.get("endpoint_class") if isinstance(deployment, Mapping) else None
    if endpoint_class not in NETWORKED_ENDPOINT_CLASSES:
        problems.append(
            f"net_estimate_status 'eligible' requires platform.deployment.endpoint_class in "
            f"{sorted(NETWORKED_ENDPOINT_CLASSES)}, got {endpoint_class!r}"
        )
    return problems


def client_link_timing_problems(client_link: Any) -> list[str]:
    if not isinstance(client_link, Mapping):
        return []
    problems: list[str] = []
    probed_at = client_link.get("probed_at")
    if probed_at is not None and not _non_empty_string(probed_at):
        problems.append("probed_at must be a non-empty string")
    platform_timing = client_link.get("platform_timing")
    if platform_timing is not None:
        problems.extend(f"platform_timing {problem}" for problem in platform_timing_problems(platform_timing))
    return problems


def _requires_request_fields(query: Mapping[str, Any]) -> bool:
    return query.get("status") == "SUCCESS" and query.get("test_type") != "maintenance"


def required_timing_problems(payload: Mapping[str, Any]) -> list[str]:
    problems: list[str] = []
    run = payload.get("run")
    run = run if isinstance(run, Mapping) else {}
    timing_method = run.get("timing_method")
    if timing_method is None:
        problems.append("run.timing_method is required in schema 2.4")
    if run.get("net_estimate_status") is None:
        problems.append("run.net_estimate_status is required in schema 2.4")
    queries = payload.get("queries")
    queries = [query for query in queries if isinstance(query, Mapping)] if isinstance(queries, list) else []
    if type(timing_method) is int and timing_method >= NET_ESTIMATE_MIN_TIMING_METHOD:
        for index, query in enumerate(queries):
            if not _requires_request_fields(query):
                continue
            for key in ("request_count", "result_bytes"):
                if query.get(key) is None:
                    problems.append(f"queries[{index}].{key} is required when run.timing_method is {timing_method}")
    if any(query.get("platform_timing") is not None for query in queries) and run.get("platform_timing") is None:
        problems.append("run.platform_timing is required when queries carry platform_timing")
    return problems


def bundle_timing_field_paths(payload: Mapping[str, Any]) -> list[str]:
    paths: list[str] = []
    run = payload.get("run")
    if isinstance(run, Mapping):
        paths.extend(f"run.{key}" for key in RUN_TIMING_FIELDS if key in run)
    environment = payload.get("environment")
    client_link = environment.get("client_link") if isinstance(environment, Mapping) else None
    if isinstance(client_link, Mapping):
        paths.extend(f"environment.client_link.{key}" for key in CLIENT_LINK_TIMING_FIELDS if key in client_link)
    queries = payload.get("queries")
    if isinstance(queries, list):
        for index, query in enumerate(queries):
            if isinstance(query, Mapping):
                paths.extend(f"queries[{index}].{key}" for key in QUERY_TIMING_FIELDS if key in query)
    return paths


def supports_timing_fields(version_tuple: tuple[int, ...] | None) -> bool:
    return version_tuple is not None and version_tuple >= TIMING_FIELDS_SCHEMA_VERSION


__all__ = [
    "CLIENT_LINK_TIMING_FIELDS",
    "KNOWN_TIMING_METHODS",
    "NETWORKED_ENDPOINT_CLASSES",
    "NET_ESTIMATE_ELIGIBLE_STATUS",
    "NET_ESTIMATE_MIN_TIMING_METHOD",
    "NET_ESTIMATE_STATUSES",
    "PLATFORM_TIMING_DEFINITIONS",
    "PLATFORM_TIMING_REASON_STATUSES",
    "PLATFORM_TIMING_STATUSES",
    "PLATFORM_TIMING_VALID_STATUS",
    "QUERY_TIMING_FIELDS",
    "RUN_TIMING_FIELDS",
    "TIMING_FIELDS_SCHEMA_VERSION",
    "bundle_timing_field_paths",
    "client_link_timing_problems",
    "net_estimate_problems",
    "platform_timing_problems",
    "required_timing_problems",
    "run_timing_problems",
    "supports_timing_fields",
]
