from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from benchbox.core.results.environment import (
    ENGINE_OUTSIDE_BENCHBOX,
    HOST_LOAD_SAMPLE_FIELD_TYPES,
    QUERY_PHASE_TOO_SHORT,
)
from benchbox.core.results.provenance import PLAN_TIERS, VENDOR_PROVENANCE_FIELDS
from benchbox.core.results.query_execution import (
    ROW_COUNT_VALIDATION_BOUND_MAX_CHARS,
    ROW_COUNT_VALIDATION_CHECKS,
    ROW_COUNT_VALIDATION_FIELDS,
    ROW_COUNT_VALIDATION_MESSAGE_MAX_CHARS,
    ROW_COUNT_VALIDATION_REQUIRED_FIELDS,
    ROW_COUNT_VALIDATION_STATUSES,
    ROW_COUNT_VALIDATION_STREAM_FIELDS,
    STREAM_CHECKS_BENCHMARKS,
    STREAM_CHECKS_REFERENCE_FIELDS,
)
from benchbox.core.results.query_status import (
    EXPECTED_STATEMENT_COUNTS,
    MAX_RUN_LEAD_SECONDS,
    QUALIFICATION_ERROR_STATUS as ERROR,
    QUALIFICATION_FAILED_STATUS as FAILED,
    QUALIFICATION_PASSED_STATUS as PASSED,
    RECEIPT_KEYS,
)
from benchbox.core.results.query_workload_policy import (
    VECTOR_SEARCH_POSTGRESQL_BACKEND,
    VECTOR_SEARCH_Q5_DUCKDB_PATTERN,
    VECTOR_SEARCH_Q5_PGVECTOR_PATTERN,
    VECTOR_SEARCH_Q5_QUERY_ID,
    VECTOR_SEARCH_Q5_REVISION_HNSW,
    VECTOR_SEARCH_Q5_REVISION_PGVECTOR_HNSW,
)
from benchbox.core.results.schema import SchemaV2Validator
from benchbox.core.results.schema_policy import (
    CURRENT_SCHEMA_VERSION,
    KNOWN_SCHEMA_V2_VERSIONS,
    MAINTENANCE_TEST_END,
    supports_benchbox_build,
    supports_capture_and_vendor_fields,
    supports_hnsw_settings_revision,
    supports_native_tpcdi_source,
    supports_qualification_receipt,
    supports_round_trip_timing_fields,
    supports_row_count_validation,
    supports_run_timeout_marker,
    supports_stream_checks,
    supports_throughput_test_2_start,
    supports_tpcdi_block,
    supports_tpcdi_etl_platform,
    supports_tpcdi_executed_audit,
    supports_two_run_tpch,
    supports_vector_recall_cohort,
    supports_vector_search_metrics,
)
from benchbox.core.results.timing_fields import (
    CLIENT_LINK_TIMING_FIELDS,
    KNOWN_TIMING_METHODS,
    NET_ESTIMATE_ELIGIBLE_STATUS,
    NET_ESTIMATE_MIN_TIMING_METHOD,
    NET_ESTIMATE_STATUSES,
    NETWORKED_ENDPOINT_CLASSES,
    PLATFORM_REQUEST_KINDS,
    PLATFORM_TIMING_DEFINITIONS,
    PLATFORM_TIMING_DURATION_FIELDS,
    PLATFORM_TIMING_FIELDS,
    PLATFORM_TIMING_REASON_STATUSES,
    PLATFORM_TIMING_STATUSES,
    PLATFORM_TIMING_VALID_STATUS,
    QUERY_TIMING_FIELDS,
    RUN_PLATFORM_TIMING_FIELDS,
    RUN_TIMING_FIELDS,
)
from benchbox.core.results.vector_search_evidence import (
    DUCKDB_OPERATOR,
    DUCKDB_PLATFORM_NAME,
    POSTGRESQL_INDEX_METHOD,
    POSTGRESQL_INDEX_OPCLASS,
    POSTGRESQL_OPERATOR,
    POSTGRESQL_PLATFORM_NAME,
    RECALL_PROBES,
)
from benchbox.core.tpc_spec import SEED_SOURCE_LOAD_END_TIME

SCHEMA_ID = "https://benchbox.dev/schemas/result-bundle-2.schema.json"
JSON_SCHEMA_DIALECT = "https://json-schema.org/draft/2020-12/schema"
SCHEMA_FILE_NAME = "result-bundle.schema.json"
DEFAULT_OUTPUT = Path(__file__).resolve().parents[3] / "quality" / SCHEMA_FILE_NAME

COMPATIBILITY_PROMISE = (
    "Compatibility promise for major version 2. Within major version 2 the schema changes only in ways that keep "
    "every bundle that was valid under an earlier 2.x version valid: new optional keys, new optional blocks, and "
    "new enum values on fields that consumers are told to treat as open. Such a change raises the minor version "
    "(2.5 to 2.6) and is published at this same URL. A change that removes or renames a required key, changes the "
    "type of an existing key, narrows an accepted value set, or changes the meaning of an existing key requires "
    "major version 3, which is published at a new URL with a 3 in its name; this URL keeps serving major version 2. "
    "Consumers of major version 2 must ignore keys they do not recognise and must not rely on key order."
)

