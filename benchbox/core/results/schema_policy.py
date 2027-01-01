from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

CURRENT_SCHEMA_VERSION = "2.18"
MAINTENANCE_TEST_END = "maintenance_test_end"
KNOWN_SCHEMA_V2_VERSIONS = (
    "2.0",
    "2.1",
    "2.2",
    "2.3",
    "2.4",
    "2.5",
    "2.6",
    "2.7",
    "2.8",
    "2.9",
    "2.10",
    "2.11",
    "2.12",
    "2.13",
    "2.14",
    "2.15",
    "2.16",
    "2.17",
    "2.18",
)
_KNOWN_SCHEMA_V2_DESCRIPTION = (
    "schema versions " + ", ".join(KNOWN_SCHEMA_V2_VERSIONS[:-1]) + f", and {CURRENT_SCHEMA_VERSION}"
)
TPCDI_METRIC_KEYS = ("th", "ti1", "ti2", "tpc_di_rps")
ROW_COUNT_VALIDATION_SCHEMA_VERSION = "2.2"
LEGACY_NORMALIZED_SCHEMA_VERSION = "1.x"

_NUMERIC_SCHEMA_VERSION_RE = re.compile(r"^\d+\.\d+(?:\.\d+)?$")


def unique_result_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError(f"Duplicate result field: {key}")
        fields[key] = value
    return fields


def validate_vector_generation_fields(benchmark: Mapping[str, Any]) -> None:
    if "data_generation_seed" in benchmark:
        from benchbox.core.vector_search.generator import VECTOR_SEED

        seed = benchmark["data_generation_seed"]
        if type(seed) is not int or seed != VECTOR_SEED:
            raise ValueError("Invalid vector_search data_generation_seed")
    if "vector_layout" in benchmark and not isinstance(benchmark["vector_layout"], dict):
        raise ValueError("vector_layout must be an object")
    generation = benchmark.get("data_generation_version", 1)
    if type(generation) is not int or generation != 1:
        raise ValueError("Invalid vector_search data_generation_version")
    for key in ("data_generator_backend", "data_generator_backend_version", "data_generation_hash"):
        if key in benchmark:
            value = benchmark[key]
            if not isinstance(value, str) or not value or value.strip() != value:
                raise ValueError(f"Invalid vector_search {key}")


@dataclass(frozen=True)
class SchemaVersionDecision:
    policy_name: str
    raw_version: Any
    normalized_version: str | None
    accepted: bool
    reason: str
    accepted_versions: str
    remediation: str

    def error_message(self) -> str:
        if self.raw_version is None or self.raw_version == "":
            rendered_version = "<missing>"
        else:
            rendered_version = repr(self.raw_version)
        return (
            f"Unsupported schema version for {self.policy_name}: {rendered_version}. "
            f"{self.policy_name} accepts {self.accepted_versions}. {self.remediation}"
        )


@dataclass(frozen=True)
class SchemaVersionPolicy:
    policy_name: str
    accepted_versions: tuple[str, ...]
    accepted_versions_description: str
    remediation: str
    accept_numeric_v2_family: bool = False
    legacy_fallback_version: str | None = None

    def evaluate(self, raw_version: Any) -> SchemaVersionDecision:
        version, problem = normalize_schema_version_value(raw_version)

        if problem is not None:
            return self._fallback_or_reject(raw_version, version, problem)

        assert version is not None
        if version in self.accepted_versions:
            return self._decision(raw_version, version, True, "accepted")

        if self.accept_numeric_v2_family and schema_version_major(version) == "2":
            return self._decision(raw_version, version, True, "accepted-forward-compatible-v2")

        if schema_version_major(version) == "2":
            reason = "unknown-v2"
        elif schema_version_major(version) == "1":
            reason = "legacy-v1"
        else:
            reason = "unsupported-major"
        return self._fallback_or_reject(raw_version, version, reason)

    def _fallback_or_reject(
        self,
        raw_version: Any,
        normalized_version: str | None,
        reason: str,
    ) -> SchemaVersionDecision:
        if self.legacy_fallback_version is not None:
            return self._decision(
                raw_version,
                self.legacy_fallback_version,
                True,
                f"legacy-fallback-{reason}",
            )
        return self._decision(raw_version, normalized_version, False, reason)

    def _decision(
        self,
        raw_version: Any,
        normalized_version: str | None,
        accepted: bool,
        reason: str,
    ) -> SchemaVersionDecision:
        return SchemaVersionDecision(
            policy_name=self.policy_name,
            raw_version=raw_version,
            normalized_version=normalized_version,
            accepted=accepted,
            reason=reason,
            accepted_versions=self.accepted_versions_description,
            remediation=self.remediation,
        )


