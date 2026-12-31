from __future__ import annotations

import json
import logging
import math
import os
import uuid
from pathlib import Path
from typing import Any

from _project.scripts.explorer_pipeline.contract import (
    CORPUS_RESULT_COLUMNS,
    EXPLORER_CORPUS_READ_MODEL_VERSION,
    EXPLORER_HARDWARE_READ_MODEL_VERSION,
    EXPLORER_MONEY_READ_MODEL_VERSION,
    EXPLORER_PRODUCER_READ_MODEL_VERSION,
    EXPLORER_QPH_READ_MODEL_VERSION,
    EXPLORER_READ_MODEL_VERSION,
    EXPLORER_RESOURCE_SETTINGS_READ_MODEL_VERSION,
    EXPLORER_SEQUENCE_READ_MODEL_VERSION,
    EXPLORER_TABLE_MODE_READ_MODEL_VERSION,
    EXPLORER_TRANSLATOR_READ_MODEL_VERSION,
    EXPLORER_WORKLOAD_READ_MODEL_VERSION,
    HARDWARE_RESULT_COLUMNS,
    IDENTITY_MEDIAN_COLUMNS,
    MONEY_RESULT_COLUMNS,
    QPH_RESULT_COLUMNS,
    RESULT_LANE_SCORE_COLUMNS,
    SELECTABLE_READ_MODEL_VERSIONS,
    SEQUENCE_COHORT_COLUMNS,
    TABLE_MODE_COHORT_COLUMNS,
    TABLE_MODE_RESULT_COLUMNS,
    TRANSLATOR_RESULT_COLUMNS,
    WORKLOAD_COHORT_COLUMNS,
)
from _project.scripts.explorer_pipeline.medians import UNTUNED, IdentityMedian, cohort_key_text
from _project.scripts.explorer_pipeline.models import (
    BenchmarkSummary,
    DetailResult,
    ManifestEntry,
    PlatformRow,
    QueryDisplayTiming,
    TimingEligibility,
    display_timing_is_valid,
    is_ranking_eligible,
    timing_eligibility,
    timing_exclusion_reason,
)
from _project.scripts.explorer_pipeline.ranking import rank_platforms
from _project.scripts.explorer_pipeline.transformer import normalize_cpu_family
from benchbox.core.results.resource_settings import RESOURCE_FIELDS

logger = logging.getLogger(__name__)

_SummaryKey = tuple[str, float, str, int | None, str | None, str | None, str | None, str]

_SNAPSHOT_CONFIG = {"storage_compatibility_version": "v0.10.0"}

_COHORT_PLATFORM_REQUIRED_KEYS = frozenset({"platform_id", "platform", "result_id", "short_id", "trust_label"})

_NORMALIZED_COST_COLUMNS = [
    ("normalized_cost_usd", "DOUBLE"),
    ("cost_model_version", "VARCHAR"),
    ("cost_model_source", "VARCHAR"),
    ("cost_scope", "VARCHAR"),
    ("cost_status", "VARCHAR"),
    ("billing_unit", "VARCHAR"),
    ("pricing_region", "VARCHAR"),
    ("estimated_cost_usd", "DOUBLE"),
    ("cost_estimate_method", "VARCHAR"),
    ("cost_estimate_source", "VARCHAR"),
    ("cost_estimate_pricing_date", "VARCHAR"),
    ("cost_estimate_assumptions", "VARCHAR"),
]

_ENVIRONMENT_FACET_COLUMNS = [
    ("deployment_class", "VARCHAR"),
    ("cloud_provider", "VARCHAR"),
    ("cloud_region", "VARCHAR"),
    ("instance_or_warehouse", "VARCHAR"),
    ("storage_format", "VARCHAR"),
]

_LEGACY_COST_DEPLOYMENT_COLUMNS = [
    ("instance_type", "VARCHAR"),
    ("warehouse_size", "VARCHAR"),
    ("node_count", "INTEGER"),
    ("cluster_size", "VARCHAR"),
    ("storage_tier", "VARCHAR"),
]

_COST_SCOPES = frozenset({"compute_only", "compute_plus_storage"})
_COST_STATUSES = frozenset({"normalized", "not_applicable_local", "unavailable", "estimated", "not_comparable_gateway"})


def _finite_float_or_none(entry: ManifestEntry, key: str, value: Any) -> float | None:
    if value is None:
        return None
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f"{entry.result_id}: normalized_cost.{key} must be finite; got {value!r}")
    return parsed


def _finite_or_none(value: float | None) -> float | None:
    return value if value is not None and math.isfinite(value) else None