VALIDATOR_ONLY_RULES = (
    "Checks the BenchBox validator (SchemaV2Validator) enforces that JSON Schema cannot express and that this "
    "schema therefore omits: row_count_validation.actual must equal the query's rows, and a PASSED "
    "row_count_validation with an integer expected must have equal expected and actual (both compare two values "
    "in the instance); the validator matches row_count_validation.status case-insensitively while this schema "
    "lists only the normalised upper-case form; JSON Schema cannot tell 2 from 2.0, while the validator rejects a "
    "float for run.timing_method (including the net-estimate check), request_count, result_bytes and "
    "platform_timing.requests[].attempt; row_count_validation.expected and actual are the reverse, because the "
    "validator also coerces integral floats and numeric strings while this schema requires JSON integers; the "
    "vendor publication rules over provenance (a free or trial plan_tier or any preview_features entry needs "
    "vendor_permission, preview_features are refused outright for Databricks, self_run must not be false for "
    "BigQuery, vendor_notice needs sent_on and reference on the platforms whose terms require notice) depend on "
    "the platform name and are enforced by the validator only."
)

_NON_EMPTY_STRING = {"type": "string", "pattern": "\\S"}
_NON_NEGATIVE_NUMBER = {"type": "number", "minimum": 0}
_NON_NEGATIVE_INT = {"type": "integer", "minimum": 0}


def _requires(name: str, rule: dict[str, Any]) -> dict[str, Any]:
    return {"required": [name], "properties": {name: rule}}


def _version_in(versions: list[str]) -> dict[str, Any]:
    listed = {"enum": versions}
    return {
        "anyOf": [
            _requires("result_schema_version", listed),
            {"not": {"required": ["result_schema_version"]}, **_requires("version", listed)},
        ]
    }


def _versions_where(predicate: Any) -> list[str]:
    return [version for version in KNOWN_SCHEMA_V2_VERSIONS if predicate(version)]


def _object(required: tuple[str, ...], properties: dict[str, Any], *, closed: bool = False) -> dict[str, Any]:
    block: dict[str, Any] = {"type": "object"}
    if required:
        block["required"] = list(required)
    if properties:
        block["properties"] = properties
    if closed:
        block["additionalProperties"] = False
    return block


def _nullable(schema: dict[str, Any]) -> dict[str, Any]:
    return {"anyOf": [schema, {"type": "null"}]}


def _platform_timing_schema() -> dict[str, Any]:
    durations = {name: _nullable(_NON_NEGATIVE_NUMBER) for name in PLATFORM_TIMING_DURATION_FIELDS}
    request = _object(
        ("attempt", "kind", "fields"),
        {
            "id": _nullable(_NON_EMPTY_STRING),
            "attempt": {"type": "integer", "minimum": 1},
            "kind": {"enum": sorted(PLATFORM_REQUEST_KINDS)},
            "fields": {
                "type": "object",
                "additionalProperties": {"type": ["number", "boolean", "null"]},
            },
        },
        closed=True,
    )
    properties = {
        "source": _nullable(_NON_EMPTY_STRING),
        "requests": _nullable({"type": "array", "items": request}),
        "cache_hit": _nullable({"type": "boolean"}),
        "status": {"enum": sorted(PLATFORM_TIMING_STATUSES)},
        "reason": _nullable(_NON_EMPTY_STRING),
        **durations,
    }
    assert set(properties) == set(PLATFORM_TIMING_FIELDS)
    block = _object(("status",), properties, closed=True)
    block["allOf"] = [
        {
            "if": {"required": ["status"], "properties": {"status": {"const": PLATFORM_TIMING_VALID_STATUS}}},
            "then": {"required": ["platform_ms"], "properties": {"platform_ms": _NON_NEGATIVE_NUMBER}},
        },
        {
            "if": {"required": ["status"], "properties": {"status": {"enum": sorted(PLATFORM_TIMING_REASON_STATUSES)}}},
            "then": {"required": ["reason"], "properties": {"reason": _NON_EMPTY_STRING}},
        },
    ]
    return block


def _run_platform_timing_schema() -> dict[str, Any]:
    properties = {
        "source": _NON_EMPTY_STRING,
        "definition": {"enum": sorted(PLATFORM_TIMING_DEFINITIONS)},
        "coverage": {"type": "number", "minimum": 0, "maximum": 1},
    }
    assert set(properties) == set(RUN_PLATFORM_TIMING_FIELDS)
    return _object(tuple(properties), properties, closed=True)


def _run_schema(validator: type[SchemaV2Validator]) -> dict[str, Any]:
    return _object(
        validator.RUN_REQUIRED,
        {
            "timing_method": {"enum": sorted(KNOWN_TIMING_METHODS)},
            "net_estimate_status": {"enum": sorted(NET_ESTIMATE_STATUSES)},
            "platform_timing": _nullable(_run_platform_timing_schema()),
        },
    )