def schema_version_major(version: str) -> str:
    return version.split(".", 1)[0]


def normalize_schema_version_value(raw_version: Any) -> tuple[str | None, str | None]:
    if raw_version is None:
        return None, "missing"
    if not isinstance(raw_version, str):
        return None, "malformed"
    version = raw_version.strip()
    if not version:
        return None, "missing"
    if not _NUMERIC_SCHEMA_VERSION_RE.fullmatch(version):
        return version, "malformed"
    return version, None


def supports_row_count_validation(version: Any) -> bool:
    return version in KNOWN_SCHEMA_V2_VERSIONS and tuple(map(int, version.split("."))) >= (2, 2)


def supports_round_trip_timing_fields(version: Any) -> bool:
    return version in KNOWN_SCHEMA_V2_VERSIONS and tuple(map(int, version.split("."))) >= (2, 4)


def supports_capture_and_vendor_fields(version: Any) -> bool:
    return version in KNOWN_SCHEMA_V2_VERSIONS and tuple(map(int, version.split("."))) >= (2, 5)


def supports_run_timeout_marker(version: Any) -> bool:
    return version in KNOWN_SCHEMA_V2_VERSIONS and tuple(map(int, version.split("."))) >= (2, 6)


def supports_stream_checks(version: Any) -> bool:
    return version in KNOWN_SCHEMA_V2_VERSIONS and tuple(map(int, version.split("."))) >= (2, 7)


def supports_qualification_receipt(version: Any) -> bool:
    return version in KNOWN_SCHEMA_V2_VERSIONS and tuple(map(int, version.split("."))) >= (2, 8)


def supports_two_run_tpch(version: Any) -> bool:
    return version in KNOWN_SCHEMA_V2_VERSIONS and tuple(map(int, version.split("."))) >= (2, 9)


def tpc_field_problem(data: dict[str, Any], version: Any) -> str | None:
    return _two_run_field_problem(data, version) or _throughput_test_2_start_problem(data, version)


def _throughput_test_2_start_problem(data: dict[str, Any], version: Any) -> str | None:
    summary = data.get("summary")
    metrics = summary.get("tpc_metrics") if isinstance(summary, dict) else None
    if not isinstance(metrics, dict) or "throughput_test_2_start" not in metrics:
        return None
    field = "summary.tpc_metrics.throughput_test_2_start"
    if not supports_throughput_test_2_start(version):
        return f"{field} requires schema version 2.18 or later, got {version!r}"
    if metrics["throughput_test_2_start"] != MAINTENANCE_TEST_END:
        return f"{field} must be {MAINTENANCE_TEST_END!r}, got {metrics['throughput_test_2_start']!r}"
    return None