def _required_cost_string(entry: ManifestEntry, value: Any, key: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{entry.result_id}: normalized_cost.{key} must be a non-empty string")
    return value


def _required_cost_choice(entry: ManifestEntry, value: Any, key: str, choices: frozenset[str]) -> str:
    checked = _required_cost_string(entry, value, key)
    if checked not in choices:
        raise ValueError(f"{entry.result_id}: normalized_cost.{key} must be one of {sorted(choices)}; got {value!r}")
    return checked


def _optional_cost_string(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return value


def _normalized_cost_column_values(entry: ManifestEntry) -> tuple:
    cost = entry.normalized_cost
    assumptions = cost.cost_estimate_assumptions
    return (
        _finite_float_or_none(entry, "normalized_cost_usd", cost.normalized_cost_usd),
        _required_cost_string(entry, cost.cost_model_version, "cost_model_version"),
        _required_cost_string(entry, cost.cost_model_source, "cost_model_source"),
        _required_cost_choice(entry, cost.cost_scope, "cost_scope", _COST_SCOPES),
        _required_cost_choice(entry, cost.cost_status, "cost_status", _COST_STATUSES),
        _required_cost_string(entry, cost.billing_unit, "billing_unit"),
        _required_cost_string(entry, cost.pricing_region, "pricing_region"),
        _finite_float_or_none(entry, "estimated_cost_usd", cost.estimated_cost_usd),
        _optional_cost_string(cost.cost_estimate_method),
        _optional_cost_string(cost.cost_estimate_source),
        _optional_cost_string(cost.cost_estimate_pricing_date),
        json.dumps(list(assumptions)) if assumptions else None,
    )


def _environment_facet_column_values(entry: ManifestEntry) -> tuple:
    return (
        entry.deployment_class,
        entry.cloud_provider,
        entry.cloud_region,
        entry.instance_or_warehouse,
        entry.storage_format,
    )


def _legacy_cost_deployment_column_values(entry: ManifestEntry) -> tuple:
    deployment = entry.normalized_cost.deployment
    return (
        deployment.instance_type,
        deployment.warehouse_size,
        deployment.node_count,
        deployment.cluster_size,
        deployment.storage_tier,
    )


def _platform_row_timing_eligibility(row: PlatformRow, query_count: int) -> TimingEligibility:
    display_timings = [
        QueryDisplayTiming(query_id=query_id, display_ms=display_ms, sample_count=0)
        for query_id, display_ms in row.timings.items()
    ]
    return timing_eligibility(display_timings, query_count)


def _entry_timing_eligibility(entry: ManifestEntry) -> TimingEligibility:
    return TimingEligibility(
        has_display_timing=entry.has_display_timing,
        logical_query_count=entry.logical_query_count,
        valid_query_count=entry.valid_query_count,
        missing_query_count=entry.missing_query_count,
        zero_timing_count=entry.zero_timing_count,
        display_exclusion_reason=entry.display_exclusion_reason,
        comparison_exclusion_reason=entry.comparison_exclusion_reason,
    )


class DuckDBSnapshotBuilder:
    _COLUMNS = [
        ("result_id", "VARCHAR"),
        ("benchmark", "VARCHAR"),
        ("scale_factor", "DOUBLE"),
        ("platform", "VARCHAR"),
        ("driver_version", "VARCHAR"),
        ("run_date", "VARCHAR"),
        ("power_score", "DOUBLE"),
        ("total_duration_s", "DOUBLE"),
        ("geomean_ms", "DOUBLE"),
        ("display_geomean_ms", "DOUBLE"),
        ("query_count", "INTEGER"),
        ("logical_query_count", "INTEGER"),
        ("has_display_timing", "BOOLEAN"),
        ("valid_query_count", "INTEGER"),
        ("missing_query_count", "INTEGER"),
        ("zero_timing_count", "INTEGER"),
        ("display_exclusion_reason", "VARCHAR"),
        ("comparison_exclusion_reason", "VARCHAR"),
        ("ranking_exclusion_reason", "VARCHAR"),
        ("trust_label", "VARCHAR"),
        ("visibility", "VARCHAR"),
        ("funding", "VARCHAR"),
        ("platform_version", "VARCHAR"),
        ("execution_mode", "VARCHAR"),
        ("tuning_mode", "VARCHAR"),
        ("tuning_hash", "VARCHAR"),
        ("test_type", "VARCHAR"),
        ("validation_status", "VARCHAR"),
        ("cost_usd", "DOUBLE"),
        *_NORMALIZED_COST_COLUMNS,
        *_ENVIRONMENT_FACET_COLUMNS,
        *_LEGACY_COST_DEPLOYMENT_COLUMNS,
        ("benchmark_support_status", "VARCHAR"),
        ("throughput_at_size", "DOUBLE"),
        ("stream_count", "INTEGER"),
    ]

    def build(self, entries: list[ManifestEntry], output_path: Path) -> None:
        try:
            import duckdb
        except ImportError as exc:
            raise ImportError(
                "duckdb is required for DuckDBSnapshotBuilder. Install the explorer dependency set with: uv sync --extra explorer"
            ) from exc

        col_names = [name for name, _ in self._COLUMNS]
        _sentinel = self._entry_to_tuple(
            ManifestEntry(
                result_id="",
                benchmark="",
                scale_factor=0.0,
                platform="",
                driver_version=None,
                run_date="",
                power_score=None,
                total_duration_s=0.0,
                query_count=0,
                trust_label="",
                visibility="",
            )
        )
        if len(_sentinel) != len(col_names):
            raise AssertionError(
                f"_entry_to_tuple returns {len(_sentinel)} values but _COLUMNS has {len(col_names)} columns"
            )

        output_path.parent.mkdir(parents=True, exist_ok=True)
        candidate_path = self._candidate_path(output_path)

        col_defs = ", ".join(f"{name} {dtype}" for name, dtype in self._COLUMNS)

        rows = [self._entry_to_tuple(e) for e in entries]

        try:
            with duckdb.connect(str(candidate_path), config=_SNAPSHOT_CONFIG) as con:
                self._create_metadata(con)
                con.execute(f"CREATE TABLE results ({col_defs})")
                if rows:
                    placeholders = ", ".join("?" * len(col_names))
                    con.executemany(f"INSERT INTO results VALUES ({placeholders})", rows)
            os.replace(candidate_path, output_path)
        finally:
            self._cleanup_candidate(candidate_path)

        logger.info("Wrote %d rows to %s", len(rows), output_path)

    def build_full(
        self,
        entries: list[ManifestEntry],
        details_map: dict[str, DetailResult],
        summaries: list[tuple[_SummaryKey, BenchmarkSummary]],
        short_id_map: dict[str, str],
        full_to_short: dict[str, str],
        meta: dict[str, Any],
        bundle_url_prefix: str,
        output_path: Path,
        read_model_version: int = EXPLORER_READ_MODEL_VERSION,
        medians: list[IdentityMedian] | None = None,
    ) -> None:
        if read_model_version not in SELECTABLE_READ_MODEL_VERSIONS:
            raise ValueError(
                f"unsupported read model version {read_model_version}; choose one of {list(SELECTABLE_READ_MODEL_VERSIONS)}"
            )
        try:
            import duckdb
        except ImportError as exc:
            raise ImportError(
                "duckdb is required for DuckDBSnapshotBuilder. Install the explorer dependency set with: uv sync --extra explorer"
            ) from exc

        output_path.parent.mkdir(parents=True, exist_ok=True)
        candidate_path = self._candidate_path(output_path)

        prefix = bundle_url_prefix.rstrip("/")

        try:
            with duckdb.connect(str(candidate_path), config=_SNAPSHOT_CONFIG) as con:
                self._create_schema(con, read_model_version)
                self._create_metadata(con, read_model_version)
                self._populate_supporting_tables(con, entries, details_map)
                cohort_ranking_reasons = self._result_ranking_reasons(summaries)
                self._populate_results(con, entries, details_map, prefix, cohort_ranking_reasons, read_model_version)
                self._populate_result_basis_availability(con, entries, details_map)
                self._populate_query_display_timings(con, entries, details_map)
                self._populate_query_executions(con, entries, details_map)
                self._populate_benchmark_matrix_cells(con, summaries, read_model_version)
                entries_by_result = {entry.result_id: entry for entry in entries}
                self._populate_benchmark_rankings(con, summaries, full_to_short, entries_by_result, read_model_version)
                self._populate_cohort_metadata(con, meta, summaries, entries_by_result, read_model_version)
                self._populate_meta_leaderboard(con, meta, read_model_version)
                self._populate_short_ids(con, short_id_map)
                if read_model_version >= EXPLORER_RESOURCE_SETTINGS_READ_MODEL_VERSION:
                    self._populate_resource_settings(con, entries, details_map)
                if read_model_version >= EXPLORER_PRODUCER_READ_MODEL_VERSION:
                    self._populate_result_producer(con, entries)
                if read_model_version >= EXPLORER_CORPUS_READ_MODEL_VERSION:
                    self._populate_result_lane_scores(con, entries)
                    self._populate_identity_medians(con, medians or [])
            os.replace(candidate_path, output_path)
        finally:
            self._cleanup_candidate(candidate_path)

        logger.info("Built full DuckDB browser store (%d results) at %s", len(entries), output_path)

    @staticmethod
    def _result_ranking_reasons(summaries: list[tuple[_SummaryKey, BenchmarkSummary]]) -> dict[str, str]:
        rows_by_result: dict[str, list[str | None]] = {}
        for _, summary in summaries:
            for row in summary.platforms:
                rows_by_result.setdefault(row.result_id, []).append(row.ranking_exclusion_reason)
        return {
            result_id: next(reason for reason in reasons if reason is not None)
            for result_id, reasons in rows_by_result.items()
            if all(reason is not None for reason in reasons)
        }

    @staticmethod
    def _candidate_path(output_path: Path) -> Path:
        return output_path.with_name(f".{output_path.name}.{uuid.uuid4().hex}.tmp")

    @staticmethod
    def _cleanup_candidate(candidate_path: Path) -> None:
        for path in (candidate_path, candidate_path.with_name(candidate_path.name + ".wal")):
            try:
                path.unlink()
            except FileNotFoundError:
                pass

    def _create_schema(self, con: Any, read_model_version: int = EXPLORER_READ_MODEL_VERSION) -> None:
        con.execute("""
            CREATE TABLE result_environment (
                result_id   VARCHAR PRIMARY KEY,
                os          VARCHAR,
                arch        VARCHAR,
                cpu_count   INTEGER,
                memory_gb   DOUBLE,
                python      VARCHAR,
                cpu_model   VARCHAR,
                cpu_family  VARCHAR,
                cpu_identity_provenance VARCHAR,
                client_region VARCHAR,
                client_cloud VARCHAR,
                statement_overhead_min_ms DOUBLE,
                statement_overhead_median_ms DOUBLE,
                link_status VARCHAR
            )
        """)
        con.execute("""
            CREATE TABLE result_phase_durations (
                result_id  VARCHAR NOT NULL,
                phase      VARCHAR NOT NULL,
                duration_s DOUBLE  NOT NULL,
                PRIMARY KEY (result_id, phase)
            )
        """)
        con.execute("""
            CREATE TABLE result_basis_availability (
                result_id               VARCHAR PRIMARY KEY,
                has_warmup              BOOLEAN NOT NULL,
                measurement_pass_count  INTEGER NOT NULL,
                warmup_status           VARCHAR NOT NULL,
                available_bases         VARCHAR NOT NULL,
                varying_pass_queries    VARCHAR
            )
        """)
        con.execute(
            """
            CREATE TABLE results (
                result_id            VARCHAR  PRIMARY KEY,
                benchmark            VARCHAR  NOT NULL,
                scale_factor         DOUBLE   NOT NULL,
                platform             VARCHAR  NOT NULL,
                platform_id          VARCHAR  NOT NULL,
                variant_id           VARCHAR  NOT NULL,
                variant_label        VARCHAR  NOT NULL,
                requested_execution_engine VARCHAR NOT NULL,
                gateway_name         VARCHAR,
                gateway_routed       BOOLEAN  NOT NULL,
                driver_version       VARCHAR,
                run_date             VARCHAR  NOT NULL,
                power_score          DOUBLE,
                total_duration_s     DOUBLE   NOT NULL,
                geomean_ms           DOUBLE,
                display_geomean_ms   DOUBLE,
                query_count          INTEGER  NOT NULL,
                logical_query_count  INTEGER  NOT NULL,
                has_display_timing   BOOLEAN  NOT NULL,
                valid_query_count    INTEGER  NOT NULL,
                missing_query_count  INTEGER  NOT NULL,
                zero_timing_count    INTEGER  NOT NULL,
                display_exclusion_reason    VARCHAR,
                comparison_exclusion_reason VARCHAR,
                ranking_exclusion_reason    VARCHAR,
                trust_label          VARCHAR  NOT NULL,
                visibility           VARCHAR  NOT NULL,
                funding              VARCHAR  NOT NULL,
                platform_version     VARCHAR,
                execution_mode       VARCHAR,
                tuning_mode          VARCHAR,
                tuning_hash          VARCHAR,
                requested_config_hash VARCHAR,
                applied_ledger_hash   VARCHAR,
                tuning_validation_status VARCHAR,
                applied_receipt      VARCHAR,
                override_rules       VARCHAR,
                override_evidence    VARCHAR,
                override_approver    VARCHAR,
                override_expires     VARCHAR,
                query_id_repairs     VARCHAR,
                tuning_policy_generation VARCHAR,
                template_evidence      VARCHAR,
                test_type            VARCHAR,
                validation_status    VARCHAR,
                cost_usd             DOUBLE,
                normalized_cost_usd  DOUBLE,
                cost_model_version   VARCHAR,
                cost_model_source    VARCHAR,
                cost_scope           VARCHAR,
                cost_status          VARCHAR  NOT NULL,
                billing_unit         VARCHAR,
                pricing_region       VARCHAR,
                estimated_cost_usd   DOUBLE,
                cost_estimate_method VARCHAR,
                cost_estimate_source VARCHAR,
                cost_estimate_pricing_date VARCHAR,
                cost_estimate_assumptions VARCHAR,
                deployment_class     VARCHAR,
                cloud_provider       VARCHAR,
                cloud_region         VARCHAR,
                instance_or_warehouse VARCHAR,
                storage_format       VARCHAR,
                instance_type        VARCHAR,
                warehouse_size       VARCHAR,
                node_count           INTEGER,
                cluster_size         VARCHAR,
                storage_tier         VARCHAR,
                compliance_class     VARCHAR,
                is_ranking_eligible  BOOLEAN  NOT NULL,
                has_plans            BOOLEAN  NOT NULL,
                plans_published      BOOLEAN  NOT NULL,
                has_tuning           BOOLEAN  NOT NULL,
                bundle_download_url  VARCHAR  NOT NULL,
                physical_mechanisms   VARCHAR,
                physical_rendering_id VARCHAR,
                benchmark_support_status VARCHAR,
                throughput_at_size   DOUBLE,
                stream_count         INTEGER,
                power_score_source   VARCHAR"""
            + self._translator_ddl(read_model_version)
            + self._qph_ddl(read_model_version)
            + self._hardware_ddl(read_model_version)
            + self._corpus_ddl(read_model_version)
            + self._workload_ddl(read_model_version)
            + self._money_ddl(read_model_version)
            + self._table_mode_ddl(TABLE_MODE_RESULT_COLUMNS, read_model_version)
            + """
            )
        """
        )
        con.execute(f"""
            CREATE VIEW result_detail_metrics AS
            SELECT
                r.result_id,
                r.benchmark,
                r.scale_factor,
                r.platform,
                r.platform_id,
                r.variant_id,
                r.variant_label,
                r.requested_execution_engine,
                r.gateway_name,
                r.gateway_routed,
                r.driver_version,
                r.run_date,
                r.power_score,
                r.total_duration_s,
                r.geomean_ms,
                r.display_geomean_ms,
                r.query_count,
                r.logical_query_count,
                r.has_display_timing,
                r.valid_query_count,
                r.missing_query_count,
                r.zero_timing_count,
                r.display_exclusion_reason,
                r.comparison_exclusion_reason,
                r.ranking_exclusion_reason,
                r.trust_label,
                r.visibility,
                r.funding,
                r.platform_version,
                r.execution_mode,
                r.tuning_mode,
                r.tuning_hash,
                r.requested_config_hash,
                r.applied_ledger_hash,
                r.tuning_validation_status,
                r.applied_receipt,
                r.override_rules,
                r.override_evidence,
                r.override_approver,
                r.override_expires,
                r.query_id_repairs,
                r.tuning_policy_generation,
                r.template_evidence,
                r.test_type,
                r.validation_status,
                r.cost_usd,
                r.normalized_cost_usd,
                r.cost_model_version,
                r.cost_model_source,
                r.cost_scope,
                r.cost_status,
                r.billing_unit,
                r.pricing_region,
                r.estimated_cost_usd,
                r.cost_estimate_method,
                r.cost_estimate_source,
                r.cost_estimate_pricing_date,
                r.cost_estimate_assumptions,
                r.deployment_class,
                r.cloud_provider,
                r.cloud_region,
                r.instance_or_warehouse,
                r.instance_type,
                r.warehouse_size,
                r.node_count,
                r.cluster_size,
                r.storage_format,
                r.storage_tier,
                r.compliance_class,
                r.has_plans,
                r.plans_published,
                r.has_tuning,
                r.bundle_download_url,
                r.physical_mechanisms,
                r.physical_rendering_id,
                r.benchmark_support_status,
                r.throughput_at_size,
                r.stream_count,
                r.power_score_source,{self._hardware_view_columns(read_model_version)}{self._corpus_view_columns(read_model_version)}{self._workload_view_columns(read_model_version)}{self._money_view_columns(read_model_version)}{self._table_mode_view_columns(read_model_version)}
                e.os,
                e.arch,
                e.cpu_count,
                e.memory_gb,
                e.python,
                e.cpu_model,
                e.cpu_family,
                e.cpu_identity_provenance,
                e.client_region,
                e.client_cloud,
                e.statement_overhead_min_ms,
                e.statement_overhead_median_ms,
                e.link_status
            FROM results r
            LEFT JOIN result_environment e USING (result_id)
        """)
        con.execute("""
            CREATE TABLE query_display_timings (
                result_id    VARCHAR  NOT NULL,
                query_id     VARCHAR  NOT NULL,
                display_ms   DOUBLE,
                sample_count INTEGER  NOT NULL,
                is_valid_display_timing BOOLEAN NOT NULL,
                timing_exclusion_reason VARCHAR,
                PRIMARY KEY (result_id, query_id)
            )
        """)
        con.execute("""
            CREATE TABLE query_executions (
                result_id    VARCHAR  NOT NULL,
                query_id     VARCHAR  NOT NULL,
                duration_ms  DOUBLE   NOT NULL,
                status       VARCHAR  NOT NULL,
                run_type     VARCHAR,
                iter         INTEGER,
                stream       INTEGER
            )
        """)
        con.execute("CREATE INDEX idx_query_executions_result ON query_executions (result_id)")
        self._create_matrix_cells_table(con, read_model_version)
        con.execute(
            """
            CREATE TABLE benchmark_rankings (
                benchmark                    VARCHAR  NOT NULL,
                scale_factor                 DOUBLE   NOT NULL,
                phase                        VARCHAR  NOT NULL,
                result_id                    VARCHAR  NOT NULL,
                platform_id                  VARCHAR  NOT NULL,
                variant_id                   VARCHAR  NOT NULL,
                variant_label                VARCHAR  NOT NULL,
                platform                     VARCHAR  NOT NULL,
                short_id                     VARCHAR  NOT NULL,
                trust_label                  VARCHAR  NOT NULL,
                funding                      VARCHAR  NOT NULL,
                tuning_mode                  VARCHAR,
                tuning_hash                  VARCHAR,
                execution_mode               VARCHAR,
                compliance_class             VARCHAR,
                run_date                     VARCHAR  NOT NULL,
                is_ranking_eligible          BOOLEAN  NOT NULL,
                has_display_timing           BOOLEAN  NOT NULL,
                logical_query_count           INTEGER  NOT NULL,
                valid_query_count            INTEGER  NOT NULL,
                missing_query_count          INTEGER  NOT NULL,
                zero_timing_count            INTEGER  NOT NULL,
                display_exclusion_reason     VARCHAR,
                comparison_exclusion_reason  VARCHAR,
                ranking_exclusion_reason     VARCHAR,
                power_score                  DOUBLE,
                display_geomean_ms           DOUBLE,
                sample_geomean_ms            DOUBLE,
                cost_usd                     DOUBLE,
                primary_metric               VARCHAR  NOT NULL,
                primary_order                VARCHAR  NOT NULL,
                rank                         INTEGER,
                total_in_cohort              INTEGER  NOT NULL,
                cohort_ranked_count          INTEGER  NOT NULL,
                cohort_ranking_exclusion_reason VARCHAR,
                percentile_p50               DOUBLE,
                percentile_p90               DOUBLE,
                percentile_p95               DOUBLE,
                percentile_p99               DOUBLE,
                speedup_vs_best              DOUBLE,
                speedup_vs_slowest_in_cohort DOUBLE,
                throughput_at_size           DOUBLE,
                stream_count                 INTEGER,
                power_score_source           VARCHAR"""
            + self._qph_ddl(read_model_version)
            + self._corpus_ranking_ddl(read_model_version)
            + self._sequence_ddl(read_model_version)
            + self._workload_ddl(read_model_version)
            + self._money_ddl(read_model_version)
            + self._table_mode_ddl(TABLE_MODE_COHORT_COLUMNS, read_model_version)
            + """,
                PRIMARY KEY (benchmark, scale_factor, phase, result_id)
            )
        """
        )
        con.execute("CREATE INDEX idx_benchmark_rankings_cohort ON benchmark_rankings (benchmark, scale_factor, phase)")
        con.execute(
            """
            CREATE VIEW platform_index_rows AS
            SELECT
                result_id,
                benchmark,
                scale_factor,
                platform,
                platform_id,
                variant_id,
                variant_label,
                requested_execution_engine,
                gateway_name,
                gateway_routed,
                driver_version,
                run_date,
                power_score,
                total_duration_s,
                geomean_ms,
                display_geomean_ms,
                query_count,
                logical_query_count,
                has_display_timing,
                valid_query_count,
                missing_query_count,
                zero_timing_count,
                display_exclusion_reason,
                comparison_exclusion_reason,
                ranking_exclusion_reason,
                trust_label,
                funding,
                tuning_mode,
                execution_mode,
                compliance_class,
                cost_usd,
                normalized_cost_usd,
                cost_model_version,
                cost_model_source,
                cost_scope,
                cost_status,
                billing_unit,
                pricing_region,
                estimated_cost_usd,
                cost_estimate_method,
                cost_estimate_source,
                cost_estimate_pricing_date,
                cost_estimate_assumptions,
                deployment_class,
                cloud_provider,
                cloud_region,
                instance_or_warehouse,
                instance_type,
                warehouse_size,
                node_count,
                cluster_size,
                storage_format,
                storage_tier,
                power_score_source"""
            + self._qph_view_columns(read_model_version)
            + """
            FROM results
        """
        )
        self._create_cohort_tables(con, read_model_version)
        self._create_versioned_tables(con, read_model_version)

    def _create_matrix_cells_table(self, con: Any, read_model_version: int) -> None:
        con.execute(
            """
            CREATE TABLE benchmark_matrix_cells (
                benchmark    VARCHAR  NOT NULL,
                scale_factor DOUBLE   NOT NULL,
                phase        VARCHAR  NOT NULL,
                result_id    VARCHAR  NOT NULL,
                platform_id  VARCHAR  NOT NULL,
                query_id     VARCHAR  NOT NULL,
                display_ms   DOUBLE,
                is_valid_display_timing BOOLEAN NOT NULL,
                timing_exclusion_reason VARCHAR,
                stream_count INTEGER"""
            + self._sequence_ddl(read_model_version)
            + self._workload_ddl(read_model_version)
            + self._table_mode_ddl(TABLE_MODE_COHORT_COLUMNS, read_model_version)
            + """,
                PRIMARY KEY (benchmark, scale_factor, phase, result_id, query_id)
            )
        """
        )
        con.execute("CREATE INDEX idx_matrix_cells_cohort ON benchmark_matrix_cells (benchmark, scale_factor, phase)")

    def _create_cohort_tables(self, con: Any, read_model_version: int) -> None:
        con.execute(
            """
            CREATE TABLE cohort_metadata (
                cohort_key       VARCHAR  NOT NULL,
                benchmark        VARCHAR  NOT NULL,
                scale_factor     DOUBLE   NOT NULL,
                phase            VARCHAR  NOT NULL,
                cohort_label     VARCHAR  NOT NULL,
                cohort_href      VARCHAR  NOT NULL,
                platform_count   INTEGER  NOT NULL,
                cohort_ranked_count INTEGER NOT NULL,
                cohort_ranking_exclusion_reason VARCHAR,
                primary_metric   VARCHAR  NOT NULL,
                primary_order    VARCHAR  NOT NULL,
                platform_id      VARCHAR  NOT NULL,
                variant_id       VARCHAR  NOT NULL,
                variant_label    VARCHAR  NOT NULL,
                platform         VARCHAR  NOT NULL,
                result_id        VARCHAR  NOT NULL,
                short_id         VARCHAR  NOT NULL,
                tuning_mode      VARCHAR,
                trust_label      VARCHAR  NOT NULL,
                has_display_timing BOOLEAN NOT NULL,
                logical_query_count INTEGER NOT NULL,
                valid_query_count INTEGER NOT NULL,
                missing_query_count INTEGER NOT NULL,
                zero_timing_count INTEGER NOT NULL,
                display_exclusion_reason VARCHAR,
                comparison_exclusion_reason VARCHAR,
                ranking_exclusion_reason VARCHAR,
                rank             INTEGER,
                metric_value     DOUBLE,
                speedup_vs_best  DOUBLE,
                stream_count     INTEGER"""
            + self._money_ddl(read_model_version)
            + self._table_mode_ddl(TABLE_MODE_COHORT_COLUMNS, read_model_version)
            + """,
                PRIMARY KEY (cohort_key, result_id)
            )
        """
        )
        con.execute("CREATE INDEX idx_cohort_metadata_key ON cohort_metadata (cohort_key)")
        con.execute("CREATE INDEX idx_cohort_metadata_platform ON cohort_metadata (cohort_key, platform_id)")
        con.execute(f"""
            CREATE TABLE meta_leaderboard (
                variant_id   VARCHAR  PRIMARY KEY,
                variant_label VARCHAR NOT NULL,
                platform_id  VARCHAR  NOT NULL,
                platform     VARCHAR  NOT NULL,
                avg_rank     DOUBLE,
                n_cohorts    INTEGER  NOT NULL{self._table_mode_ddl(TABLE_MODE_COHORT_COLUMNS, read_model_version)}
            )
        """)
        con.execute("""
            CREATE TABLE short_ids (
                short_id   VARCHAR  PRIMARY KEY,
                result_id  VARCHAR  NOT NULL UNIQUE
            )
        """)

    @staticmethod
    def _create_versioned_tables(con: Any, read_model_version: int) -> None:
        if read_model_version >= EXPLORER_RESOURCE_SETTINGS_READ_MODEL_VERSION:
            con.execute(
                "CREATE TABLE result_resource_settings ("
                "result_id VARCHAR PRIMARY KEY, thread_limit VARCHAR, thread_limit_applied BOOLEAN, "
                "thread_limit_note VARCHAR, memory_limit VARCHAR, memory_limit_applied BOOLEAN, "
                "memory_limit_note VARCHAR)"
            )
        if read_model_version >= EXPLORER_PRODUCER_READ_MODEL_VERSION:
            con.execute("CREATE TABLE result_producer (result_id VARCHAR PRIMARY KEY, producer VARCHAR NOT NULL)")
        if read_model_version >= EXPLORER_CORPUS_READ_MODEL_VERSION:
            con.execute(
                "CREATE TABLE result_lane_scores ("
                "result_id VARCHAR NOT NULL, lane VARCHAR NOT NULL, score DOUBLE, score_source VARCHAR NOT NULL, "
                "PRIMARY KEY (result_id, lane))"
            )
            con.execute(
                "CREATE TABLE identity_medians ("
                "cohort_key VARCHAR NOT NULL, lane VARCHAR NOT NULL, platform_id VARCHAR NOT NULL, "
                "variant_id VARCHAR NOT NULL, tuning_mode VARCHAR NOT NULL, comparison_version VARCHAR NOT NULL, "
                "version_is_release BOOLEAN NOT NULL, run_count INTEGER NOT NULL, median_score DOUBLE, "
                "spread DOUBLE, is_leaderboard_version BOOLEAN NOT NULL, rank INTEGER, "
                "total_in_cohort INTEGER NOT NULL, ranking_exclusion_reason VARCHAR, "
                "PRIMARY KEY (cohort_key, lane, variant_id, tuning_mode, comparison_version))"
            )

    @staticmethod
    def _translator_values(entry: ManifestEntry, read_model_version: int) -> tuple:
        if read_model_version < EXPLORER_TRANSLATOR_READ_MODEL_VERSION:
            return ()
        return (entry.translator_version, entry.translator_fork_sha, entry.translator_version_source)

    @staticmethod
    def _translator_ddl(read_model_version: int) -> str:
        if read_model_version < EXPLORER_TRANSLATOR_READ_MODEL_VERSION:
            return ""
        return "".join(f",\n                {name:<20} {dtype}" for name, dtype in TRANSLATOR_RESULT_COLUMNS)

    @staticmethod
    def _qph_ddl(read_model_version: int) -> str:
        if read_model_version < EXPLORER_QPH_READ_MODEL_VERSION:
            return ""
        return "".join(f",\n                {name:<20} {dtype}" for name, dtype in QPH_RESULT_COLUMNS)

    @staticmethod
    def _qph_view_columns(read_model_version: int) -> str:
        if read_model_version < EXPLORER_QPH_READ_MODEL_VERSION:
            return ""
        return ",\n                qphh_at_size,\n                qphds_at_size"

    @staticmethod
    def _qph_values(source: ManifestEntry | PlatformRow, read_model_version: int) -> tuple:
        if read_model_version < EXPLORER_QPH_READ_MODEL_VERSION:
            return ()
        return (
            source.qphh_at_size,
            source.qphds_at_size,
            json.dumps(source.load_scope) if source.load_scope is not None else None,
            json.dumps(source.transactional_steps, sort_keys=True) if source.transactional_steps else None,
        )

    @staticmethod
    def _hardware_values(entry: ManifestEntry, read_model_version: int) -> tuple:
        if read_model_version < EXPLORER_HARDWARE_READ_MODEL_VERSION:
            return ()
        return (
            entry.hardware_class,
            entry.hardware_score,
            entry.hardware_basis,
            entry.hardware_table_version,
            entry.service_size,
            entry.known_defect_reason,
            entry.benchbox_version,
            entry.benchbox_version_basis,
        )

    @staticmethod
    def _hardware_ddl(read_model_version: int) -> str:
        if read_model_version < EXPLORER_HARDWARE_READ_MODEL_VERSION:
            return ""
        return "".join(f",\n                {name:<20} {dtype}" for name, dtype in HARDWARE_RESULT_COLUMNS)

    @staticmethod
    def _hardware_view_columns(read_model_version: int) -> str:
        if read_model_version < EXPLORER_HARDWARE_READ_MODEL_VERSION:
            return ""
        return "".join(f"\n                r.{name}," for name, _ in HARDWARE_RESULT_COLUMNS)

    @staticmethod
    def _corpus_ddl(read_model_version: int) -> str:
        if read_model_version < EXPLORER_CORPUS_READ_MODEL_VERSION:
            return ""
        return "".join(f",\n                {name:<20} {dtype}" for name, dtype in CORPUS_RESULT_COLUMNS)

    @staticmethod
    def _corpus_view_columns(read_model_version: int) -> str:
        if read_model_version < EXPLORER_CORPUS_READ_MODEL_VERSION:
            return ""
        return "".join(f"\n                r.{name}," for name, _ in CORPUS_RESULT_COLUMNS)

    @staticmethod
    def _corpus_ranking_ddl(read_model_version: int) -> str:
        if read_model_version < EXPLORER_CORPUS_READ_MODEL_VERSION:
            return ""
        return (
            ",\n                cohort_key           VARCHAR  NOT NULL"
            ",\n                lane                 VARCHAR"
            ",\n                comparison_version   VARCHAR  NOT NULL"
        )

    @staticmethod
    def _sequence_ddl(read_model_version: int) -> str:
        if read_model_version < EXPLORER_SEQUENCE_READ_MODEL_VERSION:
            return ""
        return "".join(f",\n                {name:<20} {dtype}" for name, dtype in SEQUENCE_COHORT_COLUMNS)

    @staticmethod
    def _sequence_values(key: _SummaryKey, read_model_version: int) -> tuple:
        if read_model_version < EXPLORER_SEQUENCE_READ_MODEL_VERSION:
            return ()
        return (key[4],)

    @staticmethod
    def _workload_ddl(read_model_version: int) -> str:
        if read_model_version < EXPLORER_WORKLOAD_READ_MODEL_VERSION:
            return ""
        return "".join(f",\n                {name:<20} {dtype}" for name, dtype in WORKLOAD_COHORT_COLUMNS)

    @staticmethod
    def _workload_view_columns(read_model_version: int) -> str:
        if read_model_version < EXPLORER_WORKLOAD_READ_MODEL_VERSION:
            return ""
        return "".join(f"\n                r.{name}," for name, _ in WORKLOAD_COHORT_COLUMNS)

    @staticmethod
    def _workload_values(key: _SummaryKey, read_model_version: int) -> tuple:
        if read_model_version < EXPLORER_WORKLOAD_READ_MODEL_VERSION:
            return ()
        return (key[5],)

    @staticmethod
    def _workload_result_values(entry: ManifestEntry, read_model_version: int) -> tuple:
        if read_model_version < EXPLORER_WORKLOAD_READ_MODEL_VERSION:
            return ()
        return (entry.workload_revision,)

    @staticmethod
    def _table_mode_ddl(columns: tuple[tuple[str, str], ...], read_model_version: int) -> str:
        if read_model_version < EXPLORER_TABLE_MODE_READ_MODEL_VERSION:
            return ""
        return "".join(f",\n                {name:<20} {dtype}" for name, dtype in columns)

    @staticmethod
    def _table_mode_view_columns(read_model_version: int) -> str:
        if read_model_version < EXPLORER_TABLE_MODE_READ_MODEL_VERSION:
            return ""
        return "".join(f"\n                r.{name}," for name, _ in TABLE_MODE_RESULT_COLUMNS)

    @staticmethod
    def _table_mode_result_values(entry: ManifestEntry, read_model_version: int) -> tuple:
        if read_model_version < EXPLORER_TABLE_MODE_READ_MODEL_VERSION:
            return ()
        return (entry.table_mode, entry.external_format)

    @staticmethod
    def _table_mode_key_values(key: _SummaryKey, read_model_version: int) -> tuple:
        return (key[7],) if read_model_version >= EXPLORER_TABLE_MODE_READ_MODEL_VERSION else ()

    @staticmethod
    def _table_mode_record_values(record: dict[str, Any], read_model_version: int) -> tuple:
        return (record["table_mode"],) if read_model_version >= EXPLORER_TABLE_MODE_READ_MODEL_VERSION else ()

    @staticmethod
    def _money_ddl(read_model_version: int) -> str:
        if read_model_version < EXPLORER_MONEY_READ_MODEL_VERSION:
            return ""
        return "".join(f",\n                {name} {kind}" for name, kind in MONEY_RESULT_COLUMNS)

    @staticmethod
    def _money_view_columns(read_model_version: int) -> str:
        if read_model_version < EXPLORER_MONEY_READ_MODEL_VERSION:
            return ""
        return "".join(f"\n                r.{name}," for name, _ in MONEY_RESULT_COLUMNS)

    @staticmethod
    def _money_values(entry: ManifestEntry | None, read_model_version: int) -> tuple:
        if read_model_version < EXPLORER_MONEY_READ_MODEL_VERSION:
            return ()
        if entry is None:
            return (None, None)
        return (entry.money_arithmetic, entry.money_float_exceptions)

    @staticmethod
    def _ranking_tuning_mode(row: PlatformRow, read_model_version: int) -> str | None:
        if read_model_version < EXPLORER_CORPUS_READ_MODEL_VERSION:
            return row.tuning_mode
        return row.tuning_mode or UNTUNED

    @staticmethod
    def _corpus_ranking_values(key: _SummaryKey, row: PlatformRow, read_model_version: int) -> tuple:
        if read_model_version < EXPLORER_CORPUS_READ_MODEL_VERSION:
            return ()
        return (cohort_key_text(key), row.lane, row.comparison_version)

    @staticmethod
    def _corpus_values(entry: ManifestEntry, read_model_version: int) -> tuple:
        if read_model_version < EXPLORER_CORPUS_READ_MODEL_VERSION:
            return ()
        return (
            entry.corpus_class,
            json.dumps(entry.corpus_lanes),
            json.dumps(entry.corpus_labels),
            entry.comparison_identity,
            entry.comparison_version,
            entry.version_is_release,
            entry.observed_engine,
            entry.row_count_evidence_label,
            entry.iteration_label,
        )

    @staticmethod
    def _populate_result_lane_scores(con: Any, entries: list[ManifestEntry]) -> None:
        rows = [
            (entry.result_id, lane_score.lane, _finite_or_none(lane_score.score), lane_score.score_source)
            for entry in entries
            for lane_score in entry.lane_scores
        ]
        if rows:
            placeholders = ", ".join("?" * len(RESULT_LANE_SCORE_COLUMNS))
            con.executemany(f"INSERT INTO result_lane_scores VALUES ({placeholders})", rows)

    @staticmethod
    def _populate_identity_medians(con: Any, medians: list[IdentityMedian]) -> None:
        rows = [
            (
                median.cohort_key,
                median.lane,
                median.platform_id,
                median.variant_id,
                median.tuning_mode,
                median.comparison_version,
                median.version_is_release,
                median.run_count,
                _finite_or_none(median.median_score),
                _finite_or_none(median.spread),
                median.is_leaderboard_version,
                median.rank,
                median.total_in_cohort,
                median.ranking_exclusion_reason,
            )
            for median in medians
        ]
        if rows:
            placeholders = ", ".join("?" * len(IDENTITY_MEDIAN_COLUMNS))
            con.executemany(f"INSERT INTO identity_medians VALUES ({placeholders})", rows)

    def _create_metadata(self, con: Any, read_model_version: int = EXPLORER_READ_MODEL_VERSION) -> None:
        con.execute("""
            CREATE TABLE IF NOT EXISTS metadata (
                read_model_version INTEGER NOT NULL
            )
        """)
        con.execute("DELETE FROM metadata")
        con.execute("INSERT INTO metadata VALUES (?)", [read_model_version])

    def _populate_environment(
        self,
        con: Any,
        entries: list[ManifestEntry],
        details_map: dict[str, DetailResult],
    ) -> None:
        env_rows: list[tuple] = []
        for entry in entries:
            detail = details_map.get(entry.result_id)
            if detail is None:
                continue
            env = detail.environment
            raw_cpu_model = env.cpu_model
            if isinstance(raw_cpu_model, str):
                raw_cpu_model = raw_cpu_model.strip() or None
            cpu_family = env.cpu_family or normalize_cpu_family(raw_cpu_model)
            if not raw_cpu_model:
                raw_cpu_model = None
                cpu_family = None
            env_rows.append(
                (
                    entry.result_id,
                    env.os,
                    env.arch,
                    env.cpu_count,
                    env.memory_gb,
                    env.python,
                    raw_cpu_model,
                    cpu_family,
                    env.cpu_identity_provenance,
                    env.client_region,
                    env.client_cloud,
                    env.statement_overhead_min_ms,
                    env.statement_overhead_median_ms,
                    env.link_status,
                )
            )

        if env_rows:
            con.executemany(
                "INSERT INTO result_environment (result_id, os, arch, cpu_count, memory_gb,"
                " python, cpu_model, cpu_family, cpu_identity_provenance,"
                " client_region, client_cloud, statement_overhead_min_ms,"
                " statement_overhead_median_ms, link_status)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                env_rows,
            )

    @staticmethod
    def _populate_result_producer(con: Any, entries: list[ManifestEntry]) -> None:
        rows = [(entry.result_id, entry.producer) for entry in entries]
        if rows:
            con.executemany("INSERT INTO result_producer VALUES (?, ?)", rows)

    def _populate_resource_settings(
        self,
        con: Any,
        entries: list[ManifestEntry],
        details_map: dict[str, DetailResult],
    ) -> None:
        rows: list[tuple] = []
        for entry in entries:
            detail = details_map.get(entry.result_id)
            if detail is None or not detail.resource_settings:
                continue
            row: list[Any] = [entry.result_id]
            for field in RESOURCE_FIELDS:
                setting = detail.resource_settings.get(field)
                if setting is None:
                    row.extend((None, None, None))
                else:
                    row.extend((str(setting["value"]), setting["applied"], setting["note"]))
            rows.append(tuple(row))
        if rows:
            con.executemany("INSERT INTO result_resource_settings VALUES (?, ?, ?, ?, ?, ?, ?)", rows)

    def _populate_supporting_tables(
        self,
        con: Any,
        entries: list[ManifestEntry],
        details_map: dict[str, DetailResult],
    ) -> None:
        self._populate_environment(con, entries, details_map)
        phase_rows: list[tuple] = []
        for entry in entries:
            detail = details_map.get(entry.result_id)
            if detail is None:
                continue
            if detail.phase_durations:
                for phase, duration_s in detail.phase_durations.items():
                    phase_rows.append((entry.result_id, phase, duration_s))

        if phase_rows:
            con.executemany("INSERT INTO result_phase_durations VALUES (?, ?, ?)", phase_rows)

    def _populate_results(
        self,
        con: Any,
        entries: list[ManifestEntry],
        details_map: dict[str, DetailResult],
        bundle_url_prefix: str,
        cohort_ranking_reasons: dict[str, str],
        read_model_version: int = EXPLORER_READ_MODEL_VERSION,
    ) -> None:
        rows: list[tuple] = []
        for entry in entries:
            effective_ranking_reason = cohort_ranking_reasons.get(
                entry.result_id,
                entry.ranking_exclusion_reason,
            )
            detail = details_map.get(entry.result_id)
            has_plans = detail.has_plans if detail is not None else False
            plans_published = detail.plans_published if detail is not None else False
            has_tuning = detail.has_tuning if detail is not None else False
            bundle_download_url = f"{bundle_url_prefix}/{entry.result_id}.json"
            physical_mechanisms = (
                None
                if detail is None or detail.physical_mechanisms is None
                else ",".join(sorted(detail.physical_mechanisms))
            )
            physical_rendering_id = detail.physical_rendering_id if detail is not None else None
            rows.append(
                (
                    entry.result_id,
                    entry.benchmark,
                    entry.scale_factor,
                    entry.platform,
                    entry.platform_id,
                    entry.variant_id,
                    entry.variant_label,
                    entry.requested_execution_engine,
                    entry.gateway_name,
                    entry.gateway_routed,
                    entry.driver_version,
                    entry.run_date,
                    entry.power_score,
                    entry.total_duration_s,
                    entry.geomean_ms,
                    entry.display_geomean_ms,
                    entry.query_count,
                    entry.logical_query_count,
                    entry.has_display_timing,
                    entry.valid_query_count,
                    entry.missing_query_count,
                    entry.zero_timing_count,
                    entry.display_exclusion_reason,
                    entry.comparison_exclusion_reason,
                    effective_ranking_reason,
                    entry.trust_label,
                    entry.visibility,
                    entry.funding,
                    entry.platform_version,
                    entry.execution_mode,
                    entry.tuning_mode,
                    entry.tuning_hash,
                    entry.requested_config_hash,
                    entry.applied_ledger_hash,
                    entry.tuning_validation_status,
                    entry.applied_receipt,
                    json.dumps(entry.override_rules) if entry.override_rules else None,
                    entry.override_evidence,
                    entry.override_approver,
                    entry.override_expires,
                    entry.query_id_repairs,
                    entry.tuning_policy_generation,
                    entry.template_evidence,
                    entry.test_type,
                    entry.validation_status,
                    entry.cost_usd,
                    *_normalized_cost_column_values(entry),
                    *_environment_facet_column_values(entry),
                    *_legacy_cost_deployment_column_values(entry),
                    entry.compliance_class,
                    is_ranking_eligible(entry) and effective_ranking_reason is None,
                    has_plans,
                    plans_published,
                    has_tuning,
                    bundle_download_url,
                    physical_mechanisms,
                    physical_rendering_id,
                    entry.benchmark_support_status,
                    entry.throughput_at_size,
                    entry.stream_count,
                    entry.power_score_source,
                    *self._translator_values(entry, read_model_version),
                    *self._qph_values(entry, read_model_version),
                    *self._hardware_values(entry, read_model_version),
                    *self._corpus_values(entry, read_model_version),
                    *self._workload_result_values(entry, read_model_version),
                    *self._money_values(entry, read_model_version),
                    *self._table_mode_result_values(entry, read_model_version),
                )
            )
        if rows:
            placeholders = ", ".join(["?"] * len(rows[0]))
            con.executemany(f"INSERT INTO results VALUES ({placeholders})", rows)

    def _populate_result_basis_availability(
        self,
        con: Any,
        entries: list[ManifestEntry],
        details_map: dict[str, DetailResult],
    ) -> None:
        rows: list[tuple] = []
        for entry in entries:
            detail = details_map.get(entry.result_id)
            basis_avail = detail.basis_availability if detail is not None else None
            if basis_avail is None:
                basis_avail = entry.basis_availability
            if basis_avail is None:
                from _project.scripts.explorer_pipeline.transformer import _compute_basis_availability

                queries = detail.queries if detail is not None else []
                basis_avail = _compute_basis_availability(queries)
            varying_json = (
                json.dumps(basis_avail.varying_pass_queries, sort_keys=True)
                if basis_avail.varying_pass_queries
                else None
            )
            rows.append(
                (
                    entry.result_id,
                    basis_avail.has_warmup,
                    basis_avail.measurement_pass_count,
                    basis_avail.warmup_status,
                    ",".join(basis_avail.available_bases),
                    varying_json,
                )
            )
        if rows:
            con.executemany("INSERT INTO result_basis_availability VALUES (?, ?, ?, ?, ?, ?)", rows)

    def _populate_query_display_timings(
        self,
        con: Any,
        entries: list[ManifestEntry],
        details_map: dict[str, DetailResult],
    ) -> None:
        rows: list[tuple] = []
        for entry in entries:
            detail = details_map.get(entry.result_id)
            if detail is None:
                continue
            for dt in detail.display_timings:
                rows.append(
                    (
                        entry.result_id,
                        dt.query_id,
                        dt.display_ms,
                        dt.sample_count,
                        display_timing_is_valid(dt.display_ms),
                        timing_exclusion_reason(dt.display_ms),
                    )
                )
        if rows:
            con.executemany("INSERT INTO query_display_timings VALUES (?, ?, ?, ?, ?, ?)", rows)

    def _populate_query_executions(
        self,
        con: Any,
        entries: list[ManifestEntry],
        details_map: dict[str, DetailResult],
    ) -> None:
        rows: list[tuple] = []
        for entry in entries:
            detail = details_map.get(entry.result_id)
            if detail is None:
                continue
            for qt in detail.queries:
                rows.append(
                    (
                        entry.result_id,
                        qt.query_id,
                        qt.duration_ms,
                        qt.status,
                        qt.run_type,
                        qt.iter,
                        qt.stream,
                    )
                )
        if rows:
            con.executemany("INSERT INTO query_executions VALUES (?, ?, ?, ?, ?, ?, ?)", rows)

    def _populate_benchmark_matrix_cells(
        self,
        con: Any,
        summaries: list[tuple[_SummaryKey, BenchmarkSummary]],
        read_model_version: int = EXPLORER_READ_MODEL_VERSION,
    ) -> None:
        rows: list[tuple] = []
        for key, summary in summaries:
            benchmark, scale_factor, phase, stream_count, *_ = key
            for platform_row in summary.platforms:
                for query_id, display_ms in platform_row.timings.items():
                    rows.append(
                        (
                            benchmark,
                            scale_factor,
                            phase,
                            platform_row.result_id,
                            platform_row.platform_id,
                            query_id,
                            display_ms,
                            display_timing_is_valid(display_ms),
                            timing_exclusion_reason(display_ms),
                            stream_count,
                            *self._sequence_values(key, read_model_version),
                            *self._workload_values(key, read_model_version),
                            *self._table_mode_key_values(key, read_model_version),
                        )
                    )
        if rows:
            placeholders = ", ".join(["?"] * len(rows[0]))
            con.executemany(f"INSERT INTO benchmark_matrix_cells VALUES ({placeholders})", rows)

    def _populate_benchmark_rankings(
        self,
        con: Any,
        summaries: list[tuple[_SummaryKey, BenchmarkSummary]],
        full_to_short: dict[str, str],
        entries_by_result: dict[str, ManifestEntry],
        read_model_version: int = EXPLORER_READ_MODEL_VERSION,
    ) -> None:
        rows: list[tuple] = []
        for key, summary in summaries:
            benchmark, scale_factor, phase, stream_count, *_ = key
            ranked = rank_platforms(summary)

            for ranked_row in ranked.rows:
                platform_row = ranked_row.row
                entry = entries_by_result.get(platform_row.result_id)
                timing_contract = (
                    _entry_timing_eligibility(entry)
                    if entry is not None
                    else _platform_row_timing_eligibility(platform_row, len(summary.query_ids))
                )
                ranking_reason = ranked_row.ranking_exclusion_reason or (
                    entry.ranking_exclusion_reason if entry is not None else None
                )
                ps = platform_row.percentile_stats
                rows.append(
                    (
                        benchmark,
                        scale_factor,
                        phase,
                        platform_row.result_id,
                        platform_row.platform_id,
                        platform_row.variant_id or platform_row.platform_id,
                        platform_row.variant_label or platform_row.platform,
                        platform_row.platform,
                        full_to_short.get(platform_row.result_id, ""),
                        platform_row.trust_label,
                        entry.funding if entry is not None else "unspecified",
                        self._ranking_tuning_mode(platform_row, read_model_version),
                        platform_row.tuning_hash,
                        platform_row.execution_mode,
                        platform_row.compliance_class,
                        platform_row.run_date,
                        platform_row.is_ranking_eligible,
                        timing_contract.has_display_timing,
                        timing_contract.logical_query_count,
                        timing_contract.valid_query_count,
                        timing_contract.missing_query_count,
                        timing_contract.zero_timing_count,
                        timing_contract.display_exclusion_reason,
                        timing_contract.comparison_exclusion_reason,
                        ranking_reason,
                        platform_row.power_score,
                        platform_row.display_geomean_ms,
                        platform_row.sample_geomean_ms,
                        platform_row.cost_usd,
                        ranked.primary_metric,
                        ranked.primary_order,
                        ranked_row.rank,
                        ranked_row.total_ranked,
                        ranked.total_ranked,
                        "no_rankable_results" if ranked.total_ranked == 0 else None,
                        ps.p50 if ps else None,
                        ps.p90 if ps else None,
                        ps.p95 if ps else None,
                        ps.p99 if ps else None,
                        ranked_row.speedup_vs_best,
                        ranked_row.speedup_vs_slowest,
                        platform_row.throughput_at_size,
                        stream_count,
                        platform_row.power_score_source,
                        *self._qph_values(platform_row, read_model_version),
                        *self._corpus_ranking_values(key, platform_row, read_model_version),
                        *self._sequence_values(key, read_model_version),
                        *self._workload_values(key, read_model_version),
                        *self._money_values(entry, read_model_version),
                        *self._table_mode_key_values(key, read_model_version),
                    )
                )
        if rows:
            placeholders = ", ".join(["?"] * len(rows[0]))
            con.executemany(f"INSERT INTO benchmark_rankings VALUES ({placeholders})", rows)

    @staticmethod
    def _ranking_context_by_result(
        summaries: list[tuple[_SummaryKey, BenchmarkSummary]],
        entries_by_result: dict[str, ManifestEntry],
    ) -> dict[str, tuple[TimingEligibility, str | None, int, str | None]]:
        context: dict[str, tuple[TimingEligibility, str | None, int, str | None]] = {}
        for _, summary in summaries:
            ranked = rank_platforms(summary)
            cohort_reason = "no_rankable_results" if ranked.total_ranked == 0 else None
            for ranked_row in ranked.rows:
                entry = entries_by_result.get(ranked_row.row.result_id)
                timing_contract = (
                    _entry_timing_eligibility(entry)
                    if entry is not None
                    else _platform_row_timing_eligibility(ranked_row.row, len(summary.query_ids))
                )
                context[ranked_row.row.result_id] = (
                    timing_contract,
                    ranked_row.ranking_exclusion_reason
                    or (entry.ranking_exclusion_reason if entry is not None else None),
                    ranked.total_ranked,
                    cohort_reason,
                )
        return context

    def _populate_cohort_metadata(
        self,
        con: Any,
        meta: dict[str, Any],
        summaries: list[tuple[_SummaryKey, BenchmarkSummary]],
        entries_by_result: dict[str, ManifestEntry],
        read_model_version: int = EXPLORER_READ_MODEL_VERSION,
    ) -> None:
        rows: list[tuple] = []
        ranking_context_by_result = self._ranking_context_by_result(summaries, entries_by_result)

        for cohort in meta.get("cohorts", []):
            cohort_key = cohort["key"]
            benchmark = cohort["benchmark"]
            scale_factor = cohort["scale_factor"]
            phase = cohort["phase"]
            cohort_label = cohort["label"]
            cohort_href = cohort["href"]
            platform_count = cohort["platform_count"]
            cohort_ranked_count = cohort.get("cohort_ranked_count", platform_count)
            cohort_ranking_exclusion_reason = cohort.get(
                "cohort_ranking_exclusion_reason",
                "no_rankable_results" if cohort_ranked_count == 0 else None,
            )
            primary_metric = cohort["primary_metric"]
            primary_order = cohort["primary_order"]
            stream_count = cohort.get("stream_count")
            for p in cohort.get("platforms", []):
                timing_contract, row_ranking_reason, ranked_count, cohort_reason = ranking_context_by_result.get(
                    p["result_id"],
                    (
                        TimingEligibility(
                            has_display_timing=False,
                            logical_query_count=0,
                            valid_query_count=0,
                            missing_query_count=0,
                            zero_timing_count=0,
                            display_exclusion_reason="missing_timing_context",
                            comparison_exclusion_reason="missing_timing_context",
                        ),
                        p.get("ranking_exclusion_reason"),
                        cohort_ranked_count,
                        cohort_ranking_exclusion_reason,
                    ),
                )
                missing = _COHORT_PLATFORM_REQUIRED_KEYS - p.keys()
                if missing:
                    raise ValueError(
                        f"cohort platform row missing required keys {sorted(missing)} "
                        f"for cohort {cohort_key!r}; upstream contract broken"
                    )
                rows.append(
                    (
                        cohort_key,
                        benchmark,
                        scale_factor,
                        phase,
                        cohort_label,
                        cohort_href,
                        platform_count,
                        ranked_count,
                        cohort_reason,
                        primary_metric,
                        primary_order,
                        p["platform_id"],
                        p.get("variant_id") or p["platform_id"],
                        p.get("variant_label") or p["platform"],
                        p["platform"],
                        p["result_id"],
                        p["short_id"],
                        p.get("tuning_mode"),
                        p["trust_label"],
                        timing_contract.has_display_timing,
                        timing_contract.logical_query_count,
                        timing_contract.valid_query_count,
                        timing_contract.missing_query_count,
                        timing_contract.zero_timing_count,
                        timing_contract.display_exclusion_reason,
                        timing_contract.comparison_exclusion_reason,
                        row_ranking_reason,
                        p.get("rank"),
                        p.get("metric_value"),
                        p.get("speedup_vs_best"),
                        stream_count,
                        *self._money_values(entries_by_result.get(p["result_id"]), read_model_version),
                        *self._table_mode_record_values(cohort, read_model_version),
                    )
                )

        if rows:
            placeholders = ", ".join(["?"] * len(rows[0]))
            con.executemany(f"INSERT INTO cohort_metadata VALUES ({placeholders})", rows)

    def _populate_meta_leaderboard(
        self, con: Any, meta: dict[str, Any], read_model_version: int = EXPLORER_READ_MODEL_VERSION
    ) -> None:
        rows: list[tuple] = []
        for p in meta.get("platforms", []):
            rows.append(
                (
                    p.get("variant_id") or p["platform_id"],
                    p.get("variant_label") or p["platform"],
                    p["platform_id"],
                    p["platform"],
                    p.get("avg_rank"),
                    p.get("n_cohorts", 0),
                    *self._table_mode_record_values(p, read_model_version),
                )
            )
        if rows:
            placeholders = ", ".join(["?"] * len(rows[0]))
            con.executemany(f"INSERT INTO meta_leaderboard VALUES ({placeholders})", rows)

    def _populate_short_ids(self, con: Any, short_id_map: dict[str, str]) -> None:
        rows = list(short_id_map.items())
        if rows:
            con.executemany("INSERT INTO short_ids VALUES (?, ?)", rows)

    @staticmethod
    def _entry_to_tuple(entry: ManifestEntry) -> tuple:
        return (
            entry.result_id,
            entry.benchmark,
            entry.scale_factor,
            entry.platform,
            entry.driver_version,
            entry.run_date,
            entry.power_score,
            entry.total_duration_s,
            entry.geomean_ms,
            entry.display_geomean_ms,
            entry.query_count,
            entry.logical_query_count,
            entry.has_display_timing,
            entry.valid_query_count,
            entry.missing_query_count,
            entry.zero_timing_count,
            entry.display_exclusion_reason,
            entry.comparison_exclusion_reason,
            entry.ranking_exclusion_reason,
            entry.trust_label,
            entry.visibility,
            entry.funding,
            entry.platform_version,
            entry.execution_mode,
            entry.tuning_mode,
            entry.tuning_hash,
            entry.test_type,
            entry.validation_status,
            entry.cost_usd,
            *_normalized_cost_column_values(entry),
            *_environment_facet_column_values(entry),
            *_legacy_cost_deployment_column_values(entry),
            entry.benchmark_support_status,
            entry.throughput_at_size,
            entry.stream_count,
        )


__all__ = ["DuckDBSnapshotBuilder"]
