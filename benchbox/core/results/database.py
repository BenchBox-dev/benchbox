# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
from collections.abc import Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from benchbox.core.cost.models import cost_status_of, published_total_cost
from benchbox.core.execution_variant import EXACT_MONEY, NATIVE_TABLE_MODE, table_mode_label, table_mode_tag
from benchbox.core.results import corpus_rule, corpus_score
from benchbox.core.results.comparison_identity import comparison_identity
from benchbox.core.results.comparison_modes import (
    IncomparableModesError,
    results_fetch_mode,
    results_money_arithmetic,
    results_timing_method,
    stored_fetch_mode,
    stored_timing_method,
)
from benchbox.core.results.environment import build_platform_metadata_payload
from benchbox.core.results.execution_variant import (
    ExecutionVariant,
    money_arithmetic,
    platform_info_bundle,
    read_execution_variant,
    read_table_mode,
)
from benchbox.core.results.fetch_mode import MIXED_FETCH_MODE, parse_fetch_mode
from benchbox.core.results.models import BenchmarkResults, QueryExecution
from benchbox.core.results.platform_options import sanitize_platform_options
from benchbox.core.results.platform_selection import PlatformSelection, StoredPlatform, select_platforms
from benchbox.core.results.power_stream_policy import power_sequence, results_power_sequence
from benchbox.core.results.query_execution import iter_phase_query_executions
from benchbox.core.results.query_workload_policy import (
    VECTOR_SEARCH_COUNT_METADATA_KEY,
    effective_results_query_revisions,
    stored_comparison_metadata,
    stored_query_revisions_key,
    stored_query_workload_tag,
    vector_search_count_tag,
    vector_width_unknown,
)
from benchbox.core.results.regression_policy import is_regression
from benchbox.core.results.result_outcome import (
    admitted_for_ranking,
    facts_describe_result,
    facts_for_result,
    facts_from_json,
    facts_to_json,
    outcome_from_stored_facts,
)
from benchbox.core.results.schema import _build_benchmark_section, build_result_payload
from benchbox.core.results.tpcdi_audit import audited_validation_status, is_tpcdi_id

logger = logging.getLogger(__name__)

DEFAULT_DB_PATH = Path.home() / ".benchbox" / "results.db"

SCHEMA_VERSION = 4
_RANKING_METRIC_CONFIG = {
    "geometric_mean": ("geometric_mean_ms", "ASC"),
    "power_at_size": ("power_at_size", "DESC"),
    "throughput_at_size": ("throughput_at_size", "DESC"),
    "qph_at_size": ("qph_at_size", "DESC"),
    "cost_efficiency": ("total_cost / NULLIF(successful_queries, 0)", "ASC"),
}
_BACKUP_TABLE_NAME_PATTERN = re.compile(r"^queries_orphan_backup_\d{20}$")
_STORED_FETCH_MODE_SQL = (
    "CASE WHEN json_extract(metadata_json, '$.fetch_mode') IN ('rows', 'arrow', 'mixed') "
    "THEN json_extract(metadata_json, '$.fetch_mode') ELSE 'rows' END"
)
_STORED_TIMING_METHOD_SQL = (
    "CASE WHEN json_type(metadata_json, '$.timing_method') = 'integer' "
    "AND json_extract(metadata_json, '$.timing_method') >= 1 "
    "THEN json_extract(metadata_json, '$.timing_method') ELSE 1 END"
)


def _validate_backup_table_name(table_name: str) -> str:
    if _BACKUP_TABLE_NAME_PATTERN.fullmatch(table_name) is None:
        raise ValueError(f"Unsafe SQLite backup table name: {table_name!r}")
    return table_name


def _stored_benchmark(display_name: str, facts: corpus_rule.Facts | None) -> str:
    return (facts.benchmark if facts else None) or display_name


@dataclass
class StoredResult:
    id: int
    execution_id: str
    platform: str
    platform_version: str | None
    benchmark: str
    scale_factor: float
    timestamp: datetime
    duration_seconds: float
    total_queries: int
    successful_queries: int
    failed_queries: int
    geometric_mean_ms: float | None
    power_at_size: float | None
    throughput_at_size: float | None
    qph_at_size: float | None
    total_cost: float | None
    validation_status: str
    config_hash: str
    metadata: dict[str, Any]
    facts_json: str | None = None

    def __post_init__(self) -> None:
        facts = facts_from_json(self.facts_json)
        problems = None if facts is None else facts.tpcdi_problems
        if facts is not None and facts.validation_failed:
            problems = (corpus_rule.HELD_FAILED_VALIDATION,)
        self.validation_status = audited_validation_status(
            (_stored_benchmark(self.benchmark, facts),), self.validation_status, lambda: problems
        )

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> StoredResult:
        keys = row.keys()
        return cls(
            id=row["id"],
            execution_id=row["execution_id"],
            platform=row["platform"],
            platform_version=row["platform_version"],
            benchmark=row["benchmark"],
            scale_factor=row["scale_factor"],
            timestamp=datetime.fromisoformat(row["timestamp"]),
            duration_seconds=row["duration_seconds"],
            total_queries=row["total_queries"],
            successful_queries=row["successful_queries"],
            failed_queries=row["failed_queries"],
            geometric_mean_ms=row["geometric_mean_ms"],
            power_at_size=row["power_at_size"],
            throughput_at_size=row["throughput_at_size"],
            qph_at_size=row["qph_at_size"],
            total_cost=row["total_cost"],
            validation_status=row["validation_status"],
            config_hash=row["config_hash"],
            facts_json=row["facts_json"] if "facts_json" in keys else None,
            metadata=json.loads(row["metadata_json"]) if row["metadata_json"] else {},
        )

    @property
    def outcome(self) -> corpus_rule.Outcome:
        return outcome_from_stored_facts(self.facts_json)