def _two_run_field_problem(data: dict[str, Any], version: Any) -> str | None:
    phases = data.get("phases")
    summary = data.get("summary")
    metrics = summary.get("tpc_metrics") if isinstance(summary, dict) else None
    queries = data.get("queries")
    run_rows = (
        [index for index, query in enumerate(queries) if isinstance(query, dict) and "run" in query]
        if isinstance(queries, list)
        else []
    )
    recorded = []
    if isinstance(phases, dict) and "power_test_2" in phases:
        recorded.append("phases.power_test_2")
    if isinstance(metrics, dict) and "reported_run" in metrics:
        recorded.append("summary.tpc_metrics.reported_run")
    if run_rows:
        recorded.append(f"queries[{run_rows[0]}].run")
    if recorded and not supports_two_run_tpch(version):
        return f"{recorded[0]} requires schema version 2.9 or later, got {version!r}"
    for index in run_rows:
        run = queries[index]["run"]
        if isinstance(run, bool) or run != 2:
            return f"queries[{index}].run must be 2, got {run!r}"
    if isinstance(metrics, dict) and "reported_run" in metrics:
        reported = metrics["reported_run"]
        if isinstance(reported, bool) or reported not in (1, 2):
            return f"summary.tpc_metrics.reported_run must be 1 or 2, got {reported!r}"
    return None


def predates_qualification_receipt(version: Any) -> bool:
    return version in KNOWN_SCHEMA_V2_VERSIONS and not supports_qualification_receipt(version)


def supports_tpcdi_block(version: Any) -> bool:
    return version in KNOWN_SCHEMA_V2_VERSIONS and tuple(map(int, version.split("."))) >= (2, 10)


def supports_native_tpcdi_source(version: Any) -> bool:
    return version in KNOWN_SCHEMA_V2_VERSIONS and tuple(map(int, version.split("."))) >= (2, 11)


def supports_tpcdi_etl_platform(version: Any) -> bool:
    return version in KNOWN_SCHEMA_V2_VERSIONS and tuple(map(int, version.split("."))) >= (2, 12)


def supports_vector_search_metrics(version: Any) -> bool:
    return version in KNOWN_SCHEMA_V2_VERSIONS and tuple(map(int, version.split("."))) >= (2, 13)


def supports_vector_recall_cohort(version: Any) -> bool:
    return version in KNOWN_SCHEMA_V2_VERSIONS and tuple(map(int, version.split("."))) >= (2, 15)


def supports_hnsw_settings_revision(version: Any) -> bool:
    return version in KNOWN_SCHEMA_V2_VERSIONS and tuple(map(int, version.split("."))) >= (2, 16)


def supports_benchbox_build(version: Any) -> bool:
    return version in KNOWN_SCHEMA_V2_VERSIONS and tuple(map(int, version.split("."))) >= (2, 17)


def supports_throughput_test_2_start(version: Any) -> bool:
    return version in KNOWN_SCHEMA_V2_VERSIONS and tuple(map(int, version.split("."))) >= (2, 18)


def supports_tpcdi_executed_audit(version: Any) -> bool:
    return version in KNOWN_SCHEMA_V2_VERSIONS and tuple(map(int, version.split("."))) >= (2, 14)


def tpcdi_version_problem(benchmark: Any, version: Any) -> str | None:
    block = benchmark.get("tpcdi") if isinstance(benchmark, Mapping) else None
    if not isinstance(block, Mapping):
        return None
    source = block.get("source")
    if (
        isinstance(source, Mapping)
        and source.get("provider") in ("benchbox-datagen", "benchbox-datagen-downsampled")
        and not supports_native_tpcdi_source(version)
    ):
        return "The native TPC-DI source requires result schema version 2.11 or later."
    etl = block.get("etl")
    if isinstance(etl, Mapping) and "platform" in etl and not supports_tpcdi_etl_platform(version):
        return "The TPC-DI ETL platform requires result schema version 2.12 or later."
    audit = block.get("audit")
    if supports_tpcdi_executed_audit(version):
        receipt = audit.get("executed_sql_sha256") if isinstance(audit, Mapping) else None
        if not isinstance(receipt, str) or re.fullmatch("[0-9a-f]{64}", receipt) is None:
            return "The TPC-DI audit requires an executed SQL SHA-256 receipt in result schema version 2.14 or later."
    elif isinstance(audit, Mapping) and "executed_sql_sha256" in audit:
        return "The TPC-DI executed audit SQL receipt requires result schema version 2.14 or later."
    return None


