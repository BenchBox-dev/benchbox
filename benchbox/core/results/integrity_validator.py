# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import Any

from benchbox.utils.datagen_backend import (
    NATIVE_BACKEND_NAME,
    DatagenBackendError,
    backend_omits_dbgen_version,
    manifest_backend_name,
)
from benchbox.utils.datagen_contract import EVIDENCE_CLASS_FIELD, evidence_class_for, is_verified_class
from benchbox.utils.datagen_contract_registry import (
    BUNDLE_FIELD,
    ENTRIES_FIELD,
    PURPOSE_FRESHNESS,
    PURPOSE_INTEGRITY,
    bundle_entries_known,
)
from benchbox.utils.datagen_frozen_history import _BASE_ERA_NATIVE_VERSIONS, VERIFIED_NATIVE_VECTOR_VERSIONS

from . import corpus_rule
from .benchmark_specs import get_spec
from .schema import SchemaV2ValidationError, SchemaV2Validator
from .schema_policy import unique_result_fields, validate_vector_generation_fields
from .tpcdi_audit import is_tpcdi_id


class CheckStatus(str, Enum):
    PASS = "PASS"
    INFO = "INFO"
    WARN = "WARN"
    FAIL = "FAIL"


class CheckCategory(str, Enum):
    STRUCTURAL = "STRUCTURAL"
    COMPLETENESS = "COMPLETENESS"
    BELIEVABILITY = "BELIEVABILITY"


@dataclass
class CheckResult:
    category: CheckCategory
    name: str
    status: CheckStatus
    message: str
    details: dict[str, Any] | None = None


@dataclass
class IntegrityReport:
    file: str
    benchmark_id: str
    platform: str
    scale_factor: float
    overall_status: CheckStatus
    checks: list[CheckResult] = field(default_factory=list)
    summary: dict[str, int] = field(default_factory=dict)

    def passed(self) -> bool:
        return self.overall_status == CheckStatus.PASS

    def has_warnings(self) -> bool:
        return any(c.status == CheckStatus.WARN for c in self.checks)


_VALID_PHASE_STATUSES = frozenset(
    {
        "SUCCESS",
        "COMPLETED",
        "PASSED",
        "FAILED",
        "SKIPPED",
        "NOT_RUN",
        "PARTIAL",
        "ERROR",
        "TIMEOUT",
    }
)

_TPC_METRICS_BENCHMARKS = frozenset({"tpch", "tpcds", "tpchavoc", "tpch_skew"})

_SCHEMA_VERSION_KEYS = frozenset({"version", "result_schema_version"})

_REQUIRED_KEYS = frozenset(
    {
        "run",
        "benchmark",
        "platform",
        "config",
        "summary",
        "phases",
        "queries",
        "execution",
        "environment",
        "export",
    }
)

_OBJECT_SECTIONS = ("run", "benchmark", "platform", "config", "summary", "phases", "execution", "environment", "export")

_NO_LOAD_BENCHMARKS = frozenset({"metadata_primitives"})

RESULT_COMPANION_SUFFIXES = (".plans.json", ".tuning.json", ".applied.json", ".override.json", ".manifest.json")

_STRUCTURAL = CheckCategory.STRUCTURAL
_COMPLETENESS = CheckCategory.COMPLETENESS
_BELIEVABILITY = CheckCategory.BELIEVABILITY
_PASS = CheckStatus.PASS
_INFO = CheckStatus.INFO
_WARN = CheckStatus.WARN
_FAIL = CheckStatus.FAIL


def _add_check(
    checks: list[CheckResult],
    category: CheckCategory,
    name: str,
    status: CheckStatus,
    message: str,
    details: dict[str, Any] | None = None,
) -> None:
    checks.append(CheckResult(category, name, status, message, details))


def _pass(checks: list[CheckResult], category: CheckCategory, name: str, message: str) -> None:
    _add_check(checks, category, name, _PASS, message)


def _info(checks: list[CheckResult], category: CheckCategory, name: str, message: str) -> None:
    _add_check(checks, category, name, _INFO, message)


def _warn(
    checks: list[CheckResult], category: CheckCategory, name: str, message: str, details: dict[str, Any] | None = None
) -> None:
    _add_check(checks, category, name, _WARN, message, details)


def _fail(
    checks: list[CheckResult], category: CheckCategory, name: str, message: str, details: dict[str, Any] | None = None
) -> None:
    _add_check(checks, category, name, _FAIL, message, details)


def _unreadable_report(path: Path) -> IntegrityReport:
    return IntegrityReport(
        file=str(path),
        benchmark_id="unknown",
        platform="unknown",
        scale_factor=0.0,
        overall_status=_FAIL,
        checks=[
            CheckResult(_STRUCTURAL, "file_readable", _FAIL, f"Failed to read or parse {path.name}"),
        ],
        summary={"PASS": 0, "WARN": 0, "FAIL": 1},
    )


def _check_timing_range(
    raw: dict[str, Any],
    checks: list[CheckResult],
    name: str,
    field: str,
    pass_message: str,
) -> None:
    timing = raw.get("summary", {}).get("timing", {})
    value = timing.get(field)
    min_ms = timing.get("min_ms")
    max_ms = timing.get("max_ms")
    if value is not None and min_ms is not None and max_ms is not None and not (min_ms <= value <= max_ms):
        _fail(
            checks,
            _BELIEVABILITY,
            name,
            f"{field}={value} not in [{min_ms}, {max_ms}]",
            {field: value, "min_ms": min_ms, "max_ms": max_ms},
        )
        return
    _pass(checks, _BELIEVABILITY, name, pass_message)