def _row_count_validation_schema() -> dict[str, Any]:
    properties = {
        "status": {"enum": sorted(ROW_COUNT_VALIDATION_STATUSES)},
        "expected": _nullable(_NON_NEGATIVE_INT),
        "actual": _nullable(_NON_NEGATIVE_INT),
        "error": {"type": "string", "maxLength": ROW_COUNT_VALIDATION_MESSAGE_MAX_CHARS},
        "warning": {"type": "string", "maxLength": ROW_COUNT_VALIDATION_MESSAGE_MAX_CHARS},
        "check": {"enum": sorted(ROW_COUNT_VALIDATION_CHECKS)},
        "bound": {"type": "string", "minLength": 1, "maxLength": ROW_COUNT_VALIDATION_BOUND_MAX_CHARS},
        "seed": _nullable(_NON_NEGATIVE_INT),
        "streams_index": _nullable(_NON_NEGATIVE_INT),
    }
    assert set(properties) == set(ROW_COUNT_VALIDATION_FIELDS)
    schema = _object(tuple(sorted(ROW_COUNT_VALIDATION_REQUIRED_FIELDS)), properties, closed=True)
    schema["dependentRequired"] = {"check": ["bound"], "bound": ["check"]}
    return schema


def _qualification_schema() -> dict[str, Any]:
    statement = _object(
        ("statement", "verdict"),
        {"statement": _NON_EMPTY_STRING, "verdict": _NON_EMPTY_STRING},
    )
    return _object(
        tuple(sorted(RECEIPT_KEYS)),
        {
            "benchmark": {"enum": sorted(EXPECTED_STATEMENT_COUNTS)},
            "status": {"enum": [PASSED, FAILED, ERROR]},
            "specification": _object((), {}),
            "parameters": _object((), {}),
            "answers": _object((), {}),
            "templates": _object((), {}),
            "generator": _object((), {}),
            "totals": _object((), {}),
            "expected_statements": {"type": "array", "items": _NON_EMPTY_STRING},
            "statements": {"type": "array", "items": statement},
            "started_at": _NON_EMPTY_STRING,
            "ended_at": _NON_EMPTY_STRING,
            "database": _object(("name", "scale_factor"), {"name": _NON_EMPTY_STRING, "scale_factor": {"const": 1}}),
            "identity": _object(("platform",), {"platform": _NON_EMPTY_STRING}),
            "run": _object(
                ("id", "timestamp", "load_started_at", "lead_seconds"),
                {
                    "id": _NON_EMPTY_STRING,
                    "timestamp": _NON_EMPTY_STRING,
                    "load_started_at": _NON_EMPTY_STRING,
                    "lead_seconds": {"type": "number", "minimum": 0, "maximum": MAX_RUN_LEAD_SECONDS},
                },
            ),
        },
        closed=True,
    )


def _validation_schema() -> dict[str, Any]:
    sha256 = {"type": "string", "pattern": "^[0-9a-f]{64}$"}
    reference = _object(
        tuple(sorted(STREAM_CHECKS_REFERENCE_FIELDS)),
        {
            "benchmark": {"enum": sorted(STREAM_CHECKS_BENCHMARKS)},
            "scale_factor": {"type": "number", "exclusiveMinimum": 0},
            "file": _NON_EMPTY_STRING,
            "sha256": sha256,
            "data_stamp": sha256,
            "query_generation_hash": sha256,
            "sample_draws": {"type": "integer", "minimum": 1},
        },
        closed=True,
    )
    stream_checks = _object(
        ("references", "checks"),
        {
            "references": {"type": "array", "items": reference},
            "checks": {
                "type": "object",
                "propertyNames": {"enum": sorted(ROW_COUNT_VALIDATION_CHECKS)},
                "additionalProperties": {"type": "integer", "minimum": 1},
            },
        },
        closed=True,
    )
    return {
        **_object((), {"stream_checks": stream_checks, "qualification": _qualification_schema()}, closed=True),
        "minProperties": 1,
    }


def _query_schema() -> dict[str, Any]:
    return _object(
        (),
        {
            "request_count": _nullable(_NON_NEGATIVE_INT),
            "result_bytes": _nullable(_NON_NEGATIVE_INT),
            "platform_timing": _nullable(_platform_timing_schema()),
            "row_count_validation": _nullable(_row_count_validation_schema()),
            "run": {"const": 2},
        },
    )


def _host_load_sample_schema() -> dict[str, Any]:
    properties: dict[str, Any] = {}
    for name, types in HOST_LOAD_SAMPLE_FIELD_TYPES.items():
        member: dict[str, Any] = {"type": list(types)}
        if "array" in types:
            member["items"] = {"type": "number"}
        properties[name] = member
    return _object(tuple(HOST_LOAD_SAMPLE_FIELD_TYPES), properties, closed=True)