def result_schema_version_value(data: dict[str, Any]) -> Any:
    if not isinstance(data, dict):
        return None
    if "result_schema_version" in data and "version" in data:
        result_version, result_problem = normalize_schema_version_value(data.get("result_schema_version"))
        legacy_version, legacy_problem = normalize_schema_version_value(data.get("version"))
        if result_problem or legacy_problem or result_version != legacy_version:
            raise ValueError("result_schema_version and version must match when both are present")
    if "result_schema_version" in data:
        return data.get("result_schema_version")
    if "version" in data:
        return data.get("version")
    return data.get("schema_version")


PRODUCER_SCHEMA_POLICY = SchemaVersionPolicy(
    policy_name="producer result schema policy",
    accepted_versions=(CURRENT_SCHEMA_VERSION,),
    accepted_versions_description=f"current producer schema version {CURRENT_SCHEMA_VERSION}",
    remediation="Use the current BenchBox exporter to write new result bundles.",
)

RUNTIME_SCHEMA_POLICY = SchemaVersionPolicy(
    policy_name="runtime result schema policy",
    accepted_versions=KNOWN_SCHEMA_V2_VERSIONS,
    accepted_versions_description=_KNOWN_SCHEMA_V2_DESCRIPTION,
    remediation="Re-export the result using a BenchBox version that writes a supported schema.",
)

LOADER_SCHEMA_POLICY = SchemaVersionPolicy(
    policy_name="runtime loader schema policy",
    accepted_versions=KNOWN_SCHEMA_V2_VERSIONS,
    accepted_versions_description=_KNOWN_SCHEMA_V2_DESCRIPTION,
    remediation="Re-export the result using a BenchBox version that writes a supported schema.",
)

NORMALIZER_SCHEMA_POLICY = SchemaVersionPolicy(
    policy_name="normalizer schema policy",
    accepted_versions=KNOWN_SCHEMA_V2_VERSIONS,
    accepted_versions_description=f"known v2 {_KNOWN_SCHEMA_V2_DESCRIPTION}; all other shapes use legacy fallback",
    remediation="Use a known v2 result bundle for exact field mapping, or rely on legacy best-effort extraction.",
    legacy_fallback_version=LEGACY_NORMALIZED_SCHEMA_VERSION,
)

PUBLIC_SUBMISSION_SCHEMA_POLICY = SchemaVersionPolicy(
    policy_name="public submission schema policy",
    accepted_versions=KNOWN_SCHEMA_V2_VERSIONS,
    accepted_versions_description=(
        f"numeric schema version family 2.x; the current producer schema version is {CURRENT_SCHEMA_VERSION}"
    ),
    remediation="Re-export the bundle with BenchBox if the top-level version is missing or malformed.",
    accept_numeric_v2_family=True,
)

EXPLORER_INPUT_SCHEMA_POLICY = SchemaVersionPolicy(
    policy_name="explorer input schema policy",
    accepted_versions=KNOWN_SCHEMA_V2_VERSIONS,
    accepted_versions_description=_KNOWN_SCHEMA_V2_DESCRIPTION,
    remediation="Re-export or normalize the bundle before building explorer data.",
)


def detect_normalizer_schema_version(data: dict[str, Any]) -> str:
    decision = NORMALIZER_SCHEMA_POLICY.evaluate(result_schema_version_value(data))
    assert decision.accepted
    assert decision.normalized_version is not None
    return decision.normalized_version


def is_loader_supported_result_schema(data: dict[str, Any]) -> bool:
    return LOADER_SCHEMA_POLICY.evaluate(result_schema_version_value(data)).accepted