def _expected_row_counts(raw: dict[str, Any], spec: Any | None, scale_factor: float) -> dict[str, int] | None:
    if is_tpcdi_id(raw.get("benchmark", {}).get("id")):
        from benchbox.core.tpcdi.reference_counts import REFERENCE_ROW_COUNTS

        if float(scale_factor).is_integer():
            return REFERENCE_ROW_COUNTS.get(int(scale_factor))
        return None
    if spec is None or spec.sf1_row_counts is None:
        return None
    if spec.benchmark_id == "vector_search":
        return spec.sf1_row_counts if scale_factor > 0 else None
    if scale_factor != 1.0:
        return None
    recorded_backend = raw.get("benchmark", {}).get("data_generator_backend")
    if spec.benchmark_id.startswith("tpcds") and backend_omits_dbgen_version(recorded_backend):
        return {name: rows for name, rows in spec.sf1_row_counts.items() if name != "dbgen_version"}
    return spec.sf1_row_counts


def reported_table_rows(tables: Any, *, vector_search: bool) -> dict[str, int | None]:
    if isinstance(tables, list):
        entries = ((item["name"], item) for item in tables if isinstance(item, dict) and "name" in item)
    elif isinstance(tables, dict):
        entries = tables.items()
    else:
        return {}
    rows: dict[str, int | None] = {}
    for name, info in entries:
        key = str(name).lower()
        if key in rows:
            raise ValueError(f"Duplicate table name: {key}")
        if isinstance(info, dict) and "rows" not in info:
            rows[key] = None
            continue
        count = info.get("rows") if isinstance(info, dict) else info
        if not vector_search and isinstance(count, float) and count.is_integer():
            count = int(count)
        if type(count) is not int or count < 0:
            raise ValueError(f"Invalid row count for {key}")
        rows[key] = count
    return rows


def _fixed_count_identity(benchmark: dict[str, Any], *, native: bool = False) -> bool:
    from hashlib import sha256

    from benchbox.utils.datagen_version import BENCHBOX_PARQUET_WRITERS
    from benchbox.utils.native_datagen import PARQUET_ROW_GROUP_ROWS

    digest = benchmark.get("data_generation_hash")
    layout = benchmark.get("vector_layout")
    if not native and "data_generator_backend_version" in benchmark:
        return False
    base = sha256(b"datagen-v1")
    if native:
        base.update(b"benchmark-datagen-v2")
    identity = {"base_constants_hash": base.hexdigest(), "configuration": None, "data_generation_version": 1}
    if native:
        identity.update(
            benchmark_datagen_version=2,
            generator_backend=NATIVE_BACKEND_NAME,
            generator_backend_version=benchmark["data_generator_backend_version"],
        )
    if layout is None:
        plain = (
            sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            if native
            else base.hexdigest()
        )
        if digest == plain:
            return True
    if not isinstance(digest, str):
        return False
    writers = BENCHBOX_PARQUET_WRITERS
    if native:
        writers = writers | {"benchbox-datagen-0"}
    sizes: tuple[int | None, ...] = (PARQUET_ROW_GROUP_ROWS, None)
    if layout is not None:
        if not layout or layout.keys() - {"parquet_writer", "parquet_row_group_size"}:
            return False
        if "parquet_writer" in layout:
            writer = layout["parquet_writer"]
            if not isinstance(writer, str) or writer not in writers:
                return False
            writers = frozenset({writer})
        if "parquet_row_group_size" in layout:
            size = layout["parquet_row_group_size"]
            if type(size) is not int or size < 1:
                return False
            sizes = (size,)
    for writer in writers:
        for size in sizes:
            parquet = {
                **identity,
                "parquet_writer": writer,
                **({"parquet_row_group_size": size} if size is not None else {}),
            }
            if sha256(json.dumps(parquet, sort_keys=True, separators=(",", ":")).encode()).hexdigest() == digest:
                return True
    return False


def _matches_vector_identity(benchmark: dict[str, Any], backend: str | None) -> bool:
    from benchbox.utils.datagen_version import compute_datagen_identity_hash

    digest = benchmark.get("data_generation_hash")
    layout = benchmark.get("vector_layout", {})
    if not isinstance(layout, dict):
        return False
    if not isinstance(digest, str) or backend is None or "dimensions" not in benchmark:
        return False
    if layout.keys() - {"data_organization", "parquet_table_layouts", "parquet_writer", "parquet_row_group_size"}:
        return False
    configuration = {"options": {"dimensions": benchmark.get("dimensions")}}
    for key in ("data_organization", "parquet_table_layouts"):
        if key in layout:
            if not isinstance(layout[key], dict):
                return False
            configuration[key] = layout[key]
    writer = layout.get("parquet_writer")
    size = layout.get("parquet_row_group_size")
    if writer is not None and (not isinstance(writer, str) or not writer.strip()):
        return False
    if size is not None and (type(size) is not int or size <= 0):
        return False
    return digest == compute_datagen_identity_hash(
        "vector_search",
        configuration,
        backend=backend,
        backend_version=benchmark.get("data_generator_backend_version"),
        scale_factor=benchmark.get("scale_factor"),
        parquet_writer=writer,
        parquet_row_group_size=size,
        output_stamp=_bundle_output_stamp(benchmark),
    )