def _environment_schema() -> dict[str, Any]:
    host_load = _object(("start", "end"), {point: _host_load_sample_schema() for point in ("start", "end")})
    client_link = _object(
        (),
        {
            "probed_at": _nullable(_NON_EMPTY_STRING),
            "platform_timing": _nullable(_platform_timing_schema()),
        },
    )
    query_phase_cpu = {
        "duration_seconds": _NON_NEGATIVE_NUMBER,
        "machine_cpu_seconds": _NON_NEGATIVE_NUMBER,
        "benchbox_cpu_seconds": _NON_NEGATIVE_NUMBER,
        "other_programs_cores": _nullable(_NON_NEGATIVE_NUMBER),
        "unknown_reason": {"enum": [None, ENGINE_OUTSIDE_BENCHBOX, QUERY_PHASE_TOO_SHORT]},
    }
    return _object(
        (),
        {
            "host_load": host_load,
            "client_link": client_link,
            "query_phase_cpu": _object(tuple(query_phase_cpu), query_phase_cpu, closed=True),
        },
    )


def _execution_schema() -> dict[str, Any]:
    timeout = _object(
        ("timeout_seconds", "phase"),
        {
            "timeout_seconds": {"type": "integer", "minimum": 1},
            "phase": {"type": "string", "minLength": 1},
            "query_id": {"type": "string", "minLength": 1},
        },
        closed=True,
    )
    category_counts = {"type": "object", "additionalProperties": {"type": "integer", "minimum": 1}}
    skip_summary = _object(
        ("executed_total", "skipped_total", "executed_by_category", "skipped_by_category"),
        {
            "executed_total": {"type": "integer", "minimum": 0},
            "skipped_total": {"type": "integer", "minimum": 1},
            "executed_by_category": category_counts,
            "skipped_by_category": category_counts,
        },
    )
    return _object(
        (),
        {
            "benchbox_build": {"enum": ["release", "development"]},
            "dataframe_skip_summary": skip_summary,
            "config_capture": {"type": "integer", "minimum": 1},
            "timeout": timeout,
            "paired_diagnostics": {"type": "object", "minProperties": 1},
            "sampling": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "required": ["query_id", "iteration", "status"],
                    "additionalProperties": False,
                    "properties": {
                        "query_id": {"type": "string", "pattern": "^sampling_"},
                        "iteration": {"type": "integer", "minimum": 1},
                        "status": {"type": "string"},
                        "elapsed_ms": {"type": "number", "minimum": 0},
                        "avg_price": {"type": ["number", "null"]},
                        "cache_hit": {"type": "boolean"},
                        **{
                            name: {"type": "integer", "minimum": 0}
                            for name in (
                                "sampled_rows",
                                "flag_a",
                                "flag_n",
                                "flag_r",
                                "bytes_processed",
                                "bytes_billed",
                                "bytes_scanned",
                                "rows_scanned",
                                "slot_ms",
                            )
                        },
                    },
                },
            },
            "seed_source": {"enum": [SEED_SOURCE_LOAD_END_TIME]},
        },
    )


def _provenance_schema() -> dict[str, Any]:
    properties: dict[str, Any] = {
        "plan_tier": {"enum": list(PLAN_TIERS)},
        "preview_features": {"type": "array", "items": _NON_EMPTY_STRING},
        "vendor_permission": _NON_EMPTY_STRING,
        "vendor_notice": _object(
            (),
            {
                "sent_on": {"type": "string", "pattern": "^\\d{4}-\\d{2}-\\d{2}$"},
                "reference": _NON_EMPTY_STRING,
            },
        ),
        "self_run": {"type": "boolean"},
    }
    assert set(properties) == set(VENDOR_PROVENANCE_FIELDS)
    return _object((), properties)


def _forbid_keys(keys: tuple[str, ...], *, under: str | None = None) -> dict[str, Any]:
    forbidden = {"not": {"anyOf": [{"required": [key]} for key in keys]}}
    if under is None:
        return forbidden
    return {"properties": {under: forbidden}}


def _unsupported_gate(supported: Any, then: dict[str, Any]) -> list[dict[str, Any]]:
    versions = _versions_where(lambda version: not supported(version))
    return [{"if": _version_in(versions), "then": then}] if versions else []


def _vector_search_version_gates() -> list[dict[str, Any]]:
    forbidden = {"properties": {"benchmark": _forbid_keys(("vector_search",))}}
    return _unsupported_gate(supports_vector_search_metrics, forbidden)


def _q5_revision(rule: dict[str, Any], *, optional: bool = False) -> dict[str, Any]:
    revisions = {"type": "object", **_requires(VECTOR_SEARCH_Q5_QUERY_ID, rule)}
    if optional:
        return _requires("benchmark", {"properties": {"query_revisions": revisions}})
    return _requires("benchmark", _requires("query_revisions", revisions))


def _vector_platform(name: str) -> dict[str, Any]:
    pattern = "".join(f"[{c.upper()}{c}]" for c in name)
    return _requires("platform", _requires("name", {"type": "string", "pattern": rf"^\s*{pattern}\s*$"}))