@dataclass
class StoredQuery:
    id: int
    result_id: int
    query_id: str
    stream_id: str | None
    execution_order: int
    execution_time_ms: float
    status: str
    rows_returned: int | None
    cost: float | None
    iteration: int | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> StoredQuery:
        return cls(
            id=row["id"],
            result_id=row["result_id"],
            query_id=row["query_id"],
            stream_id=row["stream_id"],
            execution_order=row["execution_order"],
            execution_time_ms=row["execution_time_ms"],
            status=row["status"],
            rows_returned=row["rows_returned"],
            cost=row["cost"],
            iteration=row["iteration"],
        )


@dataclass
class PlatformRanking:
    rank: int
    platform: str
    platform_version: str | None
    benchmark: str
    scale_factor: float
    score: float
    sample_count: int
    latest_timestamp: datetime
    trend: str
    trend_change: float | None
    lane: str = ""
    variant: str = ""
    platform_label: str = ""


@dataclass
class PerformanceTrend:
    platform: str
    benchmark: str
    scale_factor: float
    period_start: datetime
    period_end: datetime
    avg_geometric_mean_ms: float
    min_geometric_mean_ms: float
    max_geometric_mean_ms: float
    sample_count: int
    change_pct: float | None
    is_regression: bool
    variant: str | None = None
    platform_label: str = ""


def _timed_query_executions(result: BenchmarkResults) -> Iterator[QueryExecution]:
    for _, _, executions in iter_phase_query_executions(result.execution_phases):
        yield from (execution for execution in executions if execution.execution_time_ms is not None)


def _result_variant(result: BenchmarkResults) -> ExecutionVariant:
    run_config = (result.execution_metadata or {}).get("run_config")
    bundle = platform_info_bundle(
        result.platform,
        result.platform_info,
        deployment=result.platform_deployment,
        execution_engine=result.execution_engine,
        execution_environment=getattr(result, "execution_environment", None),
    )
    if isinstance(run_config, Mapping):
        bundle["config"] = dict(run_config)
    return replace(read_execution_variant(bundle), money_arithmetic=results_money_arithmetic(result))


def _stored_variant(
    row: sqlite3.Row | Mapping[str, Any], metadata: Mapping[str, Any], benchmark: str | None
) -> ExecutionVariant:
    platform_block = metadata.get("platform")
    recorded = platform_block if isinstance(platform_block, Mapping) else {}
    table_mode, _ = read_table_mode({"config": recorded.get("raw_config")})
    raw_info = metadata.get("platform_info")
    info = raw_info if isinstance(raw_info, Mapping) else {}
    bundle = platform_info_bundle(row["platform"], info or None, deployment=recorded.get("deployment"))
    bundle["benchmark"] = {"id": benchmark}
    bundle["run"] = {"timestamp": row["timestamp"]}
    bundle["config"] = {
        "table_mode": table_mode,
        "mode": "dataframe" if info.get("family") else info.get("execution_mode"),
    }
    stored = metadata.get("execution_variant")
    if isinstance(stored, Mapping):
        try:
            return ExecutionVariant(
                **{"table_mode": table_mode, "money_arithmetic": money_arithmetic(bundle), **stored}
            )
        except TypeError:
            pass
    return read_execution_variant(bundle)


def _ranking_lanes(
    outcome: corpus_rule.Outcome, metric: str, workload_tag: str | None, table_mode: str
) -> tuple[str, ...]:
    lanes = outcome.lanes or ("timings_only",)
    if metric == "power_at_size" and corpus_rule.LANE_POWER_ONLY in lanes:
        lanes = (corpus_rule.LANE_POWER_ONLY,)
    elif metric == "throughput_at_size" and corpus_rule.LANE_THROUGHPUT in lanes:
        lanes = (corpus_rule.LANE_THROUGHPUT,)
    lanes = _workload_lanes(lanes, workload_tag)
    if table_mode != NATIVE_TABLE_MODE:
        lanes = tuple(f"{lane}/{table_mode}" for lane in lanes)
    return lanes


def _ranking_variant_label(variant_id: str) -> str:
    _, deployment, engine, gateway, execution_class, table_tag, money = json.loads(variant_id)
    return ", ".join(
        [str(engine)]
        + ([f"deployment={deployment}"] if deployment else [])
        + ([f"gateway={gateway}"] if gateway != "native" else [])
        + ([f"class={execution_class}"] if execution_class != "native" else [])
        + ([f"tables={table_mode_label(table_tag)}"] if table_tag else [])
        + ([f"money={money}"] if money != EXACT_MONEY else [])
    )


@dataclass
class RankingConfig:
    metric: str = "geometric_mean"
    min_samples: int = 1
    lookback_days: int = 90
    require_success: bool = True


def _workload_metadata(result: Any, payload: Mapping[str, Any]) -> dict[str, Any]:
    effective_revisions, _ = effective_results_query_revisions(result)
    metadata: dict[str, Any] = {"query_revisions": effective_revisions} if effective_revisions else {}
    count_tag = vector_search_count_tag({"benchmark": _build_benchmark_section(result, None)})
    if count_tag:
        metadata[VECTOR_SEARCH_COUNT_METADATA_KEY] = count_tag
    if benchbox_version := payload.get("export", {}).get("benchbox_version"):
        metadata["benchbox_version"] = benchbox_version
    return metadata