_BASE_ERA_LEGACY_CONSTANTS = "6c2327e588ae42b1c2143d42b84085f7ad57db46061637a9dd2aa3b05063095e"
_BASE_ERA_NATIVE_CONSTANTS = "c4ecd248aa47e3567243363cd44328e7056144ba9ef7344ac90005436da2405c"


@lru_cache(maxsize=2)
def _base_era_digests(version: str | None) -> frozenset[str]:
    from hashlib import sha256

    from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME, NATIVE_MAX_VECTOR_DIMENSIONS

    if version is None:
        prefix = f'{{"base_constants_hash":"{_BASE_ERA_LEGACY_CONSTANTS}","configuration":'
        suffix = ',"data_generation_version":1}'
    else:
        prefix = (
            f'{{"base_constants_hash":"{_BASE_ERA_NATIVE_CONSTANTS}","benchmark_datagen_version":2,"configuration":'
        )
        suffix = (
            f',"data_generation_version":1,"generator_backend":"{NATIVE_BACKEND_NAME}",'
            f'"generator_backend_version":{json.dumps(version)}}}'
        )
    return frozenset(
        sha256(f'{prefix}{{"options":{{"dimensions":{width}}}}}{suffix}'.encode()).hexdigest()
        for width in range(1, NATIVE_MAX_VECTOR_DIMENSIONS + 1)
    )


def _base_era_identity(benchmark: dict[str, Any], *, native: bool) -> bool:
    digest = benchmark.get("data_generation_hash")
    version = benchmark.get("data_generator_backend_version")
    if "vector_layout" in benchmark or not isinstance(digest, str) or (native != (version is not None)):
        return False
    return digest in _base_era_digests(version)


def _bundle_output_stamp(benchmark: dict[str, Any]) -> dict[str, Any] | None:
    recorded = benchmark.get(BUNDLE_FIELD)
    if not isinstance(recorded, dict):
        return None
    entries = recorded.get("entries")
    evidence_class = recorded.get(EVIDENCE_CLASS_FIELD)
    if not isinstance(entries, dict) or not isinstance(evidence_class, str):
        return None
    return {ENTRIES_FIELD: {PURPOSE_FRESHNESS: entries.get(PURPOSE_INTEGRITY)}, EVIDENCE_CLASS_FIELD: evidence_class}


def _vector_contract(benchmark: dict[str, Any]) -> str:
    from benchbox.core.vector_search.generator import validate_vector_dimensions, vector_width_limit

    validate_vector_generation_fields(benchmark)
    backend = manifest_backend_name(benchmark.get("data_generator_backend"))
    if "dimensions" in benchmark:
        validate_vector_dimensions(benchmark["dimensions"], backend)
    else:
        vector_width_limit(backend)
    if backend == NATIVE_BACKEND_NAME:
        version = benchmark.get("data_generator_backend_version")
        if not isinstance(version, str):
            raise ValueError("Invalid native generator version")
        if BUNDLE_FIELD in benchmark:
            stamp = _bundle_output_stamp(benchmark)
            scale = benchmark.get("scale_factor")
            expected_class = evidence_class_for(
                "vector_search", scale if isinstance(scale, (int, float)) else None, version
            )
            if (
                stamp is None
                or not is_verified_class(expected_class)
                or stamp[EVIDENCE_CLASS_FIELD] != expected_class
                or not bundle_entries_known("vector_search", benchmark, PURPOSE_INTEGRITY)
            ):
                raise ValueError("Unverified native vector output contract")
        elif version in _BASE_ERA_NATIVE_VERSIONS:
            if "dimensions" not in benchmark:
                if _fixed_count_identity(benchmark, native=True):
                    return "unverified" if version == "0.4.3" else "fixed"
                if _base_era_identity(benchmark, native=True):
                    return "unverified" if version == "0.4.3" else "base_era"
            elif version == "0.4.3" and _matches_vector_identity(benchmark, backend):
                return "unverified"
            raise ValueError("Unverified historical native vector identity")
        elif version not in VERIFIED_NATIVE_VECTOR_VERSIONS:
            raise ValueError("Unverified native vector generator version")
    if backend == "legacy" and "dimensions" not in benchmark and _fixed_count_identity(benchmark):
        return "fixed"
    if _matches_vector_identity(benchmark, backend):
        return "scaled"
    if backend == "legacy" and "dimensions" not in benchmark and _base_era_identity(benchmark, native=False):
        return "base_era"
    raise ValueError("Missing or contradictory vector generation identity")


def vector_count_contract(benchmark: dict[str, Any]) -> str | None:
    try:
        return _vector_contract(benchmark)
    except ValueError:
        return None


def _some_width_yields(rows: int, scale: float) -> bool:
    from benchbox.core.vector_search.generator import MAX_DIMENSIONS, vector_count

    try:
        low, high = 1, MAX_DIMENSIONS
        while low < high:
            middle = (low + high) // 2
            if vector_count(scale, middle) <= rows:
                high = middle
            else:
                low = middle + 1
        return vector_count(scale, low) == rows
    except DatagenBackendError:
        raise
    except (ValueError, OverflowError):
        return False