def _vector_search_pair_gates() -> list[dict[str, Any]]:
    has_backend = {
        "properties": {
            "benchmark": {
                "required": ["vector_search"],
                "properties": {"vector_search": {"required": ["backend"]}},
            }
        },
        "required": ["benchmark"],
    }
    has_pgvector_revision = _q5_revision({"type": "string", "pattern": VECTOR_SEARCH_Q5_PGVECTOR_PATTERN})
    has_cohort = {
        "properties": {
            "benchmark": {
                "required": ["vector_search"],
                "properties": {"vector_search": {"required": ["recall_probes"]}},
            }
        },
        "required": ["benchmark"],
    }
    has_vector_block = {
        "properties": {"benchmark": {"required": ["vector_search"]}},
        "required": ["benchmark"],
    }
    duckdb_evidence = {"allOf": [has_vector_block, {"not": has_backend}]}
    duckdb_revision = _q5_revision({"type": "string", "pattern": VECTOR_SEARCH_Q5_DUCKDB_PATTERN}, optional=True)
    return [
        *_unsupported_gate(supports_vector_recall_cohort, {"not": {"anyOf": [has_backend, has_cohort]}}),
        {
            "if": {
                "allOf": [
                    has_vector_block,
                    {"not": has_cohort},
                    {"not": _version_in(_versions_where(lambda version: not supports_vector_recall_cohort(version)))},
                ]
            },
            "then": False,
        },
        *_unsupported_gate(
            supports_hnsw_settings_revision,
            {"if": has_backend, "then": _q5_revision({"const": VECTOR_SEARCH_Q5_REVISION_PGVECTOR_HNSW})},
        ),
        *_unsupported_gate(
            supports_hnsw_settings_revision,
            {"if": duckdb_evidence, "then": _q5_revision({"const": VECTOR_SEARCH_Q5_REVISION_HNSW}, optional=True)},
        ),
        {"if": has_backend, "then": {"allOf": [has_pgvector_revision, _vector_platform(POSTGRESQL_PLATFORM_NAME)]}},
        {"if": duckdb_evidence, "then": {"allOf": [duckdb_revision, _vector_platform(DUCKDB_PLATFORM_NAME)]}},
    ]


def _tpcdi_version_gates() -> list[dict[str, Any]]:
    digen_only = {"properties": {"source": {"properties": {"provider": {"const": "digen"}}}}}
    audit_receipt = ("executed_sql_sha256",)

    def audit_gate(rule: dict[str, Any]) -> dict[str, Any]:
        return {"properties": {"benchmark": {"properties": {"tpcdi": {"properties": {"audit": rule}}}}}}

    return [
        *_unsupported_gate(supports_tpcdi_executed_audit, audit_gate(_forbid_keys(audit_receipt))),
        *_unsupported_gate(
            lambda version: not supports_tpcdi_executed_audit(version), audit_gate({"required": list(audit_receipt)})
        ),
        *_unsupported_gate(supports_tpcdi_block, {"properties": {"benchmark": _forbid_keys(("tpcdi",))}}),
        *_unsupported_gate(
            supports_native_tpcdi_source, {"properties": {"benchmark": {"properties": {"tpcdi": digen_only}}}}
        ),
        *_unsupported_gate(
            supports_tpcdi_etl_platform,
            {
                "properties": {
                    "benchmark": {"properties": {"tpcdi": {"properties": {"etl": _forbid_keys(("platform",))}}}}
                }
            },
        ),
    ]


def _execution_key_gates() -> list[dict[str, Any]]:
    return [
        *_unsupported_gate(supports_run_timeout_marker, {"properties": {"execution": _forbid_keys(("timeout",))}}),
        *_unsupported_gate(supports_benchbox_build, {"properties": {"execution": _forbid_keys(("benchbox_build",))}}),
        *_unsupported_gate(
            supports_throughput_test_2_start,
            {"properties": {"summary": _forbid_keys(("throughput_test_2_start",), under="tpc_metrics")}},
        ),
    ]