def _result_metadata(result: BenchmarkResults, payload: Mapping[str, Any]) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "system_profile": result.system_profile,
        "platform_info": sanitize_platform_options(result.platform_info or {}),
        "tunings_applied": result.tunings_applied,
        "test_execution_type": result.test_execution_type,
        "execution_variant": asdict(_result_variant(result)),
        "execution_mode": (result.platform_info or {}).get("execution_mode")
        or (result.execution_metadata or {}).get("mode"),
        "fetch_mode": results_fetch_mode(result),
        "timing_method": int(results_timing_method(result)),
        "power_sequence": results_power_sequence(result),
    }
    metadata.update(_workload_metadata(result, payload))
    metadata["comparison_version"] = comparison_identity(payload, "").comparison_version.version
    has_explicit_platform_meta = any(
        getattr(result, name, None) is not None
        for name in (
            "platform_deployment",
            "platform_cloud",
            "platform_compute",
            "platform_storage",
            "platform_raw_config",
            "platform_raw_metadata",
        )
    )
    if has_explicit_platform_meta:
        metadata["platform"] = build_platform_metadata_payload(
            platform_info=result.platform_info,
            platform_config=None,
            deployment=getattr(result, "platform_deployment", None),
            cloud=getattr(result, "platform_cloud", None),
            compute=getattr(result, "platform_compute", None),
            storage=getattr(result, "platform_storage", None),
            raw_config=getattr(result, "platform_raw_config", None),
            raw_metadata=getattr(result, "platform_raw_metadata", None),
        )
    return metadata


def _ranking_groups(
    rows: Iterable[sqlite3.Row], benchmark: str, metric: str, include_unofficial: bool
) -> tuple[list[tuple[int, str, str, Any]], dict[str, str]]:
    groups: list[tuple[int, str, str, Any]] = []
    labels: dict[str, str] = {}
    for row in rows:
        facts = facts_from_json(row["facts_json"])
        if is_tpcdi_id(_stored_benchmark(benchmark, facts)):
            continue
        outcome = corpus_rule.derive_outcome(facts) if facts is not None else outcome_from_stored_facts(None)
        if not admitted_for_ranking(outcome, include_unofficial, metric):
            continue
        metadata = json.loads(row["metadata_json"]) if row["metadata_json"] else {}
        variant = _stored_variant(row, metadata, _stored_benchmark(benchmark, facts))
        stored = StoredPlatform.from_metadata(row["platform"], metadata)
        variant_id = json.dumps([[stored.platform_id, stored.unrecorded], *variant.comparison_key()])
        labels[variant_id] = stored.label
        version = metadata.get("comparison_version", row["platform_version"])
        workload_tag = stored_query_workload_tag(benchmark, metadata)
        lanes = _ranking_lanes(outcome, metric, workload_tag, variant.table_mode)
        groups.extend((row["id"], lane, variant_id, version) for lane in lanes)
    return groups, labels


def _measurement_key(benchmark: str, metadata: dict[str, Any]) -> tuple[Any, ...]:
    return (
        stored_fetch_mode(metadata),
        stored_timing_method(metadata),
        power_sequence(metadata.get("power_sequence")),
        stored_query_revisions_key(benchmark, metadata),
    )


def _has_known_measurement(measured: tuple[Any, ...]) -> bool:
    fetch_mode, _, _, revisions = measured
    return fetch_mode != MIXED_FETCH_MODE and not vector_width_unknown(revisions)


def _workload_lanes(lanes: tuple[str, ...], workload_tag: str | None) -> tuple[str, ...]:
    if vector_width_unknown(workload_tag):
        return ()
    return tuple(f"{lane}/{workload_tag}" for lane in lanes) if workload_tag else lanes