def _matches_vector_count(rows: int, raw: dict[str, Any], scale: float) -> bool:
    from benchbox.core.vector_search.generator import BASE_VECTORS, vector_count

    if type(rows) is not int or rows < 1:
        return False
    benchmark = raw.get("benchmark", {})
    if not {"result_schema_version", "version"}.intersection(raw) and set(benchmark) == {"id"}:
        return _some_width_yields(rows, scale)
    try:
        contract = _vector_contract(benchmark)
    except ValueError:
        return False
    if contract == "unverified":
        raise DatagenBackendError("benchbox-datagen 0.4.3 used an earlier width-dependent count")
    try:
        if contract in ("fixed", "base_era"):
            return rows == max(1, int(BASE_VECTORS * scale))
        return rows == vector_count(scale, benchmark["dimensions"])
    except DatagenBackendError:
        raise
    except (OverflowError, ValueError):
        return False


class ResultIntegrityValidator:
    def __init__(self) -> None:
        self._schema_validator = SchemaV2Validator()

    def _check_tpcdi_evidence(self, raw: dict[str, Any], checks: list[CheckResult]) -> None:
        benchmark = raw.get("benchmark", {})
        if not corpus_rule.carries_tpcdi_evidence(benchmark):
            return
        for problem in corpus_rule.tpcdi_evidence_problems(raw):
            _fail(checks, _COMPLETENESS, "tpcdi_evidence", problem, {"benchmark": benchmark.get("id")})
        if not corpus_rule.tpcdi_open():
            _fail(
                checks,
                _COMPLETENESS,
                "tpcdi_evidence",
                corpus_rule.TPCDI_BUNDLE_REFUSAL,
                {"benchmark": benchmark.get("id")},
            )

    def validate(self, raw: dict[str, Any], filepath: str = "") -> IntegrityReport:
        if _malformed_sections(raw):
            return _unreadable_report(Path(filepath))
        benchmark_id = raw.get("benchmark", {}).get("id", "unknown")
        if corpus_rule.is_vector_search_section(raw.get("benchmark", {})):
            benchmark_id = "vector_search"
        platform = raw.get("platform", {}).get("name", "unknown")
        scale_factor = raw.get("benchmark", {}).get("scale_factor", 0.0)

        checks: list[CheckResult] = []

        schema_ok = self._check_schema(raw, checks)
        if schema_ok:
            self._check_tpcdi_evidence(raw, checks)
        if type(scale_factor) not in (int, float) or not 0 < scale_factor < math.inf:
            _fail(checks, _STRUCTURAL, "scale_factor", "Scale factor must be a finite positive number")
            scale_factor = 0.0
        if benchmark_id == "vector_search":
            self._check_vector_provenance(raw["benchmark"], checks)
        if schema_ok:
            self._check_required_keys(raw, checks)
            self._check_query_count_math(raw, checks)
            self._check_timing_non_negative(raw, checks)
            self._check_percentile_ordering(raw, checks)
            self._check_phase_status_values(raw, checks)
            self._check_query_entry_fields(raw, checks)
            self._check_query_ms_non_negative(raw, checks)

        spec = get_spec(benchmark_id)
        self._check_expected_query_ids(raw, spec, checks)
        self._check_measurement_queries_present(raw, checks)
        self._check_power_phase_completed(raw, checks)
        self._check_tables_object(raw, spec, checks)
        self._check_tpc_metrics(raw, benchmark_id, checks)

        self._check_avg_between_min_max(raw, checks)
        self._check_geomean_plausible(raw, checks)
        self._check_success_rate(raw, spec, checks)
        self._check_sf1_row_counts(raw, spec, scale_factor, checks)
        self._check_timing_outliers(raw, checks)
        self._check_no_duplicate_executions(raw, checks)
        self._check_load_time_nonzero(raw, benchmark_id, checks)
        self._check_host_load(raw, checks)

        status_counts = dict.fromkeys(CheckStatus, 0)
        for c in checks:
            status_counts[c.status] += 1

        overall = _FAIL if status_counts[_FAIL] > 0 else _WARN if status_counts[_WARN] > 0 else _PASS

        return IntegrityReport(
            file=filepath,
            benchmark_id=benchmark_id,
            platform=platform,
            scale_factor=scale_factor,
            overall_status=overall,
            checks=checks,
            summary={s.value: count for s, count in status_counts.items()},
        )

    @staticmethod
    def _check_vector_provenance(benchmark: dict[str, Any], checks: list[CheckResult]) -> None:
        try:
            contract = _vector_contract(benchmark)
        except ValueError as exc:
            _fail(checks, _STRUCTURAL, "vector_dimensions", str(exc))
            return
        if contract == "unverified":
            _warn(checks, _STRUCTURAL, "vector_dimensions", "Unverified benchbox-datagen 0.4.3 vector count contract")
        elif contract == "base_era":
            _warn(
                checks,
                _STRUCTURAL,
                "vector_dimensions",
                "Vector width was not recorded; the identity matches an earlier generator format and is unverified",
            )

    def _check_schema(self, raw: dict[str, Any], checks: list[CheckResult]) -> bool:
        try:
            self._schema_validator.validate(raw)
        except SchemaV2ValidationError as e:
            _fail(checks, _STRUCTURAL, "schema_v2", f"Schema validation failed: {e}")
            return False
        _pass(checks, _STRUCTURAL, "schema_v2", "Schema v2 validation passed")
        return True

    def _check_required_keys(self, raw: dict[str, Any], checks: list[CheckResult]) -> None:
        present = set(raw.keys())
        missing = _REQUIRED_KEYS - present
        if not present & _SCHEMA_VERSION_KEYS:
            missing = missing | {"result_schema_version"}
        if missing:
            _fail(
                checks,
                _STRUCTURAL,
                "required_keys",
                f"Missing required keys: {sorted(missing)}",
                {"missing": sorted(missing)},
            )
            return
        _pass(checks, _STRUCTURAL, "required_keys", f"All {len(_REQUIRED_KEYS) + 1} required keys present")

    def _check_query_count_math(self, raw: dict[str, Any], checks: list[CheckResult]) -> None:
        sq = raw.get("summary", {}).get("queries", {})
        total = sq.get("total", 0)
        passed = sq.get("passed", 0)
        failed = sq.get("failed", 0)
        skipped = sq.get("skipped", 0)
        if passed + failed + skipped != total:
            _fail(
                checks,
                _STRUCTURAL,
                "query_count_math",
                f"{passed} passed + {failed} failed + {skipped} skipped != {total} total",
                {"passed": passed, "failed": failed, "skipped": skipped, "total": total},
            )
        else:
            _pass(
                checks,
                _STRUCTURAL,
                "query_count_math",
                f"{total} = {passed} passed + {failed} failed + {skipped} skipped",
            )

    def _check_timing_non_negative(self, raw: dict[str, Any], checks: list[CheckResult]) -> None:
        timing = raw.get("summary", {}).get("timing", {})
        negative = {k: v for k, v in timing.items() if isinstance(v, (int, float)) and v < 0}
        if negative:
            _fail(
                checks,
                _STRUCTURAL,
                "timing_non_negative",
                f"Negative timing values: {negative}",
                {"negative_fields": negative},
            )
        else:
            _pass(checks, _STRUCTURAL, "timing_non_negative", "All timing values non-negative")

    def _check_percentile_ordering(self, raw: dict[str, Any], checks: list[CheckResult]) -> None:
        timing = raw.get("summary", {}).get("timing", {})
        p90 = timing.get("p90_ms")
        p95 = timing.get("p95_ms")
        p99 = timing.get("p99_ms")
        if p90 is not None and p95 is not None and p99 is not None:
            if not (p90 <= p95 <= p99):
                _fail(
                    checks,
                    _STRUCTURAL,
                    "percentile_ordering",
                    f"Percentiles out of order: p90={p90}, p95={p95}, p99={p99}",
                    {"p90_ms": p90, "p95_ms": p95, "p99_ms": p99},
                )
                return
        _pass(checks, _STRUCTURAL, "percentile_ordering", "Percentile ordering correct (p90 <= p95 <= p99)")

    def _check_phase_status_values(self, raw: dict[str, Any], checks: list[CheckResult]) -> None:
        phases = raw.get("phases", {})
        invalid = {}
        for name, phase in phases.items():
            if isinstance(phase, dict):
                status = phase.get("status", "")
                if status and status not in _VALID_PHASE_STATUSES:
                    invalid[name] = status
        if invalid:
            _fail(
                checks,
                _STRUCTURAL,
                "phase_status_values",
                f"Invalid phase statuses: {invalid}",
                {"invalid_phases": invalid},
            )
        else:
            _pass(checks, _STRUCTURAL, "phase_status_values", f"All {len(phases)} phase statuses valid")

    def _check_query_entry_fields(self, raw: dict[str, Any], checks: list[CheckResult]) -> None:
        queries = raw.get("queries", [])
        missing_fields = []
        for i, q in enumerate(queries):
            if not isinstance(q, dict):
                missing_fields.append({"index": i, "error": "not a dict"})
                continue
            for field_name in ("id", "ms", "status"):
                if field_name not in q:
                    missing_fields.append({"index": i, "missing": field_name})
        if missing_fields:
            _fail(
                checks,
                _STRUCTURAL,
                "query_entry_fields",
                f"{len(missing_fields)} query entries missing required fields",
                {"issues": missing_fields[:10]},
            )
        else:
            _pass(
                checks,
                _STRUCTURAL,
                "query_entry_fields",
                f"All {len(queries)} query entries have id, ms, status",
            )

    def _check_query_ms_non_negative(self, raw: dict[str, Any], checks: list[CheckResult]) -> None:
        queries = raw.get("queries", [])
        negative = [
            {"id": q.get("id"), "ms": q.get("ms")}
            for q in queries
            if isinstance(q, dict) and isinstance(q.get("ms"), (int, float)) and q["ms"] < 0
        ]
        if negative:
            _fail(
                checks,
                _STRUCTURAL,
                "query_ms_non_negative",
                f"{len(negative)} queries with negative ms",
                {"negative_queries": negative[:10]},
            )
        else:
            _pass(checks, _STRUCTURAL, "query_ms_non_negative", "No queries with negative ms")

    def _check_expected_query_ids(self, raw: dict[str, Any], spec: Any | None, checks: list[CheckResult]) -> None:
        if spec is None:
            _pass(checks, _COMPLETENESS, "expected_query_ids", "Unknown benchmark - skipping query ID check")
            return

        queries = raw.get("queries", [])
        actual_ids = {q["id"] for q in queries if isinstance(q, dict) and "id" in q}

        if spec.unique_query_ids:
            expected = spec.unique_query_ids
            found = actual_ids & expected
            ratio = len(found) / len(expected) if expected else 1.0
            if ratio < 0.8:
                _fail(
                    checks,
                    _COMPLETENESS,
                    "expected_query_ids",
                    f"{len(found)}/{len(expected)} expected query IDs found ({ratio:.0%})",
                    {"missing": sorted(expected - actual_ids)},
                )
            elif ratio < 1.0:
                _warn(
                    checks,
                    _COMPLETENESS,
                    "expected_query_ids",
                    f"{len(found)}/{len(expected)} expected query IDs found ({ratio:.0%})",
                    {"missing": sorted(expected - actual_ids)},
                )
            else:
                _pass(
                    checks,
                    _COMPLETENESS,
                    "expected_query_ids",
                    f"{len(found)}/{len(expected)} expected query IDs found",
                )
        elif spec.min_unique_queries > 0:
            unique_count = len(actual_ids)
            if unique_count < spec.min_unique_queries:
                _fail(
                    checks,
                    _COMPLETENESS,
                    "expected_query_ids",
                    f"Only {unique_count} unique queries, expected >= {spec.min_unique_queries}",
                )
            else:
                _pass(
                    checks,
                    _COMPLETENESS,
                    "expected_query_ids",
                    f"{unique_count} unique queries (>= {spec.min_unique_queries} minimum)",
                )
        else:
            _pass(checks, _COMPLETENESS, "expected_query_ids", "Open-ended benchmark - no fixed query set")

    def _check_measurement_queries_present(self, raw: dict[str, Any], checks: list[CheckResult]) -> None:
        queries = raw.get("queries", [])
        has_measurement = any(
            (isinstance(q, dict) and (q.get("run_type") == "measurement" or q.get("iter", 0) > 0)) for q in queries
        )
        if not has_measurement:
            _fail(
                checks,
                _COMPLETENESS,
                "measurement_queries_present",
                "No measurement queries found (no run_type='measurement' or iter > 0)",
            )
        else:
            _pass(checks, _COMPLETENESS, "measurement_queries_present", "Measurement queries present")

    def _check_power_phase_completed(self, raw: dict[str, Any], checks: list[CheckResult]) -> None:
        phases = raw.get("phases", {})
        power = phases.get("power_test", {})
        if not isinstance(power, dict):
            _warn(checks, _COMPLETENESS, "power_phase_completed", "No power_test phase found")
            return
        status = power.get("status", "")
        if status in ("COMPLETED", "SUCCESS", "PASSED"):
            _pass(checks, _COMPLETENESS, "power_phase_completed", f"Power test phase status: {status}")
        else:
            _warn(checks, _COMPLETENESS, "power_phase_completed", f"Power test phase status: {status}")

    def _check_tables_object(self, raw: dict[str, Any], spec: Any | None, checks: list[CheckResult]) -> None:
        tables = raw.get("tables")
        if spec is not None and spec.requires_tables_object and tables is None:
            _warn(checks, _COMPLETENESS, "tables_object", "Tables object missing but required by spec")
        else:
            _pass(
                checks,
                _COMPLETENESS,
                "tables_object",
                "Tables object present" if tables is not None else "Tables not required",
            )

    def _check_tpc_metrics(self, raw: dict[str, Any], benchmark_id: str, checks: list[CheckResult]) -> None:
        from .benchmark_specs import LEGACY_ALIASES

        canonical = LEGACY_ALIASES.get(benchmark_id, benchmark_id)
        if canonical not in _TPC_METRICS_BENCHMARKS:
            _pass(checks, _COMPLETENESS, "tpc_metrics", "Not a TPC benchmark - skipped")
            return
        summary = raw.get("summary", {})
        if "tpc_metrics" in summary:
            _pass(checks, _COMPLETENESS, "tpc_metrics", "TPC metrics present in summary")
        else:
            _info(
                checks,
                _COMPLETENESS,
                "tpc_metrics",
                f"TPC metrics absent for {canonical} benchmark (unofficial run - no QphH/QthDS expected)",
            )

    def _check_avg_between_min_max(self, raw: dict[str, Any], checks: list[CheckResult]) -> None:
        _check_timing_range(raw, checks, "avg_between_min_max", "avg_ms", "Average within [min, max] range")

    def _check_geomean_plausible(self, raw: dict[str, Any], checks: list[CheckResult]) -> None:
        _check_timing_range(
            raw,
            checks,
            "geomean_plausible",
            "geometric_mean_ms",
            "Geometric mean within [min, max] range",
        )

    def _check_success_rate(self, raw: dict[str, Any], spec: Any | None, checks: list[CheckResult]) -> None:
        sq = raw.get("summary", {}).get("queries", {})
        total = sq.get("total", 0)
        passed = sq.get("passed", 0)
        skipped = sq.get("skipped", 0)
        if total == 0:
            _fail(checks, _BELIEVABILITY, "success_rate", "No queries recorded")
            return

        billable = total - skipped
        if billable == 0:
            _fail(
                checks,
                _BELIEVABILITY,
                "success_rate",
                "No queries executed; all queries skipped by compatibility rules",
            )
            return
        rate = passed / billable
        if spec is not None and spec.high_failure_expected:
            _pass(
                checks,
                _BELIEVABILITY,
                "success_rate",
                f"{rate:.1%} success rate (high failure expected for this benchmark)",
            )
            return

        floor = spec.min_success_rate if spec is not None else 0.8
        if rate < floor:
            _fail(
                checks,
                _BELIEVABILITY,
                "success_rate",
                f"{rate:.1%} success rate below {floor:.0%} floor",
                {"rate": rate, "floor": floor, "passed": passed, "total": billable, "skipped": skipped},
            )
        else:
            _pass(
                checks,
                _BELIEVABILITY,
                "success_rate",
                f"{rate:.1%} >= {floor:.0%} floor ({skipped} skipped)",
            )

    def _check_sf1_row_counts(
        self,
        raw: dict[str, Any],
        spec: Any | None,
        scale_factor: float,
        checks: list[CheckResult],
    ) -> None:
        expected_counts = _expected_row_counts(raw, spec, scale_factor)
        if expected_counts is None:
            _pass(
                checks,
                _BELIEVABILITY,
                "sf1_row_counts",
                "Row count check not applicable (no spec, no SF1 counts, or SF != 1.0)",
            )
            return
        vector_search = spec is not None and spec.benchmark_id == "vector_search"
        dimensions = raw.get("benchmark", {}).get("dimensions") if vector_search else None
        tables = raw.get("tables")
        if tables is None and not vector_search:
            _pass(checks, _BELIEVABILITY, "sf1_row_counts", "No tables metadata to check")
            return

        try:
            table_rows = reported_table_rows(tables, vector_search=vector_search)
        except ValueError as exc:
            _fail(checks, _BELIEVABILITY, "sf1_row_counts", str(exc))
            return

        tolerance = 0.01

        mismatches = {}
        missing_tables = []
        unverified = None
        for table_name, expected_rows in expected_counts.items():
            actual = table_rows.get(table_name.lower())
            if actual is None:
                missing_tables.append(table_name)
                continue
            if vector_search:
                if table_name == "vectors":
                    try:
                        matches = _matches_vector_count(actual, raw, scale_factor)
                    except DatagenBackendError as exc:
                        unverified = str(exc)
                        continue
                    if not matches:
                        mismatches[table_name] = {"dimensions": dimensions, "actual": actual}
                elif actual != expected_rows:
                    mismatches[table_name] = {"expected": expected_rows, "actual": actual}
                continue
            if expected_rows == 0:
                continue
            pct_diff = abs(actual - expected_rows) / expected_rows
            if pct_diff > tolerance:
                mismatches[table_name] = {"expected": expected_rows, "actual": actual, "diff": f"{pct_diff:.1%}"}

        if mismatches:
            _fail(
                checks,
                _BELIEVABILITY,
                "sf1_row_counts",
                f"{len(mismatches)} tables outside expected SF1 row-count ranges",
                {"mismatches": mismatches, "missing": missing_tables},
            )
        elif missing_tables:
            checked = len(expected_counts) - len(missing_tables)
            _fail(
                checks,
                _BELIEVABILITY,
                "sf1_row_counts",
                f"{len(missing_tables)} expected tables missing from tables metadata "
                f"({checked}/{len(expected_counts)} checked)",
                {"missing": missing_tables},
            )
        elif unverified is not None:
            _warn(checks, _BELIEVABILITY, "sf1_row_counts", f"Vector count unverified: {unverified}")
        elif vector_search and dimensions is None and raw["benchmark"].get("data_generator_backend") is None:
            _info(
                checks,
                _BELIEVABILITY,
                "sf1_row_counts",
                "Plausible SF1 vector count; exact count unverified because dimensions were not recorded",
            )
        else:
            matched = len(expected_counts)
            _pass(
                checks,
                _BELIEVABILITY,
                "sf1_row_counts",
                f"{matched} tables meet SF{scale_factor:g} row-count expectations",
            )

    def _check_timing_outliers(self, raw: dict[str, Any], checks: list[CheckResult]) -> None:
        queries = raw.get("queries", [])
        outliers = [
            q.get("id")
            for q in queries
            if isinstance(q, dict) and isinstance(q.get("ms"), (int, float)) and q["ms"] > 1_800_000
        ]
        if outliers:
            _warn(
                checks,
                _BELIEVABILITY,
                "timing_outliers",
                f"{len(outliers)} queries exceed 30 minutes",
                {"query_ids": outliers[:10]},
            )
        else:
            _pass(checks, _BELIEVABILITY, "timing_outliers", "No queries exceed 30-minute threshold")

    def _check_no_duplicate_executions(self, raw: dict[str, Any], checks: list[CheckResult]) -> None:
        queries = raw.get("queries", [])
        seen: set[tuple[str, int, int]] = set()
        dupes: list[tuple[str, int, int]] = []
        for q in queries:
            if not isinstance(q, dict):
                continue
            key = (str(q.get("id", "")), q.get("iter", 0), q.get("stream", 0))
            if key in seen:
                dupes.append(key)
            else:
                seen.add(key)
        if dupes:
            _warn(
                checks,
                _BELIEVABILITY,
                "no_duplicate_executions",
                f"{len(dupes)} duplicate (id, iter, stream) entries",
                {"duplicates": [{"id": d[0], "iter": d[1], "stream": d[2]} for d in dupes[:10]]},
            )
        else:
            _pass(checks, _BELIEVABILITY, "no_duplicate_executions", "No duplicate (id, iter, stream) entries")

    def _check_load_time_nonzero(self, raw: dict[str, Any], benchmark_id: str, checks: list[CheckResult]) -> None:
        from .benchmark_specs import LEGACY_ALIASES

        canonical = LEGACY_ALIASES.get(benchmark_id, benchmark_id)
        if canonical in _NO_LOAD_BENCHMARKS:
            _pass(checks, _BELIEVABILITY, "load_time_nonzero", "No data loading expected for this benchmark")
            return
        if is_tpcdi_id(canonical):
            _pass(checks, _BELIEVABILITY, "load_time_nonzero", "TPC-DI loads its data in the timed historical load")
            return

        phases = raw.get("phases", {})
        loading = phases.get("data_loading", {})
        if not isinstance(loading, dict):
            _pass(checks, _BELIEVABILITY, "load_time_nonzero", "No data_loading phase found")
            return
        load_time = loading.get("duration_ms", loading.get("load_time_ms"))
        if load_time is not None and load_time == 0:
            _warn(checks, _BELIEVABILITY, "load_time_nonzero", "Load time is 0ms")
        else:
            _pass(
                checks,
                _BELIEVABILITY,
                "load_time_nonzero",
                "Load time is non-zero" if load_time else "No load time recorded",
            )

    def _check_host_load(self, raw: dict[str, Any], checks: list[CheckResult]) -> None:
        environment = raw.get("environment")
        host_load = environment.get("host_load") if isinstance(environment, dict) else None
        if not isinstance(host_load, dict):
            _info(checks, _BELIEVABILITY, "host_load", "Host load not recorded")
            return
        parts = []
        for point in ("start", "end"):
            sample = host_load.get(point)
            load = sample.get("load_average") if isinstance(sample, dict) else None
            if not isinstance(load, list) or not all(
                isinstance(v, int | float) and not isinstance(v, bool) for v in load
            ):
                load = None
            parts.append(
                f"{point} load average " + (", ".join(f"{value:g}" for value in load) if load else "unavailable")
            )
        _info(checks, _BELIEVABILITY, "host_load", "; ".join(parts))