def _version_gates() -> list[dict[str, Any]]:
    without_row_count = _versions_where(lambda v: not supports_row_count_validation(v))
    without_timing = _versions_where(lambda v: not supports_round_trip_timing_fields(v))
    without_capture = _versions_where(lambda v: not supports_capture_and_vendor_fields(v))
    without_stream_checks = _versions_where(lambda v: not supports_stream_checks(v))
    with_timing = _versions_where(supports_round_trip_timing_fields)
    gates: list[dict[str, Any]] = []
    if without_row_count:
        gates.append(
            {
                "if": _version_in(without_row_count),
                "then": {
                    "properties": {
                        "queries": {"items": {"not": {"required": ["row_count_validation"]}}},
                    }
                },
            }
        )
    if without_timing:
        gates.append(
            {
                "if": _version_in(without_timing),
                "then": {
                    "properties": {
                        "run": _forbid_keys(RUN_TIMING_FIELDS),
                        "queries": {"items": _forbid_keys(QUERY_TIMING_FIELDS)},
                        "environment": _forbid_keys(CLIENT_LINK_TIMING_FIELDS, under="client_link"),
                    }
                },
            }
        )
    if without_capture:
        gates.append(
            {
                "if": _version_in(without_capture),
                "then": {
                    "properties": {
                        "execution": _forbid_keys(("config_capture",)),
                        "provenance": _forbid_keys(VENDOR_PROVENANCE_FIELDS),
                    }
                },
            }
        )
    if without_stream_checks:
        gates.append(
            {
                "if": _version_in(without_stream_checks),
                "then": {
                    "properties": {
                        "queries": {
                            "items": {
                                "properties": {
                                    "row_count_validation": _forbid_keys(
                                        tuple(sorted(ROW_COUNT_VALIDATION_STREAM_FIELDS))
                                    )
                                }
                            }
                        },
                    },
                    **_forbid_keys(("validation",)),
                },
            }
        )
    gates += _unsupported_gate(supports_qualification_receipt, _forbid_keys(("qualification",), under="validation"))
    gates += _unsupported_gate(
        supports_two_run_tpch,
        {
            "properties": {
                "queries": {"items": _forbid_keys(("run",))},
                "phases": _forbid_keys(("power_test_2",)),
                "summary": _forbid_keys(("reported_run",), under="tpc_metrics"),
            }
        },
    )
    gates += _execution_key_gates()
    gates += _tpcdi_version_gates() + _vector_search_version_gates() + _vector_search_pair_gates()
    if with_timing:
        networked_request_fields = {
            "if": {
                "required": ["status"],
                "properties": {
                    "status": {"const": "SUCCESS"},
                    "test_type": {"not": {"const": "maintenance"}},
                },
            },
            "then": {
                "properties": {
                    "request_count": _NON_NEGATIVE_INT,
                    "result_bytes": _NON_NEGATIVE_INT,
                },
                "required": ["request_count", "result_bytes"],
            },
        }
        gates.append(
            {
                "if": _version_in(with_timing),
                "then": {
                    "properties": {
                        "run": {
                            "required": ["timing_method", "net_estimate_status"],
                            "properties": {
                                "timing_method": {"enum": sorted(KNOWN_TIMING_METHODS)},
                                "net_estimate_status": {"enum": sorted(NET_ESTIMATE_STATUSES)},
                            },
                        }
                    },
                    "allOf": [
                        {
                            "if": {
                                "required": ["queries"],
                                "properties": {
                                    "queries": {
                                        "contains": {
                                            "required": ["platform_timing"],
                                            "properties": {"platform_timing": {"type": "object"}},
                                        }
                                    }
                                },
                            },
                            "then": {
                                "properties": {
                                    "run": {
                                        "required": ["platform_timing"],
                                        "properties": {"platform_timing": {"type": "object"}},
                                    }
                                }
                            },
                        },
                        {
                            "if": {
                                "properties": {
                                    "run": {
                                        "required": ["timing_method"],
                                        "properties": {"timing_method": {"minimum": NET_ESTIMATE_MIN_TIMING_METHOD}},
                                    }
                                }
                            },
                            "then": {"properties": {"queries": {"items": networked_request_fields}}},
                        },
                    ],
                },
            }
        )
    return gates


def _net_estimate_gate() -> dict[str, Any]:
    return {
        "if": {
            "required": ["run"],
            "properties": {
                "run": {
                    "required": ["net_estimate_status"],
                    "properties": {"net_estimate_status": {"const": NET_ESTIMATE_ELIGIBLE_STATUS}},
                }
            },
        },
        "then": {
            "required": ["platform"],
            "properties": {
                "run": {
                    "required": ["timing_method"],
                    "properties": {"timing_method": {"type": "integer", "minimum": NET_ESTIMATE_MIN_TIMING_METHOD}},
                },
                "platform": {
                    "required": ["deployment"],
                    "properties": {
                        "deployment": {
                            "type": "object",
                            "required": ["endpoint_class"],
                            "properties": {"endpoint_class": {"enum": sorted(NETWORKED_ENDPOINT_CLASSES)}},
                        }
                    },
                },
            },
        },
    }


def _version_equality_gates() -> list[dict[str, Any]]:
    return [
        {
            "if": {
                "required": ["result_schema_version", "version"],
                "properties": {"result_schema_version": {"const": version}},
            },
            "then": {"properties": {"version": {"const": version}}},
        }
        for version in KNOWN_SCHEMA_V2_VERSIONS
    ]


_BOOLEAN = {"type": "boolean"}
_SHA256_HEX = {"type": "string", "pattern": "^[0-9a-f]{64}$"}
_NULLABLE_INT = {"type": ["integer", "null"]}


def _closed_record(fields: dict[str, Any], *, optional: dict[str, Any] | None = None) -> dict[str, Any]:
    return _object(tuple(fields), {**fields, **(optional or {})}, closed=True)


def _array_of(schema: dict[str, Any]) -> dict[str, Any]:
    return {"type": "array", "items": schema}