class ResultDatabase:
    def __init__(self, db_path: Path | str | None = None):
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connection() as conn:
            cursor = conn.cursor()

            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_version (
                    version INTEGER PRIMARY KEY
                )
            """
            )

            cursor.execute("SELECT version FROM schema_version LIMIT 1")
            row = cursor.fetchone()
            current_version = row[0] if row else 0

            if current_version < SCHEMA_VERSION:
                if current_version == 0:
                    self._create_tables(cursor)
                else:
                    if current_version < 2:
                        self._migrate_to_v2(cursor)
                    if current_version < 3:
                        self._migrate_to_v3(cursor)
                    if current_version < 4:
                        self._migrate_to_v4(cursor)
                cursor.execute("DELETE FROM schema_version")
                cursor.execute(
                    "INSERT INTO schema_version (version) VALUES (?)",
                    (SCHEMA_VERSION,),
                )
                conn.commit()
                logger.info(f"Database schema migrated to version {SCHEMA_VERSION}")

    def _create_tables(self, cursor: sqlite3.Cursor) -> None:
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS results (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                execution_id TEXT UNIQUE NOT NULL,
                platform TEXT NOT NULL,
                platform_version TEXT,
                benchmark TEXT NOT NULL,
                scale_factor REAL NOT NULL,
                timestamp TEXT NOT NULL,
                duration_seconds REAL NOT NULL,
                total_queries INTEGER NOT NULL,
                successful_queries INTEGER NOT NULL,
                failed_queries INTEGER NOT NULL,
                geometric_mean_ms REAL,
                power_at_size REAL,
                throughput_at_size REAL,
                qph_at_size REAL,
                total_cost REAL,
                validation_status TEXT NOT NULL,
                config_hash TEXT NOT NULL,
                facts_json TEXT,
                metadata_json TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS queries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                result_id INTEGER NOT NULL,
                query_id TEXT NOT NULL,
                stream_id TEXT,
                execution_order INTEGER NOT NULL,
                execution_time_ms REAL NOT NULL,
                status TEXT NOT NULL,
                rows_returned INTEGER,
                cost REAL,
                iteration INTEGER,
                FOREIGN KEY (result_id) REFERENCES results(id) ON DELETE CASCADE
            )
        """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS platforms (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                version TEXT,
                config_hash TEXT NOT NULL,
                first_seen TEXT NOT NULL,
                last_seen TEXT NOT NULL,
                UNIQUE(name, version, config_hash)
            )
        """
        )

        cursor.execute("CREATE INDEX IF NOT EXISTS idx_results_platform ON results(platform)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_results_benchmark ON results(benchmark)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_results_timestamp ON results(timestamp)")
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_results_platform_benchmark ON results(platform, benchmark, scale_factor)"
        )
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_queries_result ON queries(result_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_queries_query_id ON queries(query_id)")

    def _migrate_to_v2(self, cursor: sqlite3.Cursor) -> None:
        try:
            cursor.execute("ALTER TABLE results ADD COLUMN compliance_class TEXT")
            logger.info("Schema v2: added compliance_class column to results table")
        except sqlite3.OperationalError:
            pass

    def _migrate_to_v3(self, cursor: sqlite3.Cursor) -> None:
        cursor.execute(
            "UPDATE results SET validation_status = UPPER(validation_status) "
            "WHERE validation_status <> UPPER(validation_status)"
        )
        logger.info("Schema v3: normalized validation_status to uppercase")

    def _migrate_to_v4(self, cursor: sqlite3.Cursor) -> None:
        try:
            cursor.execute("ALTER TABLE results ADD COLUMN facts_json TEXT")
        except sqlite3.OperationalError:
            pass
        try:
            cursor.execute("ALTER TABLE results DROP COLUMN compliance_class")
        except sqlite3.OperationalError:
            pass
        logger.info("Schema v4: stored result facts instead of the compliance stamp")

    def _compute_config_hash(self, result: BenchmarkResults) -> str:
        config_data = {
            "platform": result.platform,
            "benchmark": result.benchmark_name,
            "scale_factor": result.scale_factor,
            "tunings": result.tunings_applied or {},
        }
        config_str = json.dumps(config_data, sort_keys=True)
        return hashlib.sha256(config_str.encode()).hexdigest()[:16]

    def store_result(
        self, result: BenchmarkResults, facts: corpus_rule.Facts | None = None, *, data: Mapping[str, Any] | None = None
    ) -> int:
        config_hash = self._compute_config_hash(result)
        payload = data if data is not None else build_result_payload(result)
        scores = (
            corpus_score.power_at_size(payload),
            corpus_score.throughput_at_size(payload),
            corpus_score.combined_score(payload),
        )

        platform_version = None
        if result.platform_info:
            platform_version = result.platform_info.get("platform_version")

        total_cost = published_total_cost(result.cost_summary)
        persist_per_query_costs = cost_status_of(result.cost_summary) not in {"unavailable", "not_comparable_gateway"}

        metadata = _result_metadata(result, payload)

        with self._connection() as conn:
            cursor = conn.cursor()

            cursor.execute(
                "SELECT id FROM results WHERE execution_id = ?",
                (result.execution_id,),
            )
            if cursor.fetchone():
                raise ValueError(f"Result with execution_id '{result.execution_id}' already exists")

            geometric_mean_ms = None
            if result.geometric_mean_execution_time is not None:
                geometric_mean_ms = result.geometric_mean_execution_time * 1000.0

            if facts is not None and not facts_describe_result(facts, result):
                raise ValueError(
                    f"Facts for execution_id '{result.execution_id}' describe a different benchmark or scale factor"
                )
            facts_text = facts_to_json(facts if facts is not None else facts_for_result(result))

            cursor.execute(
                """
                INSERT INTO results (
                    execution_id, platform, platform_version, benchmark, scale_factor,
                    timestamp, duration_seconds, total_queries, successful_queries,
                    failed_queries, geometric_mean_ms, power_at_size, throughput_at_size,
                    qph_at_size, total_cost, validation_status, config_hash,
                    facts_json, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
                (
                    result.execution_id,
                    result.platform,
                    platform_version,
                    result.benchmark_name,
                    result.scale_factor,
                    result.timestamp.isoformat(),
                    result.duration_seconds,
                    result.total_queries,
                    result.successful_queries,
                    result.failed_queries,
                    geometric_mean_ms,
                    *scores,
                    total_cost,
                    result.validation_status.upper(),
                    config_hash,
                    facts_text,
                    json.dumps(metadata),
                ),
            )
            result_id = cursor.lastrowid or 0

            for run_order, execution in enumerate(_timed_query_executions(result), start=1):
                cursor.execute(
                    """
                    INSERT INTO queries (
                        result_id, query_id, stream_id, execution_order,
                        execution_time_ms, status, rows_returned, cost, iteration
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                    (
                        result_id,
                        execution.query_id,
                        execution.stream_id,
                        run_order,
                        execution.execution_time_ms,
                        execution.status,
                        execution.rows_returned,
                        execution.cost if persist_per_query_costs else None,
                        execution.iteration,
                    ),
                )

            cursor.execute(
                """
                INSERT INTO platforms (name, version, config_hash, first_seen, last_seen)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(name, version, config_hash)
                DO UPDATE SET last_seen = excluded.last_seen
            """,
                (
                    result.platform,
                    platform_version,
                    config_hash,
                    result.timestamp.isoformat(),
                    result.timestamp.isoformat(),
                ),
            )

            conn.commit()
            logger.info(f"Stored result {result.execution_id} for {result.platform}/{result.benchmark_name}")
            return result_id

    def get_result(self, execution_id: str) -> StoredResult | None:
        with self._connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM results WHERE execution_id = ?",
                (execution_id,),
            )
            row = cursor.fetchone()
            return StoredResult.from_row(row) if row else None

    def get_result_by_id(self, result_id: int) -> StoredResult | None:
        with self._connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM results WHERE id = ?", (result_id,))
            row = cursor.fetchone()
            return StoredResult.from_row(row) if row else None

    def get_queries(self, result_id: int) -> list[StoredQuery]:
        with self._connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM queries WHERE result_id = ? ORDER BY execution_order",
                (result_id,),
            )
            return [StoredQuery.from_row(row) for row in cursor.fetchall()]

    def query_results(
        self,
        platform: str | None = None,
        benchmark: str | None = None,
        scale_factor: float | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        validation_status: str | None = None,
        limit: int = 1000,
        offset: int = 0,
    ) -> list[StoredResult]:
        conditions = []
        params: list[Any] = []

        if platform:
            conditions.append("id IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(self.platform_selection(platform).result_ids))
        if benchmark:
            conditions.append("benchmark = ?")
            params.append(benchmark)
        if scale_factor is not None:
            conditions.append("scale_factor = ?")
            params.append(scale_factor)
        if start_date:
            conditions.append("timestamp >= ?")
            params.append(start_date.isoformat())
        if end_date:
            conditions.append("timestamp <= ?")
            params.append(end_date.isoformat())
        if validation_status:
            conditions.append("UPPER(validation_status) = ?")
            params.append(validation_status.upper())

        where_clause = " AND ".join(conditions) if conditions else "1=1"
        params.extend([limit, offset])

        with self._connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"""
                SELECT * FROM results
                WHERE {where_clause}
                ORDER BY timestamp DESC
                LIMIT ? OFFSET ?
            """,
                params,
            )
            return [StoredResult.from_row(row) for row in cursor.fetchall()]

    def count_results(
        self,
        platform: str | None = None,
        benchmark: str | None = None,
    ) -> int:
        conditions = []
        params: list[Any] = []

        if platform:
            conditions.append("id IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(self.platform_selection(platform).result_ids))
        if benchmark:
            conditions.append("benchmark = ?")
            params.append(benchmark)

        where_clause = " AND ".join(conditions) if conditions else "1=1"

        with self._connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"SELECT COUNT(*) FROM results WHERE {where_clause}",
                params,
            )
            return cursor.fetchone()[0]

    def platform_selection(
        self, platform: str | None = None, benchmark: str | None = None, scale_factor: float | None = None
    ) -> PlatformSelection:
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT id, platform, metadata_json FROM results "
                "WHERE (?1 IS NULL OR benchmark = ?1) AND (?2 IS NULL OR scale_factor = ?2) "
                "ORDER BY timestamp DESC",
                (benchmark, scale_factor),
            ).fetchall()
        return select_platforms(
            ((row["id"], row["platform"], json.loads(row["metadata_json"] or "{}")) for row in rows), platform
        )

    def get_platforms(self) -> list[str]:
        with self._connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT DISTINCT platform FROM results ORDER BY platform")
            return [row[0] for row in cursor.fetchall()]

    def get_benchmarks(self) -> list[str]:
        with self._connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT DISTINCT benchmark FROM results ORDER BY benchmark")
            return [row[0] for row in cursor.fetchall()]

    def delete_result(self, execution_id: str) -> bool:
        with self._connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "DELETE FROM results WHERE execution_id = ?",
                (execution_id,),
            )
            conn.commit()
            deleted = cursor.rowcount > 0
            if deleted:
                logger.info(f"Deleted result {execution_id}")
            return deleted

    def count_orphaned_queries(self) -> int:
        with self._connection() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*)
                FROM queries AS q
                WHERE NOT EXISTS (
                    SELECT 1 FROM results AS r WHERE r.id = q.result_id
                )
                """
            ).fetchone()
            return int(row[0])

    def repair_orphaned_queries(self, *, dry_run: bool = True) -> int:
        with self._connection() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*)
                FROM queries AS q
                WHERE NOT EXISTS (
                    SELECT 1 FROM results AS r WHERE r.id = q.result_id
                )
                """
            ).fetchone()
            orphan_count = int(row[0])
            if dry_run or orphan_count == 0:
                return orphan_count

            backup_table = _validate_backup_table_name(
                f"queries_orphan_backup_{datetime.now(timezone.utc):%Y%m%d%H%M%S%f}"
            )
            conn.execute(
                f"""
                CREATE TABLE {backup_table} AS
                SELECT q.*
                FROM queries AS q
                WHERE NOT EXISTS (
                    SELECT 1 FROM results AS r WHERE r.id = q.result_id
                )
                """
            )
            conn.execute(
                """
                DELETE FROM queries
                WHERE NOT EXISTS (
                    SELECT 1 FROM results AS r WHERE r.id = queries.result_id
                )
                """
            )
            conn.commit()
            logger.warning("Removed %d orphaned query rows; backup table: %s", orphan_count, backup_table)
            return orphan_count

    def calculate_rankings(
        self,
        benchmark: str,
        scale_factor: float,
        config: RankingConfig | None = None,
        include_unofficial: bool = False,
        fetch_mode: str | None = None,
        timing_method: int | None = None,
    ) -> list[PlatformRanking]:
        config = config or RankingConfig()

        cutoff = datetime.now(timezone.utc) - timedelta(days=config.lookback_days)

        with self._connection() as conn:
            cursor = conn.cursor()

            metric_col, order = _RANKING_METRIC_CONFIG.get(config.metric, _RANKING_METRIC_CONFIG["geometric_mean"])

            validation_filter = ""
            if config.require_success:
                validation_filter = "AND UPPER(validation_status) IN ('PASSED', 'NO_REFERENCE')"

            cursor.execute(
                "SELECT id, facts_json, platform, platform_version, timestamp, metadata_json FROM results "
                "WHERE benchmark = ? AND scale_factor = ?",
                (benchmark, scale_factor),
            )
            conn.execute("CREATE TEMP TABLE ranking_groups (result_id INTEGER, lane TEXT, variant TEXT, version TEXT)")
            groups, labels = _ranking_groups(cursor.fetchall(), benchmark, config.metric, include_unofficial)
            conn.executemany("INSERT INTO ranking_groups VALUES (?, ?, ?, ?)", groups)
            admitted = [group[0] for group in groups]
            admission_filter = (
                f"AND id IN ({', '.join(str(result_id) for result_id in admitted)})" if admitted else "AND 0"
            )

            mode_scope = (
                f"benchmark = ? AND scale_factor = ? AND timestamp >= ? AND {metric_col} IS NOT NULL "
                f"{validation_filter} {admission_filter}"
            )
            if fetch_mode is None:
                cursor.execute(
                    f"SELECT DISTINCT {_STORED_FETCH_MODE_SQL} AS mode FROM results WHERE {mode_scope}",
                    (benchmark, scale_factor, cutoff.isoformat()),
                )
                modes = sorted(row["mode"] for row in cursor.fetchall())
                if len(modes) > 1 or MIXED_FETCH_MODE in modes:
                    raise IncomparableModesError(
                        [
                            f"fetch mode differs across stored results ({', '.join(modes)}); rank one fetch mode at a time"
                        ]
                    )
                resolved_mode = modes[0] if modes else None
            else:
                resolved_mode = parse_fetch_mode(fetch_mode)
            mode_filter = f"AND {_STORED_FETCH_MODE_SQL} = '{resolved_mode}'" if resolved_mode else ""

            if timing_method is None:
                cursor.execute(
                    f"SELECT DISTINCT {_STORED_TIMING_METHOD_SQL} AS method FROM results "
                    f"WHERE {mode_scope} {mode_filter}",
                    (benchmark, scale_factor, cutoff.isoformat()),
                )
                methods = sorted(int(row["method"]) for row in cursor.fetchall())
                if len(methods) > 1:
                    raise IncomparableModesError(
                        [
                            "timing method differs across stored results "
                            f"({', '.join(str(method) for method in methods)}); rank one timing method at a time"
                        ]
                    )
                resolved_method = methods[0] if methods else None
            else:
                resolved_method = int(timing_method)
            if resolved_method is not None:
                mode_filter += f" AND {_STORED_TIMING_METHOD_SQL} = {resolved_method}"

            cursor.execute(
                f"""
                SELECT
                    platform,
                    platform_version,
                    ranking_groups.lane,
                    ranking_groups.variant,
                    ranking_groups.version,
                    AVG({metric_col}) as avg_score,
                    COUNT(*) as sample_count,
                    MAX(timestamp) as latest_timestamp
                FROM results JOIN ranking_groups ON ranking_groups.result_id = results.id
                WHERE benchmark = ?
                    AND scale_factor = ?
                    AND timestamp >= ?
                    AND {metric_col} IS NOT NULL
                    {validation_filter}
                    {admission_filter}
                    {mode_filter}
                GROUP BY ranking_groups.lane, ranking_groups.variant, ranking_groups.version
                HAVING COUNT(*) >= ?
                ORDER BY ranking_groups.lane, avg_score {order}
            """,
                (benchmark, scale_factor, cutoff.isoformat(), config.min_samples),
            )

            current_results = cursor.fetchall()

            prev_cutoff = cutoff - timedelta(days=config.lookback_days)
            cursor.execute(
                f"""
                SELECT
                    platform,
                    ranking_groups.lane,
                    ranking_groups.variant,
                    ranking_groups.version,
                    AVG({metric_col}) as avg_score
                FROM results JOIN ranking_groups ON ranking_groups.result_id = results.id
                WHERE benchmark = ?
                    AND scale_factor = ?
                    AND timestamp >= ?
                    AND timestamp < ?
                    AND {metric_col} IS NOT NULL
                    {validation_filter}
                    {admission_filter}
                    {mode_filter}
                GROUP BY ranking_groups.lane, ranking_groups.variant, ranking_groups.version
            """,
                (
                    benchmark,
                    scale_factor,
                    prev_cutoff.isoformat(),
                    cutoff.isoformat(),
                ),
            )

            previous_scores = {
                (row["lane"], row["variant"], row["version"]): row["avg_score"] for row in cursor.fetchall()
            }

            rankings = []
            lane_ranks: dict[tuple[str, str], int] = {}
            for row in current_results:
                money = json.loads(row["variant"])[-1]
                rank = lane_ranks[row["lane"], money] = lane_ranks.get((row["lane"], money), 0) + 1
                current_score = row["avg_score"]
                prev_score = previous_scores.get((row["lane"], row["variant"], row["version"]))
                trend, trend_change = self._calculate_ranking_trend(current_score, prev_score, config.metric)

                rankings.append(
                    PlatformRanking(
                        rank=rank,
                        platform=row["platform"],
                        platform_label=labels[row["variant"]],
                        platform_version=row["version"],
                        benchmark=benchmark,
                        scale_factor=scale_factor,
                        score=current_score,
                        sample_count=row["sample_count"],
                        latest_timestamp=datetime.fromisoformat(row["latest_timestamp"]),
                        trend=trend,
                        trend_change=trend_change,
                        lane=row["lane"],
                        variant=_ranking_variant_label(row["variant"]),
                    )
                )

            return rankings

    @staticmethod
    def _calculate_ranking_trend(
        current_score: float,
        previous_score: float | None,
        metric: str,
    ) -> tuple[str, float | None]:
        if previous_score is None:
            return "new", None
        if previous_score == 0:
            return "stable", 0.0

        change_pct = ((current_score - previous_score) / previous_score) * 100
        if metric in ("geometric_mean", "cost_efficiency"):
            if change_pct < -5:
                return "up", change_pct
            if change_pct > 5:
                return "down", change_pct
            return "stable", change_pct

        if change_pct > 5:
            return "up", change_pct
        if change_pct < -5:
            return "down", change_pct
        return "stable", change_pct

    def _variant_rows(
        self,
        platform: str,
        benchmark: str,
        scale_factor: float,
        result_ids: Collection[int] | None = None,
    ) -> list[tuple[str, float, ExecutionVariant]]:
        if result_ids is None:
            selected = self.platform_selection(platform, benchmark, scale_factor).groups
            result_ids = selected[0].result_ids if selected else ()
        with self._connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT timestamp, geometric_mean_ms, metadata_json, facts_json
                FROM results
                WHERE id IN (SELECT value FROM json_each(?))
                    AND benchmark = ?
                    AND scale_factor = ?
                    AND geometric_mean_ms IS NOT NULL
                    AND UPPER(validation_status) IN ('PASSED', 'NO_REFERENCE')
                ORDER BY timestamp DESC
            """,
                (json.dumps(tuple(result_ids)), benchmark, scale_factor),
            )
            parsed = [
                (row["timestamp"], row["geometric_mean_ms"], json.loads(row["metadata_json"] or "{}"), name)
                for row in cursor.fetchall()
                if not is_tpcdi_id(name := _stored_benchmark(benchmark, facts_from_json(row["facts_json"])))
            ]
        newest: dict[str | None, tuple[Any, ...]] = {}
        rows = []
        for timestamp, value, metadata, name in parsed:
            variant = _stored_variant({"platform": platform, "timestamp": timestamp}, metadata, name)
            measured = _measurement_key(
                benchmark,
                stored_comparison_metadata(corpus_rule.normalize_benchmark_id(name), metadata, platform, timestamp),
            )
            table_tag = table_mode_tag(variant.table_mode, variant.external_format)
            if newest.setdefault(table_tag, measured) == measured and _has_known_measurement(measured):
                rows.append((timestamp, value, variant))
        return rows

    def _distinct_variants(
        self, platform: str, benchmark: str, scale_factor: float, result_ids: Collection[int] | None = None
    ) -> list[ExecutionVariant]:
        variants: dict[tuple[str | None, str, str, str, str | None, str], ExecutionVariant] = {}
        for _, _, variant in self._variant_rows(platform, benchmark, scale_factor, result_ids):
            variants.setdefault(variant.comparison_key(), variant)
        return list(variants.values())

    def get_performance_trends(
        self,
        platform: str,
        benchmark: str,
        scale_factor: float,
        periods: int = 6,
        period_days: int = 30,
        variant: ExecutionVariant | None = None,
        result_ids: Collection[int] | None = None,
    ) -> list[PerformanceTrend]:
        rows = self._variant_rows(platform, benchmark, scale_factor, result_ids)
        if variant is None and rows:
            variant = rows[0][2]
        return self._period_trends(platform, benchmark, scale_factor, rows, variant, periods, period_days)

    @staticmethod
    def _period_trends(
        platform: str,
        benchmark: str,
        scale_factor: float,
        rows: list[tuple[str, float, ExecutionVariant]],
        variant: ExecutionVariant | None,
        periods: int,
        period_days: int,
    ) -> list[PerformanceTrend]:
        from datetime import timedelta

        if variant is None:
            return []
        key = variant.comparison_key()
        values = [(timestamp, value) for timestamp, value, row_variant in rows if row_variant.comparison_key() == key]
        now = datetime.now(timezone.utc)
        trends: list[PerformanceTrend] = []

        for i in range(periods):
            period_end = now - timedelta(days=i * period_days)
            period_start = period_end - timedelta(days=period_days)
            start_text, end_text = period_start.isoformat(), period_end.isoformat()
            window = [value for timestamp, value in values if start_text <= timestamp < end_text]
            if not window:
                continue
            trends.append(
                PerformanceTrend(
                    platform=platform,
                    benchmark=benchmark,
                    scale_factor=scale_factor,
                    period_start=period_start,
                    period_end=period_end,
                    avg_geometric_mean_ms=sum(window) / len(window),
                    min_geometric_mean_ms=min(window),
                    max_geometric_mean_ms=max(window),
                    sample_count=len(window),
                    change_pct=None,
                    is_regression=False,
                    variant=variant.describe(),
                )
            )

        for i in range(len(trends) - 1):
            current = trends[i]
            previous = trends[i + 1]
            if previous.avg_geometric_mean_ms > 0:
                change = (
                    (current.avg_geometric_mean_ms - previous.avg_geometric_mean_ms) / previous.avg_geometric_mean_ms
                ) * 100
                trends[i] = replace(current, change_pct=change, is_regression=is_regression(change))

        return trends

    def detect_regressions(
        self,
        threshold_pct: float = 10.0,
        lookback_days: int = 30,
    ) -> list[PerformanceTrend]:
        regressions = []

        with self._connection() as conn:
            workloads = conn.execute(
                "SELECT DISTINCT benchmark, scale_factor FROM results ORDER BY benchmark, scale_factor"
            ).fetchall()

        for benchmark, sf in workloads:
            for group in self.platform_selection(benchmark=benchmark, scale_factor=sf).groups:
                for variant in self._distinct_variants(group.name, benchmark, sf, group.result_ids):
                    trends = self.get_performance_trends(
                        group.name,
                        benchmark,
                        sf,
                        periods=2,
                        period_days=lookback_days,
                        variant=variant,
                        result_ids=group.result_ids,
                    )
                    regressions.extend(
                        replace(trend, platform_label=group.label, is_regression=True)
                        for trend in trends
                        if is_regression(trend.change_pct, threshold_pct)
                    )

        return regressions

    def get_summary_stats(self) -> dict[str, Any]:
        with self._connection() as conn:
            cursor = conn.cursor()

            cursor.execute("SELECT COUNT(*) FROM results")
            total_results = cursor.fetchone()[0]

            cursor.execute("SELECT COUNT(*) FROM queries")
            total_queries = cursor.fetchone()[0]

            cursor.execute("SELECT COUNT(DISTINCT platform) FROM results")
            unique_platforms = cursor.fetchone()[0]

            cursor.execute("SELECT COUNT(DISTINCT benchmark) FROM results")
            unique_benchmarks = cursor.fetchone()[0]

            cursor.execute("SELECT MIN(timestamp), MAX(timestamp) FROM results")
            row = cursor.fetchone()
            earliest = row[0]
            latest = row[1]

            return {
                "total_results": total_results,
                "total_queries": total_queries,
                "unique_platforms": unique_platforms,
                "unique_benchmarks": unique_benchmarks,
                "earliest_result": earliest,
                "latest_result": latest,
                "database_path": str(self.db_path),
                "schema_version": SCHEMA_VERSION,
            }

    def _backfill_facts(
        self, result: BenchmarkResults, facts: corpus_rule.Facts, data: Mapping[str, Any] | None = None
    ) -> bool:
        if not facts_describe_result(facts, result):
            logger.warning(
                "Not backfilling facts for %s: they describe a different benchmark or scale factor",
                result.execution_id,
            )
            return False
        payload = data if data is not None else build_result_payload(result)
        scores = (
            corpus_score.power_at_size(payload),
            corpus_score.throughput_at_size(payload),
            corpus_score.combined_score(payload),
        )
        version = comparison_identity(payload, "").comparison_version.version
        variant = _result_variant(result)
        facts_text = facts_to_json(facts)
        with self._connection() as conn:
            cursor = conn.execute(
                "UPDATE results SET facts_json = ?, power_at_size = ?, "
                "throughput_at_size = ?, qph_at_size = ?, "
                "metadata_json = json_set(COALESCE(metadata_json, '{}'), '$.comparison_version', ?, "
                "'$.execution_variant', json(?)) "
                "WHERE execution_id = ? AND benchmark = ? AND ABS(scale_factor - ?) < 1e-9 "
                "AND (facts_json IS NOT ? OR power_at_size IS NOT ? OR throughput_at_size IS NOT ? "
                "OR qph_at_size IS NOT ? OR json_extract(metadata_json, '$.comparison_version') IS NOT ? "
                "OR COALESCE(json_extract(metadata_json, '$.execution_variant.table_mode'), 'native') IS NOT ? "
                "OR json_extract(metadata_json, '$.execution_variant.external_format') IS NOT ? "
                "OR json_extract(metadata_json, '$.execution_variant.money_arithmetic') IS NOT ?)",
                (
                    facts_text,
                    *scores,
                    version,
                    json.dumps(asdict(variant)),
                    result.execution_id,
                    result.benchmark_name,
                    result.scale_factor,
                    facts_text,
                    *scores,
                    version,
                    variant.table_mode,
                    variant.external_format,
                    variant.money_arithmetic,
                ),
            )
            conn.commit()
            return cursor.rowcount > 0

    def count_tpcdi_results(self) -> int:
        with self._connection() as conn:
            rows = conn.execute("SELECT benchmark, facts_json FROM results").fetchall()
        return sum(is_tpcdi_id(_stored_benchmark(row["benchmark"], facts_from_json(row["facts_json"]))) for row in rows)

    def count_undetermined(self) -> int:
        with self._connection() as conn:
            rows = conn.execute("SELECT facts_json FROM results").fetchall()
        return sum(
            1
            for row in rows
            if outcome_from_stored_facts(row["facts_json"]).class_name == corpus_rule.CLASS_UNDETERMINED
        )

    def import_results_from_directory(
        self,
        directory: Path,
        pattern: str = "**/*.json",
        include_unofficial: bool = False,
    ) -> tuple[int, int, int]:
        from benchbox.core.results.loader import load_result_file

        imported = 0
        skipped = 0
        excluded = 0

        for file_path in directory.glob(pattern):
            try:
                result, data = load_result_file(file_path)
                facts = corpus_rule.facts_from_result(data, known_defects=corpus_rule.sidecar_known_defects(file_path))
                outcome = corpus_rule.derive_outcome(facts)
                if outcome.held_reason == corpus_rule.HELD_NO_TIMED_PHASE:
                    logger.warning("Skipped %s: no timed phase ran, so it is not a result", file_path.name)
                    skipped += 1
                    continue
                if not include_unofficial and outcome.maintainer_admission and not outcome.public_admission:
                    excluded += 1
                    continue
                self.store_result(result, facts, data=data)
                imported += 1
            except ValueError as e:
                if "already exists" in str(e):
                    if self._backfill_facts(result, facts, data):
                        imported += 1
                    else:
                        skipped += 1
                else:
                    logger.warning(f"Failed to import {file_path}: {e}")
                    skipped += 1
            except Exception as e:
                logger.warning(f"Failed to import {file_path}: {e}")
                skipped += 1

        return imported, skipped, excluded