def _malformed_sections(raw: dict[str, Any]) -> bool:
    return (
        any(not isinstance(raw.get(key, {}), dict) for key in _OBJECT_SECTIONS)
        or not isinstance(raw.get("queries", []), list)
        or not isinstance(raw.get("tables", {}), dict | list | None)
    )


def _is_corpus_inventory(raw: Any) -> bool:
    return (
        isinstance(raw, dict)
        and "schema_version" in raw
        and isinstance(raw.get("bundles"), list)
        and not raw.keys() & {"result_schema_version", "version", "benchmark", "platform", "queries", "run"}
    )


def _load_json(path: Path) -> Any:
    with open(path, encoding="utf-8") as f:
        return json.load(f, object_pairs_hook=unique_result_fields)


def _validate_loaded(validator: ResultIntegrityValidator, raw: Any, path: Path) -> IntegrityReport:
    if not isinstance(raw, dict):
        return _unreadable_report(path)
    try:
        return validator.validate(raw, filepath=str(path))
    except (TypeError, AttributeError, KeyError):
        return _unreadable_report(path)


def validate_file(path: Path | str) -> IntegrityReport:
    path = Path(path)
    try:
        raw = _load_json(path)
    except (ValueError, OSError):
        return _unreadable_report(path)
    return _validate_loaded(ResultIntegrityValidator(), raw, path)