def _tpcdi_audit_schema() -> dict[str, Any]:
    text, strings = _NON_EMPTY_STRING, _array_of(_NON_EMPTY_STRING)
    fields = {
        "engine": text,
        "sql_sha256": _SHA256_HEX,
        "substitutions": _array_of(
            _closed_record({"token": text, "replacement": {"type": "string"}, "occurrences": _NON_NEGATIVE_INT})
        ),
        "approved_modifications": strings,
        "status": {"enum": ["OK", "FAILED", "NOT_VALIDATED"]},
        "tests_total": _NON_NEGATIVE_INT,
        "tests_ok": _NON_NEGATIVE_INT,
        "failed": strings,
        "excluded": strings,
        "dvalues_not_stored": _array_of(
            _closed_record({"data_set": text, "batch": _NULLABLE_INT, "attribute": text, "dvalue": text})
        ),
        "tests": _array_of(
            _closed_record(
                {
                    "test": text,
                    "batch": _NULLABLE_INT,
                    "result": text,
                    "description": {"type": "string"},
                    "evaluable": _BOOLEAN,
                }
            )
        ),
    }
    return _object(tuple(fields), {**fields, "executed_sql_sha256": _SHA256_HEX}, closed=True)


def _tpcdi_visibility_schema() -> dict[str, Any]:
    text, seconds = _NON_EMPTY_STRING, _NON_NEGATIVE_NUMBER
    gaps = _array_of(_closed_record({"from": text, "to": text, "seconds": seconds, "late": _BOOLEAN}))
    execution = {
        "kind": text,
        "trigger": text,
        "started_at": text,
        "start_monotonic_seconds": seconds,
        "end_monotonic_seconds": seconds,
        "seconds": seconds,
        "error": {"type": ["string", "null"]},
        "retried": _BOOLEAN,
    }
    return _closed_record(
        {
            "interval_seconds": seconds,
            "allowed_lateness_seconds": seconds,
            "executions": _array_of(_closed_record(execution)),
            "gaps": gaps,
            "late": gaps,
            "missing": _array_of(text),
        }
    )


def _tpcdi_validity_schema() -> dict[str, Any]:
    seconds = _NON_NEGATIVE_NUMBER
    update = {
        "batch_id": _NON_NEGATIVE_INT,
        "elapsed_seconds": seconds,
        "reported_seconds": seconds,
        "over_limit": _BOOLEAN,
        "below_1800_seconds": _BOOLEAN,
    }
    return _closed_record(
        {
            "valid": _BOOLEAN,
            "reasons": _array_of(_NON_EMPTY_STRING),
            "incremental_updates": _array_of(_closed_record(update)),
        }
    )


def _tpcdi_schema() -> dict[str, Any]:
    record, items = _closed_record, _array_of
    text, flag, digest = _NON_EMPTY_STRING, _BOOLEAN, _SHA256_HEX
    integer = {"type": "integer"}
    durations = record(dict.fromkeys(("eh", "ei1", "ei2"), _NON_NEGATIVE_NUMBER))
    layout = {
        "input_layout": record(
            {"request": text, "preparation_seconds": _NON_NEGATIVE_NUMBER, "size_bytes": _NON_NEGATIVE_INT}
        )
    }
    difference = {
        "data_set": text,
        "batch": _NON_NEGATIVE_INT,
        "attribute": text,
        "digen_value": integer,
        "recount_value": integer,
        "clause": text,
    }
    return record(
        {
            "label": text,
            "source": {
                "anyOf": [
                    record(
                        {
                            "provider": {"const": "digen"},
                            "digen_version": text,
                            "pdgf_version": text,
                            "tools_sha256": digest,
                            "report_sha256": digest,
                            "java_major": _NULLABLE_INT,
                            "licence_notice_shown": flag,
                            "staging_unchanged": flag,
                        }
                    ),
                    record(
                        {
                            "provider": {"const": "benchbox-datagen"},
                            "library_version": text,
                            "report_sha256": digest,
                            "staging_unchanged": flag,
                        },
                        optional=layout,
                    ),
                    record(
                        {
                            "provider": {"const": "benchbox-datagen-downsampled"},
                            "downsampler_version": text,
                            "seed": integer,
                            "target_scale": {"type": "number", "exclusiveMinimum": 0},
                            "source_scale_factor": integer,
                            "source_data_sha256": digest,
                            "source_library_version": text,
                            "manifest_hash": digest,
                            "staging_unchanged": flag,
                        },
                        optional=layout,
                    ),
                ]
            },
            "row_counts": record(dict.fromkeys(("rh", "ri1", "ri2"), _NON_NEGATIVE_INT)),
            "timing": record(
                {
                    "monotonic_seconds": durations,
                    "reported_seconds": durations,
                    "completion_records": record(dict.fromkeys(("ct0", "ct1", "ct2", "ct3"), text)),
                    "below_1800_seconds": flag,
                }
            ),
            "answer_key": record(
                {"defects": items(record(difference)), "corrections": items(record({**difference, "applied": flag}))}
            ),
            "etl": _object(
                ("base", "canonical_dialect", "sql_sha256", "strategies", "departures_kept"),
                {
                    "base": text,
                    "canonical_dialect": text,
                    "sql_sha256": digest,
                    "platform": text,
                    "strategies": record(dict.fromkeys(("ingest", "xml", "apply", "boolean"), text)),
                    "departures_kept": items(text),
                },
                closed=True,
            ),
            "audit": _tpcdi_audit_schema(),
            "visibility": _tpcdi_visibility_schema(),
            "validity": _tpcdi_validity_schema(),
        }
    )


