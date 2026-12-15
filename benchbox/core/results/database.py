# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from benchbox.core.cost.models import cost_status_of, published_total_cost
from benchbox.core.results import corpus_rule, corpus_score
from benchbox.core.results.comparison_identity import comparison_identity
from benchbox.core.results.comparison_modes import (
    IncomparableModesError,
    results_fetch_mode,
    results_timing_method,
    stored_fetch_mode,
    stored_timing_method,
)
from benchbox.core.results.environment import build_platform_metadata_payload
from benchbox.core.results.execution_variant import ExecutionVariant, platform_info_bundle, read_execution_variant
from benchbox.core.results.fetch_mode import MIXED_FETCH_MODE, parse_fetch_mode
from benchbox.core.results.models import BenchmarkResults
from benchbox.core.results.platform_options import sanitize_platform_options
from benchbox.core.results.power_stream_policy import power_sequence, results_power_sequence
from benchbox.core.results.query_workload_policy import (
    bundle_query_workload_tag,
    effective_results_query_revisions,
    stored_query_revisions_key,
    stored_query_workload_tag,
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
from benchbox.core.results.schema import build_result_payload
from benchbox.core.results.tpcdi_audit import audited_validation_status, is_tpcdi_id

logger = logging.getLogger(__name__)

DEFAULT_DB_PATH = Path.home() / ".benchbox" / "results.db"

SCHEMA_VERSION = 5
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
    phase: str | None = None
    run_number: int | None = None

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
            phase=row["phase"],
            run_number=row["run_number"],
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
    return read_execution_variant(bundle)


def _stored_variant(platform: str, metadata: Mapping[str, Any]) -> ExecutionVariant:
    stored = metadata.get("execution_variant")
    if isinstance(stored, Mapping):
        try:
            return ExecutionVariant(**stored)
        except TypeError:
            pass
    platform_block = metadata.get("platform")
    deployment = platform_block.get("deployment") if isinstance(platform_block, Mapping) else None
    info = metadata.get("platform_info")
    return read_execution_variant(
        platform_info_bundle(platform, info if isinstance(info, Mapping) else None, deployment=deployment)
    )


@dataclass
class RankingConfig:
    metric: str = "geometric_mean"
    min_samples: int = 1
    lookback_days: int = 90
    require_success: bool = True


def _workload_metadata(result: Any) -> dict[str, Any]:
    effective_revisions, _ = effective_results_query_revisions(result)
    return {"query_revisions": effective_revisions} if effective_revisions else {}


def _stored_scores(payload: Mapping[str, Any]) -> tuple[float | None, float | None, float | None]:
    return (
        corpus_score.power_at_size(payload),
        corpus_score.throughput_at_size(payload),
        corpus_score.combined_score(payload),
    )


def _ranking_lanes(
    outcome: corpus_rule.Outcome, metric: str, benchmark_id: str, metadata: Mapping[str, Any]
) -> tuple[str, ...]:
    workload_tag = stored_query_workload_tag(benchmark_id, metadata)
    if benchmark_id == "tpcds_obt" and workload_tag is None:
        return ()
    lanes = outcome.lanes or ("timings_only",)
    if metric == "power_at_size" and corpus_rule.LANE_POWER_ONLY in lanes:
        lanes = (corpus_rule.LANE_POWER_ONLY,)
    elif metric == "throughput_at_size" and corpus_rule.LANE_THROUGHPUT in lanes:
        lanes = (corpus_rule.LANE_THROUGHPUT,)
    return tuple(f"{lane}/{workload_tag}" for lane in lanes) if workload_tag else lanes


def _import_source_key(path: Path) -> str:
    return hashlib.sha256(os.path.abspath(path).encode()).hexdigest()


def _obt_geomean_ms(payload: Mapping[str, Any]) -> float:
    from statistics import geometric_mean, median

    measured: dict[str, list[float]] = {}
    phase = "power" if corpus_rule.PHASE_POWER in (corpus_rule.phases_ran(payload) or ()) else "throughput"
    for row in payload["queries"]:
        if row.get("run_type") == "measurement" and row["test_type"] == phase:
            measured.setdefault(row["id"], []).append(float(row["ms"]))
    return geometric_mean(median(times) for times in measured.values())


def _obt_query_rows(result_id: int, payload: Mapping[str, Any]) -> Iterator[tuple[Any, ...]]:
    for order, row in enumerate(payload.get("queries", []), 1):
        if isinstance(row, Mapping) and row.get("run_type") == "measurement" and row.get("ms") is not None:
            yield (
                result_id,
                row.get("id"),
                row.get("stream", row.get("stream_id", 0)),
                order,
                row["ms"],
                row.get("status", "FAILED"),
                row.get("rows"),
                row.get("iter", row.get("iteration", 1)),
                row.get("test_type") or "power",
                row.get("run", 1),
            )


def _store_obt_queries(cursor: sqlite3.Cursor, result_id: int, payload: Mapping[str, Any]) -> None:
    cursor.execute("SAVEPOINT obt_queries")
    try:
        cursor.executemany(
            "INSERT INTO queries (result_id, query_id, stream_id, execution_order, execution_time_ms, "
            "status, rows_returned, iteration, phase, run_number) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            _obt_query_rows(result_id, payload),
        )
    except (sqlite3.Error, TypeError, ValueError):
        cursor.execute("ROLLBACK TO obt_queries")
    cursor.execute("RELEASE obt_queries")


def _storage_evidence(
    result: BenchmarkResults, facts: corpus_rule.Facts, payload: Mapping[str, Any]
) -> tuple[str, str | None, float | None]:
    reported = result.geometric_mean_execution_time
    geomean = reported * 1000 if reported is not None else None
    if result.benchmark_id != "tpcds_obt":
        return facts_to_json(facts), None, geomean
    from benchbox.validation.bundle import obt_eligibility_errors

    benchmark = payload.get("benchmark", {})
    if (
        facts.benchmark != "tpcds_obt"
        or benchmark.get("id") != "tpcds_obt"
        or benchmark.get("scale_factor") != result.scale_factor
        or payload.get("run", {}).get("id") != result.execution_id
        or obt_eligibility_errors(payload, allow_retained=True)
    ):
        return facts_to_json(replace(facts, validation_failed=True)), None, None
    workload = bundle_query_workload_tag(payload) or ""
    return facts_to_json(facts), workload, _obt_geomean_ms(payload) if workload else geomean


def _refresh_obt_result(
    existing: sqlite3.Row, result: BenchmarkResults, metadata: dict[str, Any], facts_text: str
) -> bool:
    if (
        existing["benchmark"] != result.benchmark_name
        or existing["scale_factor"] != result.scale_factor
        or existing["platform"] != result.platform
    ):
        return False
    facts = facts_from_json(existing["facts_json"])
    if facts is not None and facts.benchmark != "tpcds_obt":
        return False
    previous = json.loads(existing["metadata_json"] or "{}")
    source = previous.get("obt_import_source")
    if not source:
        if "obt_bundle_sha256" in previous:
            return True
        digest = metadata["obt_bundle_sha256"]
        return (
            digest in corpus_rule.RETAINED_LEGACY_OBT_DIGESTS or digest in corpus_rule.RETAINED_OBT_NO_REFERENCE_DIGESTS
        )
    if source != metadata["obt_import_source"]:
        return False
    return previous.get("obt_bundle_sha256") != metadata["obt_bundle_sha256"] or existing["facts_json"] != facts_text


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
                    if current_version < 5:
                        columns = {column["name"] for column in cursor.execute("PRAGMA table_info(queries)")}
                        if "phase" not in columns:
                            cursor.execute("ALTER TABLE queries ADD COLUMN phase TEXT")
                        if "run_number" not in columns:
                            cursor.execute("ALTER TABLE queries ADD COLUMN run_number INTEGER")
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS results_obt_source ON results(json_extract(metadata_json, '$.obt_import_source'))"
                )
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
                phase TEXT,
                run_number INTEGER,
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

    @staticmethod
    def _storage_metadata(result: BenchmarkResults, payload: Mapping[str, Any]) -> dict[str, Any]:
        metadata: dict[str, Any] = {
            "system_profile": result.system_profile,
            "platform_info": sanitize_platform_options(result.platform_info or {}),
            "tunings_applied": result.tunings_applied,
            "test_execution_type": result.test_execution_type,
            "execution_variant": asdict(_result_variant(result)),
            "fetch_mode": results_fetch_mode(result),
            "timing_method": int(results_timing_method(result)),
            "power_sequence": results_power_sequence(result),
        }
        metadata.update(_workload_metadata(result))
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

        if result.benchmark_id == "tpcds_obt":
            metadata["obt_bundle_sha256"] = corpus_rule.obt_archive_digest(payload)
        return metadata

    def store_result(
        self, result: BenchmarkResults, facts: corpus_rule.Facts | None = None, *, data: Mapping[str, Any] | None = None
    ) -> int:
        payload = data if data is not None else build_result_payload(result)
        return self._write_result(result, facts, payload)

    def _prepare_result_import(
        self,
        conn: sqlite3.Connection,
        result: BenchmarkResults,
        metadata: dict[str, Any],
        facts_text: str,
        import_path: Path | None,
        existing_only: bool,
    ) -> tuple[bool, sqlite3.Row | None]:
        if import_path is not None:
            source = _import_source_key(import_path)
            replacement = result if result.benchmark_id == "tpcds_obt" else None
            self._withdraw_obt_source(conn, source, replacement)
            if replacement is not None:
                metadata["obt_import_source"] = source
        existing = conn.execute("SELECT * FROM results WHERE execution_id = ?", (result.execution_id,)).fetchone()
        if existing is None:
            return not existing_only, None
        if import_path is None or result.benchmark_id != "tpcds_obt":
            conn.commit()
            raise ValueError(f"Result with execution_id '{result.execution_id}' already exists")
        return _refresh_obt_result(existing, result, metadata, facts_text), existing

    def _write_result(
        self,
        result: BenchmarkResults,
        facts: corpus_rule.Facts | None,
        payload: Mapping[str, Any],
        *,
        import_path: Path | None = None,
        existing_only: bool = False,
    ) -> int:
        if facts is not None and not facts_describe_result(facts, result):
            raise ValueError(
                f"Facts for execution_id '{result.execution_id}' describe a different benchmark or scale factor"
            )
        config_hash = self._compute_config_hash(result)
        scores = _stored_scores(payload)
        platform_version = result.platform_info.get("platform_version") if result.platform_info else None
        total_cost = published_total_cost(result.cost_summary)
        metadata = self._storage_metadata(result, payload)
        facts_text, workload, geometric_mean_ms = _storage_evidence(
            result, facts if facts is not None else facts_for_result(result), payload
        )
        status = result.validation_status.upper()
        if workload is not None:
            metadata["obt_workload"] = workload
        elif result.benchmark_id == "tpcds_obt":
            status = "FAILED"
            scores = (None, None, None)
        with self._connection() as conn:
            cursor = conn.cursor()
            cursor.execute("BEGIN IMMEDIATE")
            write, existing = self._prepare_result_import(
                conn, result, metadata, facts_text, import_path, existing_only
            )
            if not write:
                conn.commit()
                return 0
            cursor.execute(
                """
                INSERT INTO results (
                    execution_id, platform, platform_version, benchmark, scale_factor,
                    timestamp, duration_seconds, total_queries, successful_queries,
                    failed_queries, geometric_mean_ms, power_at_size, throughput_at_size,
                    qph_at_size, total_cost, validation_status, config_hash,
                    facts_json, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(execution_id) DO UPDATE SET
                    platform_version = excluded.platform_version, timestamp = excluded.timestamp,
                    duration_seconds = excluded.duration_seconds, total_queries = excluded.total_queries,
                    successful_queries = excluded.successful_queries, failed_queries = excluded.failed_queries,
                    geometric_mean_ms = excluded.geometric_mean_ms, power_at_size = excluded.power_at_size,
                    throughput_at_size = excluded.throughput_at_size, qph_at_size = excluded.qph_at_size,
                    total_cost = excluded.total_cost, validation_status = excluded.validation_status,
                    config_hash = excluded.config_hash, facts_json = excluded.facts_json,
                    metadata_json = excluded.metadata_json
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
                    status,
                    config_hash,
                    facts_text,
                    json.dumps(metadata),
                ),
            )
            result_id = existing["id"] if existing is not None else cursor.lastrowid or 0
            if existing is not None:
                cursor.execute("DELETE FROM queries WHERE result_id = ?", (result_id,))
            if result.benchmark_id == "tpcds_obt":
                _store_obt_queries(cursor, result_id, payload)
            else:
                self._store_power_queries(cursor, result_id, result)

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

    @staticmethod
    def _store_power_queries(cursor: sqlite3.Cursor, result_id: int, result: BenchmarkResults) -> None:
        if not result.execution_phases or not result.execution_phases.power_test:
            return
        persist_costs = cost_status_of(result.cost_summary) not in {"unavailable", "not_comparable_gateway"}
        cursor.executemany(
            "INSERT INTO queries (result_id, query_id, stream_id, execution_order, execution_time_ms, "
            "status, rows_returned, cost, iteration) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                (
                    result_id,
                    execution.query_id,
                    execution.stream_id,
                    execution.execution_order,
                    execution.execution_time_ms,
                    execution.status,
                    execution.rows_returned,
                    execution.cost if persist_costs else None,
                    execution.iteration,
                )
                for execution in result.execution_phases.power_test.query_executions
            ),
        )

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
            conditions.append("platform = ?")
            params.append(platform)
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
            conditions.append("platform = ?")
            params.append(platform)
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

            cursor.execute("BEGIN")
            metric_col, order = _RANKING_METRIC_CONFIG.get(config.metric, _RANKING_METRIC_CONFIG["geometric_mean"])

            validation_filter = ""
            if config.require_success:
                validation_filter = "AND UPPER(validation_status) IN ('PASSED', 'NO_REFERENCE')"

            cursor.execute(
                "SELECT id, facts_json, platform, platform_version, metadata_json FROM results "
                "WHERE benchmark = ? AND scale_factor = ?",
                (benchmark, scale_factor),
            )
            conn.execute("CREATE TEMP TABLE ranking_groups (result_id INTEGER, lane TEXT, variant TEXT, version TEXT)")
            groups = []
            for row in cursor.fetchall():
                facts = facts_from_json(row["facts_json"])
                if is_tpcdi_id(_stored_benchmark(benchmark, facts)):
                    continue
                outcome = corpus_rule.derive_outcome(facts) if facts is not None else outcome_from_stored_facts(None)
                if not admitted_for_ranking(outcome, include_unofficial, config.metric):
                    continue
                metadata = json.loads(row["metadata_json"]) if row["metadata_json"] else {}
                variant = _stored_variant(row["platform"], metadata)
                variant_id = json.dumps([row["platform"], *variant.comparison_key()])
                version = metadata.get("comparison_version", row["platform_version"])
                lanes = _ranking_lanes(outcome, config.metric, _stored_benchmark(benchmark, facts), metadata)
                groups.extend((row["id"], lane, variant_id, version) for lane in lanes)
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
            lane_ranks: dict[str, int] = {}
            for row in current_results:
                rank = lane_ranks[row["lane"]] = lane_ranks.get(row["lane"], 0) + 1
                platform = row["platform"]
                current_score = row["avg_score"]
                prev_score = previous_scores.get((row["lane"], row["variant"], row["version"]))
                _, deployment, engine, gateway, execution_class = json.loads(row["variant"])
                variant_label = ", ".join(
                    [str(engine)]
                    + ([f"deployment={deployment}"] if deployment else [])
                    + ([f"gateway={gateway}"] if gateway != "native" else [])
                    + ([f"class={execution_class}"] if execution_class != "native" else [])
                )
                trend, trend_change = self._calculate_ranking_trend(current_score, prev_score, config.metric)

                rankings.append(
                    PlatformRanking(
                        rank=rank,
                        platform=platform,
                        platform_version=row["version"],
                        benchmark=benchmark,
                        scale_factor=scale_factor,
                        score=current_score,
                        sample_count=row["sample_count"],
                        latest_timestamp=datetime.fromisoformat(row["latest_timestamp"]),
                        trend=trend,
                        trend_change=trend_change,
                        lane=row["lane"],
                        variant=variant_label,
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
        self, platform: str, benchmark: str, scale_factor: float
    ) -> list[tuple[str, float, ExecutionVariant]]:
        with self._connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT timestamp, geometric_mean_ms, metadata_json, facts_json
                FROM results
                WHERE platform = ?
                    AND benchmark = ?
                    AND scale_factor = ?
                    AND geometric_mean_ms IS NOT NULL
                    AND UPPER(validation_status) IN ('PASSED', 'NO_REFERENCE')
                ORDER BY timestamp DESC
            """,
                (platform, benchmark, scale_factor),
            )
            parsed = []
            for row in cursor:
                canonical = _stored_benchmark(benchmark, facts_from_json(row["facts_json"]))
                metadata = json.loads(row["metadata_json"] or "{}")
                if is_tpcdi_id(canonical) or (canonical == "tpcds_obt" and "obt_workload" not in metadata):
                    continue
                revision = stored_query_revisions_key(canonical, metadata)
                parsed.append((row["timestamp"], row["geometric_mean_ms"], metadata, revision))
        newest_mode = stored_fetch_mode(parsed[0][2]) if parsed else None
        if newest_mode == MIXED_FETCH_MODE:
            return []
        newest_method = stored_timing_method(parsed[0][2]) if parsed else None
        newest_sequence = power_sequence(parsed[0][2].get("power_sequence")) if parsed else None
        newest_revisions = parsed[0][3] if parsed else None
        return [
            (timestamp, value, _stored_variant(platform, metadata))
            for timestamp, value, metadata, revision in parsed
            if stored_fetch_mode(metadata) == newest_mode
            and stored_timing_method(metadata) == newest_method
            and power_sequence(metadata.get("power_sequence")) == newest_sequence
            and revision == newest_revisions
        ]

    def _distinct_variants(self, platform: str, benchmark: str, scale_factor: float) -> list[ExecutionVariant]:
        variants: dict[tuple[str | None, str, str, str], ExecutionVariant] = {}
        for _, _, variant in self._variant_rows(platform, benchmark, scale_factor):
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
    ) -> list[PerformanceTrend]:
        rows = self._variant_rows(platform, benchmark, scale_factor)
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

        platforms = self.get_platforms()
        benchmarks = self.get_benchmarks()

        for platform in platforms:
            for benchmark in benchmarks:
                with self._connection() as conn:
                    cursor = conn.cursor()
                    cursor.execute(
                        """
                        SELECT DISTINCT scale_factor
                        FROM results
                        WHERE platform = ? AND benchmark = ?
                    """,
                        (platform, benchmark),
                    )
                    scale_factors = [row[0] for row in cursor.fetchall()]

                for sf in scale_factors:
                    for variant in self._distinct_variants(platform, benchmark, sf):
                        trends = self.get_performance_trends(
                            platform, benchmark, sf, periods=2, period_days=lookback_days, variant=variant
                        )
                        regressions.extend(
                            replace(trend, is_regression=True)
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
        scores = _stored_scores(payload)
        version = comparison_identity(payload, "").comparison_version.version
        facts_text = facts_to_json(facts)
        with self._connection() as conn:
            cursor = conn.execute(
                "UPDATE results SET facts_json = ?, power_at_size = ?, throughput_at_size = ?, qph_at_size = ?, "
                "metadata_json = json_set(COALESCE(metadata_json, '{}'), '$.comparison_version', ?) "
                "WHERE execution_id = ? AND benchmark = ? AND ABS(scale_factor - ?) < 1e-9 "
                "AND COALESCE(json_extract(facts_json, '$.benchmark'), benchmark) <> 'tpcds_obt' "
                "AND json_type(metadata_json, '$.obt_bundle_sha256') IS NULL "
                "AND json_type(metadata_json, '$.obt_import_source') IS NULL "
                "AND (facts_json IS NOT ? OR power_at_size IS NOT ? OR throughput_at_size IS NOT ? "
                "OR qph_at_size IS NOT ? OR json_extract(metadata_json, '$.comparison_version') IS NOT ?)",
                (
                    facts_text,
                    *scores,
                    version,
                    result.execution_id,
                    result.benchmark_name,
                    result.scale_factor,
                    facts_text,
                    *scores,
                    version,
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

    @staticmethod
    def _withdraw_obt_source(
        conn: sqlite3.Connection, source: str, replacement: BenchmarkResults | None = None
    ) -> None:
        identity = (
            (replacement.execution_id, replacement.benchmark_name, replacement.scale_factor, replacement.platform)
            if replacement
            else (None,) * 4
        )
        cursor = conn.execute(
            "UPDATE results SET validation_status = 'FAILED', geometric_mean_ms = NULL, power_at_size = NULL, "
            "throughput_at_size = NULL, qph_at_size = NULL, "
            "facts_json = json_set(facts_json, '$.validation_failed', json('true')), "
            "metadata_json = json_remove(metadata_json, '$.obt_workload', '$.obt_bundle_sha256') "
            "WHERE json_extract(metadata_json, '$.obt_import_source') = ? "
            "AND (execution_id, benchmark, scale_factor, platform) IS NOT (?, ?, ?, ?) RETURNING id",
            (source, *identity),
        )
        conn.executemany("DELETE FROM queries WHERE result_id = ?", cursor.fetchall())

    def _withdraw_invalid_import(self, path: Path) -> None:
        with self._connection() as conn:
            self._withdraw_obt_source(conn, _import_source_key(path))
            conn.commit()

    def import_results_from_directory(
        self,
        directory: Path,
        pattern: str = "**/*.json",
        include_unofficial: bool = False,
    ) -> tuple[int, int, int]:
        from benchbox.core.results.loader import ResultLoadError, load_result_file

        imported = 0
        skipped = 0
        excluded = 0

        for file_path in directory.glob(pattern):
            try:
                result, data = load_result_file(file_path)
            except (ResultLoadError, ValueError, OSError, AttributeError, TypeError) as exc:
                self._withdraw_invalid_import(file_path)
                logger.warning("Failed to load %s: %s", file_path, exc)
                skipped += 1
                continue
            try:
                facts = corpus_rule.facts_from_result(data, known_defects=corpus_rule.sidecar_known_defects(file_path))
                outcome = corpus_rule.derive_outcome(facts)
                no_timing = outcome.held_reason == corpus_rule.HELD_NO_TIMED_PHASE
                unofficial = not include_unofficial and outcome.maintainer_admission and not outcome.public_admission
                if no_timing or unofficial:
                    if result.benchmark_id == "tpcds_obt":
                        self._write_result(result, facts, data, import_path=file_path, existing_only=True)
                    else:
                        self._withdraw_invalid_import(file_path)
                if no_timing:
                    logger.warning("Skipped %s: no timed phase ran, so it is not a result", file_path.name)
                    skipped += 1
                    continue
                if unofficial:
                    excluded += 1
                    continue
                if not self._write_result(result, facts, data, import_path=file_path):
                    skipped += 1
                    continue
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