def validate_directory(
    path: Path | str,
    pattern: str = "*.json",
) -> list[IntegrityReport]:
    path = Path(path)
    validator = ResultIntegrityValidator()
    reports: list[IntegrityReport] = []
    for filepath in sorted(path.glob(pattern)):
        if filepath.name.endswith(RESULT_COMPANION_SUFFIXES):
            continue
        try:
            raw = _load_json(filepath)
        except (ValueError, OSError):
            reports.append(_unreadable_report(filepath))
            continue
        if not _is_corpus_inventory(raw):
            reports.append(_validate_loaded(validator, raw, filepath))
    return reports


def check_payload(check: CheckResult) -> dict[str, Any]:
    return {
        "category": check.category.value,
        "name": check.name,
        "status": check.status.value,
        "message": check.message,
        "details": check.details,
    }


def report_payload(report: IntegrityReport, *, verbose: bool = False) -> dict[str, Any]:
    return {
        "file": report.file,
        "benchmark_id": report.benchmark_id,
        "platform": report.platform,
        "scale_factor": report.scale_factor,
        "overall_status": report.overall_status.value,
        "summary": report.summary,
        "checks": [check_payload(c) for c in report.checks if verbose or c.status != CheckStatus.PASS],
    }


def directory_payload(reports: list[IntegrityReport]) -> dict[str, Any]:
    return {
        "total": len(reports),
        "pass": sum(1 for r in reports if r.overall_status == CheckStatus.PASS),
        "warn": sum(1 for r in reports if r.overall_status == CheckStatus.WARN),
        "fail": sum(1 for r in reports if r.overall_status == CheckStatus.FAIL),
        "files": [
            {
                "file": r.file,
                "benchmark_id": r.benchmark_id,
                "platform": r.platform,
                "overall_status": r.overall_status.value,
            }
            for r in reports
        ],
    }