def build_result_bundle_schema() -> dict[str, Any]:
    validator = SchemaV2Validator
    required_top = tuple(key for key in validator.REQUIRED_KEYS if key != "result_schema_version")
    known_top = (*validator.REQUIRED_KEYS, *validator.OPTIONAL_KEYS)
    version_property = {"enum": list(KNOWN_SCHEMA_V2_VERSIONS)}

    properties: dict[str, Any] = {key: {} for key in sorted(known_top)}
    properties["result_schema_version"] = {
        **version_property,
        "description": "Result schema version of this bundle. Legacy bundles may carry it as 'version' alone.",
    }
    properties["version"] = {
        **version_property,
        "description": "Legacy spelling of result_schema_version; must match it when both are present.",
    }
    properties["run"] = _run_schema(validator)
    percentiles = {k: {"type": "number", "minimum": 0} for k in ("p50", "p95", "p99")}
    recall = {"type": "number", "minimum": 0, "maximum": 1}
    ann_measurements = {
        "query_id": {"const": VECTOR_SEARCH_Q5_QUERY_ID},
        "probe_id": {"const": 1},
        "measurements": {"type": "integer", "minimum": 1},
        "recall_at_10": recall,
        "queries_per_second": {"type": "number", "exclusiveMinimum": 0},
        "latency_ms": _closed_record(percentiles),
    }
    ann_cohort = {
        **ann_measurements,
        "latency_ms": _object(("p50",), percentiles, closed=True),
        "recall_probes": {"const": RECALL_PROBES},
        "min_recall_at_10": recall,
        "table_copy_ms": {"type": "number", "minimum": 0},
        "index_build_ms": {"type": "number", "minimum": 0},
    }
    vector_search = {
        "oneOf": [
            _closed_record({**ann_measurements, "operator": {"const": DUCKDB_OPERATOR}}),
            _closed_record({**ann_cohort, "operator": {"const": DUCKDB_OPERATOR}}),
            _closed_record(
                {
                    **ann_cohort,
                    "operator": {"const": POSTGRESQL_OPERATOR},
                    "backend": {"const": VECTOR_SEARCH_POSTGRESQL_BACKEND},
                    "index_method": {"const": POSTGRESQL_INDEX_METHOD},
                    "extension_version": {"type": "string", "pattern": r"\S"},
                    "index_opclass": {"const": POSTGRESQL_INDEX_OPCLASS},
                }
            ),
        ]
    }
    properties["benchmark"] = _object(
        validator.BENCHMARK_REQUIRED, {"tpcdi": _tpcdi_schema(), "vector_search": vector_search}
    )
    properties["platform"] = _object(validator.PLATFORM_REQUIRED, {})
    properties["summary"] = _object(
        validator.SUMMARY_REQUIRED,
        {
            "tpc_metrics": _object(
                (),
                {
                    "reported_run": {"enum": [1, 2]},
                    "throughput_test_2_start": {"enum": [MAINTENANCE_TEST_END]},
                    "th": _NON_NEGATIVE_NUMBER,
                    "ti1": _NON_NEGATIVE_NUMBER,
                    "ti2": _NON_NEGATIVE_NUMBER,
                    "tpc_di_rps": _NON_NEGATIVE_INT,
                },
            )
        },
    )
    properties["queries"] = {"type": "array", "items": _query_schema()}
    properties["environment"] = _environment_schema()
    properties["execution"] = _execution_schema()
    properties["provenance"] = _provenance_schema()
    properties["validation"] = _validation_schema()

    return {
        "$schema": JSON_SCHEMA_DIALECT,
        "$id": SCHEMA_ID,
        "title": "BenchBox result bundle",
        "result_schema_version": CURRENT_SCHEMA_VERSION,
        "description": f"{COMPATIBILITY_PROMISE} {VALIDATOR_ONLY_RULES}",
        "type": "object",
        "required": list(required_top),
        "anyOf": [{"required": ["result_schema_version"]}, {"required": ["version"]}],
        "properties": properties,
        "additionalProperties": False,
        "allOf": [*_version_gates(), _net_estimate_gate(), *_version_equality_gates()],
    }


def render_result_bundle_schema() -> str:
    return json.dumps(build_result_bundle_schema(), indent=2, sort_keys=False, ensure_ascii=False) + "\n"


def check_result_bundle_schema(path: Path = DEFAULT_OUTPUT) -> bool:
    return path.is_file() and path.read_text(encoding="utf-8") == render_result_bundle_schema()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate the result bundle JSON Schema from SchemaV2Validator.")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--check", action="store_true", help="fail if the committed schema differs from generation")
    args = parser.parse_args(argv)
    if args.check:
        if check_result_bundle_schema(args.output):
            return 0
        sys.stderr.write(
            f"{args.output} is out of date with SchemaV2Validator; regenerate it with 'python -m benchbox.core.results.bundle_json_schema' and commit the result.\n"
        )
        return 1
    args.output.write_text(render_result_bundle_schema(), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
