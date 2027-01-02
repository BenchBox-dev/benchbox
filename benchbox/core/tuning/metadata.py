# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

import hashlib
import json
import logging
import sys
from collections.abc import Callable, Iterable, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterator, Optional
from uuid import uuid4

from benchbox.core.exceptions import TuningRecordIntegrityError
from benchbox.core.primitives_benchmark_utils import failed_platform_error
from benchbox.utils.dialect_utils import translate_ddl, translate_sql_query

from .interface import BenchmarkTunings, TableTuning, TuningColumn, TuningType, UnifiedTuningConfiguration

logger = logging.getLogger(__name__)

NO_TUNING_METADATA_ERROR = "No tuning metadata found in database"
_TABLE_STATE_COLUMNS = ("column_name", "column_order", "configuration_hash")

_COLUMN_TUNING_TYPE_VALUES = frozenset(
    {
        TuningType.PARTITIONING.value,
        TuningType.CLUSTERING.value,
        TuningType.DISTRIBUTION.value,
        TuningType.SORTING.value,
    }
)


_RUN_SCOPED_OPTIMIZATIONS = frozenset({"spark", "hnsw_settings", "clickhouse_settings", "clickhouse_query_settings"})
_PLATFORM_KEY_ALIASES = {
    "apache_doris": "doris",
    "azure_synapse": "synapse",
    "fabric_warehouse": "fabric_dw",
}

_TSQL_PLATFORMS = frozenset({"synapse", "fabric_dw"})
_POSTGRES_CATALOG_PLATFORMS = frozenset(
    {"postgresql", "timescaledb", "pg_duckdb", "pg_mooncake", "paradedb", "citus", "cedardb"}
)
_TRUNCATE_ONLY_PLATFORMS = frozenset({"starrocks", "spark", "pyspark", "pyspark_sql", "lakesail", "velox"})

_CLICKHOUSE_METADATA_OPTIONS: dict[str, Any] = {
    "type_map": {"VARCHAR": "VARCHAR", "INT": "INTEGER", "TIMESTAMP": "TIMESTAMP"},
    "default_layout": {"engine": "MergeTree()", "sort_by": ("table_name", "tuning_type")},
}
_METADATA_COLUMNS = """
            table_name VARCHAR(255) NOT NULL,
            tuning_type VARCHAR(50) NOT NULL,
            column_name VARCHAR(255) NOT NULL,
            column_order INTEGER NOT NULL,
            configuration_hash VARCHAR(64) NOT NULL,
            created_at TIMESTAMP NOT NULL,
            platform VARCHAR(50) NOT NULL"""
_METADATA_DDL_TARGETS: dict[str, tuple[str, dict[str, Any]]] = {
    "bigquery": (
        "bigquery",
        {
            "type_map": {"VARCHAR": "STRING", "INT": "INT64", "TIMESTAMP": "TIMESTAMP"},
            "drop_type_parameters": {"STRING"},
        },
    ),
    "presto": ("presto", {"strip_not_null": True}),
    "synapse": ("tsql", {}),
    "fabric_dw": ("tsql", {}),
    "snowflake": ("snowflake", {"type_map": {"INT": "INTEGER", "TIMESTAMP": "TIMESTAMP_NTZ"}}),
    "doris": (
        "doris",
        {
            "default_layout": {
                "key_model": "duplicate",
                "key_columns": ["table_name", "tuning_type"],
                "distribution": "hash",
                "distribute_by": ["table_name"],
                "buckets": 1,
                "properties": {"replication_num": "1"},
            }
        },
    ),
    "clickhouse": ("clickhouse", _CLICKHOUSE_METADATA_OPTIONS),
    "clickhouse_local": ("clickhouse", _CLICKHOUSE_METADATA_OPTIONS),
    "clickhouse_server": ("clickhouse", _CLICKHOUSE_METADATA_OPTIONS),
    "clickhouse_cloud": ("clickhouse", _CLICKHOUSE_METADATA_OPTIONS),
}

_MARKER_DDL_TARGETS: dict[str, tuple[str, dict[str, Any]]] = {
    "questdb": ("questdb", {"drop_type_parameters": {"VARCHAR"}}),
}


def _driver_paramstyle(connection: Any) -> str | None:
    for candidate in (connection, getattr(connection, "_conn", None), getattr(connection, "_connection", None)):
        if candidate is None:
            continue
        for attribute in ("paramstyle", "_paramstyle"):
            style = getattr(candidate, attribute, None)
            if isinstance(style, str):
                return style
        parts = (type(candidate).__module__ or "").split(".")
        for end in range(len(parts), 0, -1):
            style = getattr(sys.modules.get(".".join(parts[:end])), "paramstyle", None)
            if isinstance(style, str):
                return style
    return None


def is_spark_session(connection: Any) -> bool:
    return hasattr(connection, "sql") and not any(
        hasattr(connection, name) for name in ("cursor", "execute", "query", "exec")
    )


@contextmanager
def _statement_cursor(connection: Any, sql: str | None = None) -> Iterator[Any]:
    cursor = connection.cursor()
    try:
        if sql is not None:
            cursor.execute(sql)
            if (err := failed_platform_error(cursor)) is not None:
                raise RuntimeError(f"Tuning metadata query failed: {err}")
        yield cursor
    finally:
        close = getattr(cursor, "close", None)
        if cursor is not connection and callable(close):
            close()


def read_rows(
    platform_adapter: Any,
    connection: Any,
    sql: str,
    qualify: Callable[[str], str] = lambda sql: sql,
    columns: tuple[str, ...] = (),
    execute: Callable[[Any, str], Any] | None = None,
) -> list[tuple]:
    if hasattr(connection, "cursor"):
        with _statement_cursor(connection, sql) as cursor:
            return cursor.fetchall()
    if hasattr(connection, "execute"):
        result = connection.execute(sql)
        if (err := failed_platform_error(result)) is not None:
            raise RuntimeError(f"Tuning metadata query failed: {err}")
        return result.fetchall() if hasattr(result, "fetchall") else list(result)
    if callable(query := getattr(connection, "query", None)):
        return list(query(qualify(sql)).result())
    if is_spark_session(connection):
        return [tuple(row) for row in connection.sql(sql).collect()]
    if callable(fetch_rows := getattr(platform_adapter, "fetch_rows", None)):
        rows = fetch_rows(connection, sql)
    else:
        rows = execute(connection, sql) if execute is not None else None
    if rows is None:
        raise TypeError(f"Cannot read tuning metadata through a {type(connection).__name__}")
    return [tuple(row[key] for key in columns or row) if isinstance(row, Mapping) else row for row in rows]


def _first_column(row: Any) -> Any:
    try:
        return row[0]
    except (TypeError, IndexError, KeyError):
        return None


def _insert_value_mark(connection: Any) -> str:
    return "%s" if _driver_paramstyle(connection) in {"format", "pyformat"} else "?"


def _column_tuned_table_names(tunings: BenchmarkTunings) -> set[str]:
    return {
        name
        for name, table_tuning in tunings.table_tunings.items()
        if any(table_tuning.get_columns_by_type(tuning_type) for tuning_type in TuningType)
    }


def _normalize_platform_key(raw: object) -> str:
    key = str(raw).strip().lower().replace("-", "_").replace(" ", "_")
    return _PLATFORM_KEY_ALIASES.get(key, key)


_SNOWFLAKE_NO_CURRENT_NAMESPACE_ERRNOS = frozenset({90105, 90106})
_MAY_BE_A_DENIAL = ("access denied", "not authorized", "permission", "insufficient privileges", "or perhaps")


def _spark_error_class(error: BaseException) -> Optional[str]:
    for name in ("getCondition", "getErrorClass"):
        if callable(getter := getattr(error, name, None)):
            return getter()
    return None


def metadata_store_unsupported_reason(platform: object) -> Optional[str]:
    if _normalize_platform_key(platform) == "athena":
        return (
            "Tuning metadata is not supported on Athena: the metadata table "
            "needs an Iceberg table with an explicit warehouse LOCATION, which "
            "BenchBox does not provision."
        )
    return None


@dataclass
class TuningMetadata:
    table_name: str
    tuning_type: str
    column_name: str
    column_order: int
    configuration_hash: str
    created_at: datetime
    platform: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "table_name": self.table_name,
            "tuning_type": self.tuning_type,
            "column_name": self.column_name,
            "column_order": self.column_order,
            "configuration_hash": self.configuration_hash,
            "created_at": self.created_at.isoformat(),
            "platform": self.platform,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TuningMetadata":
        created_at = data["created_at"]
        if isinstance(created_at, str):
            created_at = datetime.fromisoformat(created_at)

        return cls(
            table_name=data["table_name"],
            tuning_type=data["tuning_type"],
            column_name=data["column_name"],
            column_order=data["column_order"],
            configuration_hash=data["configuration_hash"],
            created_at=created_at,
            platform=data["platform"],
        )


@dataclass(frozen=True)
class _TuningSnapshot:
    tunings: BenchmarkTunings
    sections: dict[str, str]
    settings: str | None
    completion_recorded: bool


@dataclass
class MetadataValidationResult:
    is_valid: bool = True
    errors: list[str] = field(default_factory=list)
    check_error: str | None = None
    warnings: list[str] = field(default_factory=list)
    missing_tables: set[str] = field(default_factory=set)
    extra_tables: set[str] = field(default_factory=set)
    configuration_mismatches: dict[str, str] = field(default_factory=dict)
    drifted_sections: set[str] = field(default_factory=set)
    completion_unproven: bool = False

    def add_error(self, message: str) -> None:
        self.errors.append(message)
        self.is_valid = False

    def add_warning(self, message: str) -> None:
        self.warnings.append(message)

    def has_issues(self) -> bool:
        return len(self.errors) > 0 or len(self.warnings) > 0

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"is_valid": self.is_valid}
        if self.errors:
            payload["errors"] = list(self.errors)
        if self.warnings:
            payload["warnings"] = list(self.warnings)
        if self.missing_tables:
            payload["missing_tables"] = sorted(self.missing_tables)
        if self.extra_tables:
            payload["extra_tables"] = sorted(self.extra_tables)
        if self.configuration_mismatches:
            payload["configuration_mismatches"] = dict(sorted(self.configuration_mismatches.items()))
        if self.drifted_sections:
            payload["drifted_sections"] = sorted(self.drifted_sections)
        return payload


class TuningMetadataManager:
    _SECTION_MARKER_TABLE = "__benchbox_tuning_sections__"

    _TUNING_TYPE_SCHEMA_VERSION = "schema_version"
    _TUNING_TYPE_CONSTRAINTS_HASH = "constraints_hash"
    _TUNING_TYPE_PLATFORM_OPT_HASH = "platform_optimizations_hash"
    _TUNING_TYPE_TABLE_ATTRIBUTES_HASH = "table_attributes_hash"
    _TUNING_TYPE_COLUMNS_HASH = "columns_hash"
    _TUNING_TYPE_RUN_KIND = "run_kind"
    _TUNED_RUN_VALUE = "tuned"
    _TUNING_TYPE_TUNED_TABLE = "tuned_table"
    _RETIRED_VALUE = "retired"
    _UNSCOPED_TUNED_RUN = "*"
    _REFRESH_STATE_TABLE = "__benchbox_refresh_state__"
    _TUNING_TYPE_REFRESH_STATE = "refresh_state"
    _REFRESHED_VALUE = "refreshed"
    _ANY_TABLE_REFRESHED = "refresh_state"
    _LEGACY_LAYOUT = "load_layout"
    _TUNING_TYPE_LOAD_LAYOUT = "table_layout"
    _TUNING_TYPE_GLOBAL_LAYOUT = "global_layout"
    _ALL_TABLES_LOADED = "__all_tables__"
    UNRECORDED_LOAD_LAYOUT = "unrecorded"

    _METADATA_SCHEMA_VERSION = 3

    _CONSTRAINTS_SECTION = "constraints"
    _PLATFORM_OPTIMIZATIONS_SECTION = "platform_optimizations"
    _TABLE_ATTRIBUTES_SECTION = "table_attributes"

    def __init__(
        self,
        platform_adapter,
        database_name: Optional[str] = None,
        connection_config: Optional[dict[str, Any]] = None,
        connection: Any = None,
    ):
        self.platform_adapter = platform_adapter
        self.database_name = database_name
        self.connection_config = dict(connection_config or {})
        self._shared_connection = connection
        self.logger = logging.getLogger(f"{self.__class__.__name__}")
        self._metadata_table_name = "benchbox_tuning_metadata"
        qualifier = getattr(platform_adapter, "tuning_metadata_schema", None)
        schema = qualifier(self.connection_config) if callable(qualifier) else None
        if isinstance(schema, str):
            self._metadata_table_name = f"{schema}.{self._metadata_table_name}"
        self._table_exists = None
        self.last_load_error: str | None = None
        self.last_load_records_invalid = False
        self.marker_save_failed = False
        self.pending_generation: tuple[int, str] | None = None

    @contextmanager
    def _managed_connection(self) -> Iterator[Any]:
        if self._shared_connection is not None:
            yield self._shared_connection
            return
        guard = getattr(self.platform_adapter, "non_destructive_connection_context", None)
        with ExitStack() as stack:
            if guard is not None:
                stack.enter_context(guard())
            temp_conn = self.platform_adapter.create_connection(**self._connection_kwargs())
            stack.callback(self.platform_adapter.close_connection, temp_conn)
            yield temp_conn

    def _connection_kwargs(self) -> dict[str, Any]:
        config = dict(self.platform_adapter.platform_config)
        config.update(self.connection_config)
        if self.database_name is not None:
            config["database"] = self.database_name
        return config

    def _is_missing_metadata_table_error(self, exc: Exception) -> bool:
        current: BaseException | None = exc
        seen: set[int] = set()
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            message = str(current).lower()
            if getattr(current, "errno", None) in _SNOWFLAKE_NO_CURRENT_NAMESPACE_ERRNOS:
                return True
            if self._metadata_table_name.lower() in message:
                if _spark_error_class(current) == "TABLE_OR_VIEW_NOT_FOUND" or "table_or_view_not_found" in message:
                    return True
                code = getattr(current, "sqlstate", None) or getattr(current, "pgcode", None)
                errno = getattr(current, "errno", None) or getattr(current, "code", None)
                if code == "42P01" or errno in {60, 1146}:
                    return True
                if "sqlstate: 42p01" in message:
                    return True
                if any(
                    phrase in message
                    for phrase in (
                        "does not exist",
                        "no such table",
                        "unknown table",
                        "undefined table",
                        "not found",
                        "invalid object name",
                    )
                ):
                    if any(phrase in message for phrase in _MAY_BE_A_DENIAL):
                        return self._metadata_table_is_not_listed()
                    return True
            current = getattr(current, "orig", None) or current.__cause__ or current.__context__
        return False

    def _metadata_table_is_not_listed(self) -> bool:
        try:
            with self._managed_connection() as conn:
                listed = self.platform_adapter._get_existing_tables(conn)
        except Exception as exc:
            self.logger.debug(f"Could not list tables to tell a missing metadata table from a denied one: {exc}")
            return False
        table = self._metadata_table_name.split(".")[-1].strip('`"[]').lower()
        if table in {str(name).strip('`"[]').lower() for name in listed}:
            return False
        self.logger.warning(
            "No tuning records table is listed, although the server's message also fits a denial. If this role "
            "cannot see the table, the database may hold records BenchBox cannot read."
        )
        return True

    def _platform_key(self) -> str:
        canonical = getattr(self.platform_adapter, "canonical_platform_type", None)
        if canonical:
            return _normalize_platform_key(canonical)
        return _normalize_platform_key(self.platform_adapter.platform_name)

    @staticmethod
    def _hash_section(payload: dict[str, Any]) -> str:
        blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    @staticmethod
    def _constraints_payload(unified_config: UnifiedTuningConfiguration, *, legacy: bool = False) -> dict[str, Any]:
        payload = {
            "unique_constraints": unified_config.unique_constraints.to_dict(),
            "check_constraints": unified_config.check_constraints.to_dict(),
        }
        if not legacy:
            payload = {
                "primary_keys": unified_config.primary_keys.to_dict(),
                "foreign_keys": unified_config.foreign_keys.to_dict(),
                **payload,
            }
        return payload

    @staticmethod
    def _table_attributes_payload(unified_config: UnifiedTuningConfiguration) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        for table_name, table_tuning in sorted(unified_config.table_tunings.items()):
            sections: dict[str, Any] = {}
            for tuning_type in TuningType:
                columns = table_tuning.get_columns_by_type(tuning_type)
                if columns:
                    sections[tuning_type.value] = [
                        column.to_dict() for column in sorted(columns, key=lambda column: column.order)
                    ]
            for placement_flag in ("reference", "columnar"):
                if getattr(table_tuning, placement_flag, False):
                    sections[placement_flag] = True
            payload[table_name] = sections
        return payload

    @staticmethod
    def _platform_optimizations_payload(unified_config: UnifiedTuningConfiguration) -> dict[str, Any]:
        return {
            key: value
            for key, value in unified_config.platform_optimizations.to_dict().items()
            if key not in _RUN_SCOPED_OPTIMIZATIONS
        }

    def _build_section_marker_records(
        self, unified_config: UnifiedTuningConfiguration, platform: str, created_at: datetime
    ) -> list["TuningMetadata"]:
        constraints_payload = self._constraints_payload(unified_config)
        platform_optimizations_payload = self._platform_optimizations_payload(unified_config)
        table_attributes_payload = self._table_attributes_payload(unified_config)

        return [
            TuningMetadata(
                table_name=self._SECTION_MARKER_TABLE,
                tuning_type=self._TUNING_TYPE_SCHEMA_VERSION,
                column_name="schema_version",
                column_order=self._METADATA_SCHEMA_VERSION,
                configuration_hash=str(self._METADATA_SCHEMA_VERSION),
                created_at=created_at,
                platform=platform,
            ),
            TuningMetadata(
                table_name=self._SECTION_MARKER_TABLE,
                tuning_type=self._TUNING_TYPE_CONSTRAINTS_HASH,
                column_name="constraints_hash",
                column_order=0,
                configuration_hash=self._hash_section(constraints_payload),
                created_at=created_at,
                platform=platform,
            ),
            TuningMetadata(
                table_name=self._SECTION_MARKER_TABLE,
                tuning_type=self._TUNING_TYPE_PLATFORM_OPT_HASH,
                column_name="platform_optimizations_hash",
                column_order=0,
                configuration_hash=self._hash_section(platform_optimizations_payload),
                created_at=created_at,
                platform=platform,
            ),
            TuningMetadata(
                table_name=self._SECTION_MARKER_TABLE,
                tuning_type=self._TUNING_TYPE_TABLE_ATTRIBUTES_HASH,
                column_name="table_attributes_hash",
                column_order=0,
                configuration_hash=self._hash_section(table_attributes_payload),
                created_at=created_at,
                platform=platform,
            ),
        ]

    def _save_section_markers(
        self, unified_config: UnifiedTuningConfiguration, attempt: tuple[int, str], columns_hash: str
    ) -> bool:
        generation, writer = attempt
        try:
            created_at = datetime.now()
            platform = self._platform_key()
            records = self._build_section_marker_records(unified_config, platform, created_at)
            records.append(
                TuningMetadata(
                    self._SECTION_MARKER_TABLE,
                    self._TUNING_TYPE_COLUMNS_HASH,
                    writer,
                    -generation,
                    columns_hash,
                    created_at,
                    platform,
                )
            )
            for record in records:
                record.column_order = -generation
                if record.tuning_type == self._TUNING_TYPE_SCHEMA_VERSION:
                    record.column_name = writer
            self._batch_insert_records(records)
            self._batch_insert_records(
                self._build_tuned_run_records(self._settings_fingerprint(unified_config), created_at, generation)
            )
            self.marker_save_failed = False
            return True
        except Exception as e:
            self.marker_save_failed = True
            self.logger.warning(f"Failed to complete tuning metadata; database reuse is unsafe: {e}")
            return False

    def write_tuned_run_marker(self) -> bool:
        try:
            if not self.create_metadata_table():
                return False
            attempt = self._begin_tuned_generation()
            if not self._owns_tuning_attempt(attempt, before_load=True):
                return False
            self.pending_generation = attempt
            return True
        except Exception as e:
            self.logger.error(f"Failed to write tuned-run marker: {e}")
            return False

    def _owns_tuning_attempt(self, attempt: tuple[int, str], *, before_load: bool = False) -> bool:
        generation, writer = attempt
        probe = (
            f"SELECT column_name FROM {self._metadata_table_name} "
            f"WHERE table_name = '{self._SECTION_MARKER_TABLE}' AND tuning_type = '{self._TUNING_TYPE_RUN_KIND}' "
            f"AND column_order {'>=' if before_load else '='} {generation}"
        )
        with self._managed_connection() as conn:
            rows = self._fetch_all(conn, probe)
        if not rows and not before_load:
            records = self._build_tuned_run_records(self._TUNED_RUN_VALUE, datetime.now(), generation)
            records[0].column_name = writer
            self._batch_insert_records(records)
        return len(rows) == 1 and _first_column(rows[0]) == writer

    def _legacy_boundary(self, rows: list[tuple]) -> str:
        legacy = sorted(
            tuple(map(str, row[:4] + row[5:] if row[1] == self._TUNING_TYPE_TUNED_TABLE else row))
            for row in rows
            if row[0] == self._SECTION_MARKER_TABLE
            and row[1] in (self._TUNING_TYPE_RUN_KIND, self._TUNING_TYPE_TUNED_TABLE)
            and row[3] == 0
        )
        return self._hash_section({"legacy": legacy}) if legacy else ""

    def _begin_tuned_generation(self) -> tuple[int, str]:
        self._name_tables_tuned_by_an_earlier_version()
        rows = self._snapshot_records()
        states = self._snapshot_states(rows)
        tables = self._benchmark_tables()
        for name, (number, value) in states.items():
            if (
                number
                and value == self._TUNED_RUN_VALUE
                and (not tables or name == self._UNSCOPED_TUNED_RUN or name in tables)
            ):
                raise RuntimeError("Unfinished tuning load; use a fresh target before starting another load")
        generation = max((generation for generation, _ in states.values()), default=0) + 1
        writer = f"{uuid4().hex}:{self._legacy_boundary(rows)}"
        records = self._build_tuned_run_records(self._TUNED_RUN_VALUE, datetime.now(), generation)
        records[0].column_name = writer
        self._batch_insert_records(records)
        return generation, writer

    def _build_tuned_run_records(self, settings: str, created_at: datetime, generation: int) -> list["TuningMetadata"]:
        marks = []
        tables = sorted(self._benchmark_tables() or {self._UNSCOPED_TUNED_RUN})
        if settings == self._TUNED_RUN_VALUE:
            scope = self._hash_section({"tables": tables}) if generation else self._TUNED_RUN_VALUE
            marks.append((self._TUNING_TYPE_RUN_KIND, "run_kind", scope))
        marks.extend((self._TUNING_TYPE_TUNED_TABLE, table, settings) for table in tables)
        return [
            TuningMetadata(
                table_name=self._SECTION_MARKER_TABLE,
                tuning_type=tuning_type,
                column_name=name,
                column_order=generation,
                configuration_hash=value,
                created_at=created_at,
                platform=self._platform_key(),
            )
            for tuning_type, name, value in marks
        ]

    def _settings_fingerprint(self, unified_config: UnifiedTuningConfiguration) -> str:
        sections = self._build_section_marker_records(unified_config, self._platform_key(), datetime.now())
        settings = {record.tuning_type: record.configuration_hash for record in sections}
        settings["tables"] = self._as_benchmark_tunings(unified_config).get_configuration_hash()
        if getattr(self.platform_adapter, "table_mode", None) == "external":
            settings["table_mode"] = "external"
        return self._hash_section(settings)

    def _tuned_table_states(self) -> dict[str, tuple[int, str]]:
        query_sql = (
            f"SELECT column_name, column_order, configuration_hash FROM {self._metadata_table_name} "
            f"WHERE table_name = '{self._SECTION_MARKER_TABLE}' "
            f"AND tuning_type = '{self._TUNING_TYPE_TUNED_TABLE}'"
        )
        with self._managed_connection() as conn:
            return self._latest_tuned_states(self._fetch_all(conn, query_sql, _TABLE_STATE_COLUMNS))

    def _latest_tuned_states(self, rows: Iterable[tuple[str, int, str]]) -> dict[str, tuple[int, str]]:
        latest: dict[str, tuple[int, list[str]]] = {}
        for table, generation, settings in rows:
            name, generation = str(table).lower(), int(generation)
            if name not in latest or generation > latest[name][0]:
                latest[name] = (generation, [])
            if generation == latest[name][0]:
                latest[name][1].append(settings)
        states = {}
        for table, (generation, settings) in latest.items():
            if all(value == self._RETIRED_VALUE for value in settings):
                states[table] = (generation, self._RETIRED_VALUE)
                continue
            if generation:
                if len(settings) != 2 or self._TUNED_RUN_VALUE not in settings:
                    states[table] = (generation, self._TUNED_RUN_VALUE)
                    continue
                settings.remove(self._TUNED_RUN_VALUE)
            states[table] = (generation, settings[0] if len(settings) == 1 else self._TUNED_RUN_VALUE)
        return states

    def _tuned_tables(self) -> dict[str, str]:
        return {table: settings for table, (_, settings) in self._tuned_table_states().items()}

    def _active_states(self, states: dict[str, tuple[int, str]]) -> dict[str, tuple[int, str]]:
        if not self._benchmark_tables():
            return states
        return {
            name: state
            for name, state in states.items()
            if name == self._UNSCOPED_TUNED_RUN or state[1] != self._RETIRED_VALUE
        }

    def _applicable_tuned_state(self, states: dict[str, tuple[int, str]]) -> tuple[int, str]:
        tables = self._benchmark_tables()
        unscoped = states.get(self._UNSCOPED_TUNED_RUN, (0, self._TUNED_RUN_VALUE))
        if not tables:
            applicable = set(states.values())
        else:
            applicable = {states.get(table, (0, self._TUNED_RUN_VALUE)) for table in tables}
            if unscoped[0] and unscoped[0] >= max(generation for generation, _ in applicable):
                applicable.add((unscoped[0], self._TUNED_RUN_VALUE))
        if len(applicable) == 1:
            return next(iter(applicable))
        generation = max((generation for generation, _ in applicable), default=0)
        return generation, self._TUNED_RUN_VALUE

    def tuned_records_apply_to_this_benchmark(self) -> bool:
        states = self._tuned_table_states()
        if not states:
            return True
        active = self._active_states(states)
        tables = self._benchmark_tables()
        return bool(active) and (not tables or self._UNSCOPED_TUNED_RUN in active or not tables.isdisjoint(active))

    def has_tuned_run_marker(self) -> bool:
        if not self._table_exists_check():
            if self.last_load_error:
                raise RuntimeError(f"Could not read the tuned-run marker: {self.last_load_error}")
            return False
        query_sql = self._first_row_query(
            "SELECT 1 FROM "
            f"{self._metadata_table_name} "
            f"WHERE table_name = '{self._SECTION_MARKER_TABLE}' "
            f"AND ((tuning_type = '{self._TUNING_TYPE_RUN_KIND}' AND column_order = 0) "
            f"OR (tuning_type = '{self._TUNING_TYPE_TUNED_TABLE}' AND "
            f"(configuration_hash <> '{self._RETIRED_VALUE}' OR column_name = '{self._UNSCOPED_TUNED_RUN}')))"
        )
        with self._managed_connection() as conn:
            return self._fetch_one(conn, query_sql) is not None

    def write_refresh_marker(self) -> bool:
        if not self.create_metadata_table():
            return False
        refreshed = self._refreshed_tables()
        if None in refreshed:
            return True
        tables = self._benchmark_tables()
        created_at = datetime.now()
        records = [
            TuningMetadata(
                table_name=self._REFRESH_STATE_TABLE,
                tuning_type=self._TUNING_TYPE_REFRESH_STATE,
                column_name=table,
                column_order=int(bool(tables)),
                configuration_hash=self._REFRESHED_VALUE,
                created_at=created_at,
                platform=self._platform_key(),
            )
            for table in (sorted(tables - refreshed) if tables else [self._ANY_TABLE_REFRESHED])
        ]
        if records:
            self._batch_insert_records(records)
        self._table_exists = True
        return True

    def _benchmark_tables(self) -> set[str]:
        from benchbox.core.validation.expected_tables import created_table_names

        current_benchmark = getattr(self.platform_adapter, "_current_benchmark", None)
        return created_table_names(current_benchmark()) if callable(current_benchmark) else set()

    def _global_refresh_sql(self, prefix: str = "") -> str:
        return f"({prefix}column_order = 0 AND {prefix}column_name = '{self._ANY_TABLE_REFRESHED}')"

    def clear_refresh_marker(self) -> bool:
        if not self._table_exists_check():
            return True
        delete_sql = (
            f"DELETE FROM {self._metadata_table_name} WHERE table_name = '{self._REFRESH_STATE_TABLE}' "
            f"AND tuning_type = '{self._TUNING_TYPE_REFRESH_STATE}'"
        )
        if tables := self._benchmark_tables():
            names = ", ".join(self._format_literal(table) for table in sorted(tables))
            delete_sql += f" AND column_name IN ({names}) AND NOT {self._global_refresh_sql()}"
        else:
            delete_sql += f" AND {self._global_refresh_sql()}"
        with self._managed_connection() as conn:
            self._execute_sql(conn, delete_sql)
            commit = getattr(conn, "commit", None)
            if callable(commit):
                commit()
        return True

    def _names_sql(self, tables: set[str]) -> str:
        return " UNION ALL ".join(f"SELECT {self._format_literal(table)} AS name" for table in sorted(tables))

    def _name_tuned_tables_sql(self, qualified_name: str, kept: str) -> str:
        return (
            f"INSERT INTO {qualified_name} "
            f"SELECT '{self._SECTION_MARKER_TABLE}', '{self._TUNING_TYPE_TUNED_TABLE}', kept.name, 0, "
            f"'{self._TUNED_RUN_VALUE}', state.created_at, state.platform FROM ("
            f"SELECT MIN(created_at) AS created_at, MIN(platform) AS platform, "
            f"SUM(CASE WHEN tuning_type = '{self._TUNING_TYPE_TUNED_TABLE}' THEN 1 ELSE 0 END) AS tuned_rows FROM {qualified_name} "
            f"WHERE table_name <> '{self._REFRESH_STATE_TABLE}' "
            f") state CROSS JOIN ({kept}) kept WHERE state.tuned_rows = 0"
        )

    def _uses_shared_tuning_inventory(self) -> bool:
        adapter = self.platform_adapter
        return (
            getattr(adapter, "_tuning_inventory_in_current_schema", False) is True
            or getattr(adapter, "resets_tables_in_place", False) is True
        )

    def _legacy_tuning_inventory(self, conn: Any) -> set[str]:
        if getattr(self.platform_adapter, "_tuning_inventory_in_current_schema", False) is True:
            rows = self._fetch_all(
                conn,
                "SELECT lower(table_name) AS table_name FROM information_schema.tables "
                "WHERE table_catalog = current_database() AND table_schema = current_schema()",
                ("table_name",),
            )
            return {_first_column(row) for row in rows}
        return set(self.platform_adapter._get_existing_tables(conn))

    def _name_tables_tuned_by_an_earlier_version(self) -> None:
        tables = self._benchmark_tables()
        if not self._uses_shared_tuning_inventory() or not tables or self._tuned_tables():
            return
        if self.load_tunings() is None:
            if self.last_load_error:
                raise RuntimeError(f"Could not read the tuning records: {self.last_load_error}")
            return
        with self._managed_connection() as conn:
            try:
                inventory = self._legacy_tuning_inventory(conn)
                others = self.platform_adapter._unrelated_tables(inventory) if inventory else {self._UNSCOPED_TUNED_RUN}
            except Exception:
                others = {self._UNSCOPED_TUNED_RUN}
            if others:
                self._execute_sql(conn, self._name_tuned_tables_sql(self._metadata_table_name, self._names_sql(others)))

    def forget_tunings_statements(
        self, qualified_name: str, reset_tables: set[str], kept_tables: set[str]
    ) -> list[str]:
        kept = self._names_sql(kept_tables)
        name_the_refreshed_tables = (
            f"INSERT INTO {qualified_name} "
            "SELECT state.table_name, state.tuning_type, kept.name, 1, state.configuration_hash, "
            f"state.created_at, state.platform FROM {qualified_name} state CROSS JOIN ({kept}) kept "
            f"WHERE state.table_name = '{self._REFRESH_STATE_TABLE}' "
            f"AND state.tuning_type = '{self._TUNING_TYPE_REFRESH_STATE}' "
            f"AND {self._global_refresh_sql('state.')}"
        )
        reset = ", ".join(self._format_literal(table) for table in sorted(reset_tables))
        retire = (
            f"UPDATE {qualified_name} SET table_name = '{self._REFRESH_STATE_TABLE}', tuning_type = 'discarded'"
            if self._platform_key() == "questdb"
            else f"DELETE FROM {qualified_name}"
        )
        forget = (
            f"{retire} WHERE table_name = '{self._REFRESH_STATE_TABLE}' "
            f"AND ((tuning_type IN ('{self._TUNING_TYPE_REFRESH_STATE}', '{self._TUNING_TYPE_LOAD_LAYOUT}') "
            f"AND column_name IN ({reset})) OR "
            f"(tuning_type = '{self._TUNING_TYPE_REFRESH_STATE}' AND {self._global_refresh_sql()}) OR "
            f"tuning_type = '{self._TUNING_TYPE_GLOBAL_LAYOUT}' OR "
            f"(tuning_type = '{self._LEGACY_LAYOUT}' AND column_name IN ({reset}, '{self._ALL_TABLES_LOADED}')))"
        )
        statements = [
            name_the_refreshed_tables,
            self._name_tuned_tables_sql(qualified_name, kept),
            self._retire_tables_sql(qualified_name, reset),
        ]
        if self._ALL_TABLES_LOADED in kept_tables:
            statements.append(
                f"UPDATE {qualified_name} SET tuning_type = '{self._TUNING_TYPE_LOAD_LAYOUT}' "
                f"WHERE table_name = '{self._REFRESH_STATE_TABLE}' AND tuning_type = '{self._LEGACY_LAYOUT}' "
                f"AND column_name = '{self._ALL_TABLES_LOADED}'"
            )
        statements.append(forget)
        return statements

    def _retire_tables_sql(self, qualified_name: str, reset: str) -> str:
        return (
            f"UPDATE {qualified_name} SET configuration_hash = '{self._RETIRED_VALUE}' "
            f"WHERE tuning_type = '{self._TUNING_TYPE_TUNED_TABLE}' "
            f"AND column_name IN ({reset}, '{self._UNSCOPED_TUNED_RUN}')"
        )

    def has_refresh_marker(self) -> bool:
        refreshed = self._refreshed_tables()
        if not refreshed or None in refreshed:
            return bool(refreshed)
        tables = self._benchmark_tables()
        return not tables or not refreshed.isdisjoint(tables)

    def loaded_layouts(self) -> set[str]:
        records = self._load_layout_records()
        return {records.get(table, (0, self.UNRECORDED_LOAD_LAYOUT))[1] for table in self._benchmark_tables() or {None}}

    def write_load_layout(self, layout: str) -> bool:
        records = self._load_layout_records()
        stale = {
            table: records.get(table, (0, self.UNRECORDED_LOAD_LAYOUT)) for table in self._benchmark_tables() or {None}
        }
        stale = {table: record for table, record in stale.items() if record[1] != layout}
        if not stale:
            return True
        if not self.create_metadata_table():
            return False
        created_at = datetime.now()
        self._batch_insert_records(
            [
                TuningMetadata(
                    table_name=self._REFRESH_STATE_TABLE,
                    tuning_type=self._TUNING_TYPE_LOAD_LAYOUT if table is not None else self._TUNING_TYPE_GLOBAL_LAYOUT,
                    column_name=table if table is not None else self._ALL_TABLES_LOADED,
                    column_order=sequence + 1,
                    configuration_hash=layout,
                    created_at=created_at,
                    platform=self._platform_key(),
                )
                for table, (sequence, _) in stale.items()
            ]
        )
        self._table_exists = True
        return True

    def _load_layout_records(self) -> dict[str | None, tuple[int, str]]:
        self.last_load_error = None
        if not self._table_exists_check():
            if self.last_load_error:
                raise RuntimeError(f"Could not read the loaded file layout: {self.last_load_error}")
            return {}
        query_sql = (
            f"SELECT column_name, column_order, configuration_hash, tuning_type FROM {self._metadata_table_name} "
            f"WHERE table_name = '{self._REFRESH_STATE_TABLE}' "
            f"AND tuning_type IN ('{self._LEGACY_LAYOUT}', '{self._TUNING_TYPE_LOAD_LAYOUT}', "
            f"'{self._TUNING_TYPE_GLOBAL_LAYOUT}')"
        )
        records: dict[str | None, tuple[int, str]] = {}
        with self._managed_connection() as conn:
            for row in self._fetch_all(conn, query_sql, (*_TABLE_STATE_COLUMNS, "tuning_type")):
                name, sequence, layout, kind = str(row[0]).lower(), int(row[1]), str(row[2]), row[3]
                if kind == self._LEGACY_LAYOUT and name == self._ALL_TABLES_LOADED:
                    keys = (name, None)
                else:
                    keys = (None if kind == self._TUNING_TYPE_GLOBAL_LAYOUT else name,)
                for table in keys:
                    if table not in records or sequence > records[table][0]:
                        records[table] = (sequence, layout)
                    elif sequence == records[table][0] and layout != records[table][1]:
                        raise TuningRecordIntegrityError("Conflicting file layouts; database reuse is unsafe")
        return records

    def _refreshed_tables(self) -> set[str | None]:
        self.last_load_error = None
        if not self._table_exists_check():
            if self.last_load_error:
                raise RuntimeError(f"Could not read the refresh marker: {self.last_load_error}")
            return set()
        query_sql = (
            f"SELECT column_name, column_order FROM {self._metadata_table_name} "
            f"WHERE table_name = '{self._REFRESH_STATE_TABLE}' "
            f"AND tuning_type = '{self._TUNING_TYPE_REFRESH_STATE}' "
            f"AND configuration_hash = '{self._REFRESHED_VALUE}'"
        )
        with self._managed_connection() as conn:
            return {
                None if name == self._ANY_TABLE_REFRESHED and int(order) == 0 else str(name).lower()
                for name, order in self._fetch_all(conn, query_sql, ("column_name", "column_order"))
            }

    def _saved_settings_cover_this_benchmark(
        self, unified_config: UnifiedTuningConfiguration, settings: str | None
    ) -> bool:
        if settings is not None:
            return settings == self._settings_fingerprint(unified_config)
        if not self._uses_shared_tuning_inventory():
            return True
        tables = self._benchmark_tables()
        with self._managed_connection() as conn:
            existing = self._legacy_tuning_inventory(conn)
            return bool(tables) and tables <= existing and not self.platform_adapter._unrelated_tables(existing)

    def _compare_section_hashes(
        self,
        unified_config: UnifiedTuningConfiguration,
        result: MetadataValidationResult,
        existing_markers: dict[str, str],
    ) -> None:
        if not existing_markers:
            result.add_warning(
                "No section-hash metadata found in database (written by an older BenchBox "
                "version, or no tunings have been saved yet); unique/check constraint and "
                "platform-optimization drift cannot be detected for this database."
            )
            return

        try:
            schema_version = int(existing_markers.get(self._TUNING_TYPE_SCHEMA_VERSION, "1"))
        except (TypeError, ValueError):
            result.add_error("Unreadable tuning metadata schema version; database reuse is unsafe")
            return
        if schema_version > self._METADATA_SCHEMA_VERSION:
            result.add_error(
                f"Unsupported tuning metadata schema version {schema_version}; "
                f"this BenchBox supports up to {self._METADATA_SCHEMA_VERSION}"
            )
            return

        if missing_markers := sorted(self._required_sections(schema_version) - existing_markers.keys()):
            result.add_error(
                "Incomplete tuning metadata section markers; database reuse is unsafe "
                f"(missing: {', '.join(missing_markers)})"
            )
            return

        constraints_payload = self._constraints_payload(unified_config, legacy=schema_version < 3)
        if schema_version < 3:
            result.add_warning(
                "Legacy tuning metadata schema does not record primary/foreign-key or column-attribute drift"
            )
        expected_constraints_hash = self._hash_section(constraints_payload)
        expected_platform_opt_hash = self._hash_section(self._platform_optimizations_payload(unified_config))

        existing_constraints_hash = existing_markers.get(self._TUNING_TYPE_CONSTRAINTS_HASH)
        existing_platform_opt_hash = existing_markers.get(self._TUNING_TYPE_PLATFORM_OPT_HASH)
        existing_table_attributes_hash = existing_markers.get(self._TUNING_TYPE_TABLE_ATTRIBUTES_HASH)

        if existing_constraints_hash is not None and existing_constraints_hash != expected_constraints_hash:
            result.drifted_sections.add(self._CONSTRAINTS_SECTION)
            result.add_error(
                "Primary/foreign/unique/check constraint configuration drift detected: persisted database metadata "
                "does not match the expected configuration (constraint enablement changed since the database was tuned)."
            )

        if existing_platform_opt_hash is not None and existing_platform_opt_hash != expected_platform_opt_hash:
            result.drifted_sections.add(self._PLATFORM_OPTIMIZATIONS_SECTION)
            result.add_error(
                "Platform-optimization configuration drift detected: persisted database metadata "
                "does not match the expected configuration (e.g. z-ordering, liquid clustering, "
                "bloom filters, auto-optimize/compact, or materialized views changed since the "
                "database was tuned)."
            )

        if schema_version >= 3:
            table_attributes_payload = self._table_attributes_payload(unified_config)
            if existing_table_attributes_hash != self._hash_section(table_attributes_payload):
                result.drifted_sections.add(self._TABLE_ATTRIBUTES_SECTION)
                result.configuration_mismatches[self._TABLE_ATTRIBUTES_SECTION] = (
                    "Persisted column attributes do not match expected sort order, null placement, compression, "
                    "type, or table placement"
                )
                result.add_error("Table tuning column attributes drifted from persisted database metadata")

    _INDEX_PLAIN_FORM_PLATFORMS = _POSTGRES_CATALOG_PLATFORMS | {"duckdb", "motherduck", "sqlite"}
    _INDEX_TSQL_PLATFORMS = frozenset({"synapse"})

    def _first_row_query(self, select_sql: str) -> str:
        limited = f"{select_sql} LIMIT 1"
        if self._platform_key() in _TSQL_PLATFORMS:
            return translate_sql_query(limited, "tsql", source_dialect="standard", identify=False)
        return limited

    def unsupported_reason(self) -> Optional[str]:
        return metadata_store_unsupported_reason(self._platform_key())

    def create_metadata_table(self) -> bool:
        if self._table_exists:
            return True

        unsupported = self.unsupported_reason()
        if unsupported is not None:
            self.logger.error(unsupported)
            return False

        try:
            self.logger.info(f"Creating tuning metadata table: {self._metadata_table_name}")
            self._create_table(self._get_create_table_sql())
        except Exception as e:
            self.logger.error(f"Failed to create metadata table: {e}")
            return False

        self._table_exists = True

        index_sql = self._get_create_index_sql()
        if index_sql:
            try:
                with self._managed_connection() as conn:
                    self._execute_sql(conn, index_sql)
            except Exception as e:
                self.logger.warning(f"Failed to create tuning metadata index (non-fatal): {e}")
        return True

    def create_marker_table(self, name: str, schema: Optional[str] = None) -> None:
        platform = self._platform_key()
        target = _MARKER_DDL_TARGETS.get(platform, _METADATA_DDL_TARGETS.get(platform))
        null = " NOT NULL" if target and "default_layout" in target[1] else ""
        columns = f"table_name VARCHAR(255){null}, tuning_type VARCHAR(50){null}"
        self._create_table(self._get_create_table_sql(name, columns, target=target, schema=schema))

    def _create_table(self, create_sql: str) -> None:
        with self._managed_connection() as conn:
            self._execute_sql(conn, create_sql)

    def _get_create_table_sql(
        self,
        name: Optional[str] = None,
        columns: str = _METADATA_COLUMNS,
        *,
        target: Optional[tuple[str, dict[str, Any]]] = None,
        schema: Optional[str] = None,
    ) -> str:
        target = target or _METADATA_DDL_TARGETS.get(self._platform_key())
        table = name or self._metadata_table_name
        if schema and target is None:
            table = f"{schema}.{table}"
        base_sql = f"""
        CREATE TABLE IF NOT EXISTS {table} ({columns}
        )"""

        if target is None:
            return base_sql
        dialect, options = target
        return translate_ddl(base_sql, dialect, identify=False, schema=schema, **options)[0]

    def _get_create_index_sql(self) -> Optional[str]:
        platform = self._platform_key()
        index_name = f"idx_{self._metadata_table_name}_lookup"

        if (
            platform in {"clickhouse", "clickhouse_local", "clickhouse_server", "clickhouse_cloud"}
            or platform == "bigquery"
        ):
            return None
        elif platform in self._INDEX_PLAIN_FORM_PLATFORMS:
            return f"""
            CREATE INDEX IF NOT EXISTS {index_name}
            ON {self._metadata_table_name} (table_name, configuration_hash)
            """
        elif platform in self._INDEX_TSQL_PLATFORMS:
            return f"""
            IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name = '{index_name}'
            AND object_id = OBJECT_ID('{self._metadata_table_name}'))
            CREATE INDEX {index_name}
            ON {self._metadata_table_name} (table_name, configuration_hash)
            """
        else:
            return None

    def save_tunings(self, benchmark_tunings: BenchmarkTunings) -> bool:
        if not isinstance(benchmark_tunings, BenchmarkTunings):
            return False
        return self.save_unified_tunings(self._as_unified_tunings(benchmark_tunings))

    def _save_column_tunings(self, benchmark_tunings: BenchmarkTunings, config_hash: str) -> str:
        platform = self._platform_key()
        created_at = datetime.now()
        records = [
            TuningMetadata(table_name, tuning_type.value, column.name, column.order, config_hash, created_at, platform)
            for table_name, table_tuning in benchmark_tunings.table_tunings.items()
            for tuning_type in TuningType
            for column in table_tuning.get_columns_by_type(tuning_type) or ()
        ]
        if records:
            self._batch_insert_records(records)
            self.logger.info(f"Saved {len(records)} tuning metadata records")
        return self._hash_section(
            {"columns": sorted((r.table_name, r.tuning_type, r.column_name, r.column_order) for r in records)}
        )

    def _as_benchmark_tunings(
        self, unified_config: UnifiedTuningConfiguration, benchmark_name: str = "unified"
    ) -> BenchmarkTunings:
        return BenchmarkTunings(
            benchmark_name=benchmark_name,
            enable_primary_keys=unified_config.primary_keys.enabled,
            enable_foreign_keys=unified_config.foreign_keys.enabled,
            table_tunings=unified_config.table_tunings.copy(),
        )

    def _as_unified_tunings(self, benchmark_tunings: BenchmarkTunings) -> UnifiedTuningConfiguration:
        unified = UnifiedTuningConfiguration()
        unified.primary_keys.enabled = benchmark_tunings.enable_primary_keys
        unified.foreign_keys.enabled = benchmark_tunings.enable_foreign_keys
        unified.table_tunings.update(benchmark_tunings.table_tunings)
        return unified

    def save_unified_tunings(self, unified_config: UnifiedTuningConfiguration) -> bool:
        try:
            if not isinstance(unified_config, UnifiedTuningConfiguration):
                raise TypeError("Expected UnifiedTuningConfiguration")
            if not self.create_metadata_table():
                return False

            attempt, self.pending_generation = self.pending_generation, None
            standalone = attempt is None
            if attempt is None:
                attempt = self._begin_tuned_generation()
            if not self._owns_tuning_attempt(attempt, before_load=standalone):
                return False
            columns_hash = self._save_column_tunings(self._as_benchmark_tunings(unified_config), f"g:{attempt[0]}")
            return self._save_section_markers(unified_config, attempt, columns_hash)
        except Exception as e:
            self.logger.error(f"Failed to save unified tunings: {e}")
            return False

    def load_unified_tunings(self) -> Optional[UnifiedTuningConfiguration]:
        try:
            benchmark_tunings = self.load_tunings()
            if benchmark_tunings is None:
                return None
            return self._as_unified_tunings(benchmark_tunings)
        except Exception as e:
            self.logger.error(f"Failed to load unified tunings: {e}")
            return None

    def validate_unified_tunings(self, unified_config: UnifiedTuningConfiguration) -> MetadataValidationResult:
        try:
            if not isinstance(unified_config, UnifiedTuningConfiguration):
                raise TypeError("Expected UnifiedTuningConfiguration")
            expected = self._as_benchmark_tunings(unified_config)
            snapshot = self._load_snapshot(expected.benchmark_name)
            result = self._validate_loaded_tunings(expected, snapshot.tunings if snapshot else None)
            if snapshot:
                self._compare_section_hashes(unified_config, result, snapshot.sections)
                if result.is_valid and not self._saved_settings_cover_this_benchmark(unified_config, snapshot.settings):
                    result.add_error(
                        "The saved tuning settings do not cover this benchmark's tables; database reuse is unsafe"
                    )
                result.completion_unproven = not snapshot.completion_recorded and any(
                    table.partitioning or table.clustering or table.distribution or table.sorting
                    for table in unified_config.table_tunings.values()
                )
            return result
        except Exception as e:
            result = MetadataValidationResult(is_valid=False)
            result.add_error(f"Validation failed with error: {e}")
            if not isinstance(e, TuningRecordIntegrityError):
                result.check_error = str(e) or type(e).__name__
            return result

    def _format_literal(self, value: Any) -> str:
        if value is None:
            return "NULL"
        if isinstance(value, bool):
            return "TRUE" if value else "FALSE"
        if isinstance(value, (int, float)):
            return str(value)
        if isinstance(value, datetime):
            if value.tzinfo is not None:
                value = value.astimezone(timezone.utc).replace(tzinfo=None)
            return f"'{value.strftime('%Y-%m-%d %H:%M:%S')}'"
        return "'" + str(value).replace("'", "''") + "'"

    def _batch_insert_records(self, records: list[TuningMetadata]) -> None:
        if not records:
            return

        with self._managed_connection() as conn:
            if not hasattr(conn, "cursor"):
                dialect = getattr(self.platform_adapter, "get_target_dialect", None)
                spark = is_spark_session(conn) or (callable(dialect) and dialect() == "spark")
                timestamp = "TIMESTAMP " if spark else ""
                rows = ", ".join(
                    f"({self._format_literal(record.table_name)}, {self._format_literal(record.tuning_type)}, "
                    f"{self._format_literal(record.column_name)}, {self._format_literal(record.column_order)}, "
                    f"{self._format_literal(record.configuration_hash)}, "
                    f"{timestamp}{self._format_literal(record.created_at)}, {self._format_literal(record.platform)})"
                    for record in records
                )
                insert_sql = f"""
        INSERT INTO {self._metadata_table_name}
        (table_name, tuning_type, column_name, column_order,
         configuration_hash, created_at, platform)
        VALUES {rows}
        """
                self._execute_sql(conn, insert_sql)
                return
            mark = _insert_value_mark(conn)
            insert_sql = f"""
        INSERT INTO {self._metadata_table_name}
        (table_name, tuning_type, column_name, column_order,
         configuration_hash, created_at, platform)
        VALUES ({", ".join([mark] * 7)})
        """

            param_lists = []
            for record in records:
                param_lists.append(
                    [
                        record.table_name,
                        record.tuning_type,
                        record.column_name,
                        record.column_order,
                        record.configuration_hash,
                        record.created_at,
                        record.platform,
                    ]
                )

            with _statement_cursor(conn) as cursor:
                for params in param_lists:
                    res = cursor.execute(insert_sql, params)
                    target = res if res is not None else cursor
                    if (err := failed_platform_error(target)) is not None:
                        raise RuntimeError(f"Failed to insert tuning metadata: {err}")
            conn.commit()

    def _required_sections(self, version: int) -> set[str]:
        sections = {
            self._TUNING_TYPE_SCHEMA_VERSION,
            self._TUNING_TYPE_CONSTRAINTS_HASH,
            self._TUNING_TYPE_PLATFORM_OPT_HASH,
        }
        if version >= 3:
            sections.add(self._TUNING_TYPE_TABLE_ATTRIBUTES_HASH)
        return sections

    def _require_recorded_scopes(
        self, tables: dict[int, set[str]], writers: dict[int, set[str]], snapshots: set[int]
    ) -> None:
        if tables.keys() != writers.keys() or not snapshots.issubset(tables):
            raise TuningRecordIntegrityError(
                "Missing table or writer records for a tuned generation; database reuse is unsafe"
            )
        for generation, names in tables.items():
            if writers[generation] != {self._hash_section({"tables": sorted(names)})}:
                raise TuningRecordIntegrityError("Incomplete tuning table membership; database reuse is unsafe")

    def _require_completed_members(self, members: dict[str, list[str]], settings: str) -> None:
        for values in members.values():
            if len(values) != 2 or (
                values != [self._RETIRED_VALUE, self._RETIRED_VALUE]
                and (self._TUNED_RUN_VALUE not in values or settings not in values)
            ):
                raise TuningRecordIntegrityError("Incomplete tuning generation; database reuse is unsafe")

    def _check_snapshot_evidence(self, rows: list[tuple], generation: int, settings: str = "") -> dict[str, str]:
        tables: dict[int, set[str]] = {}
        members: dict[str, list[str]] = {}
        writers: dict[int, set[str]] = {}
        snapshots = set()
        legacy = {}
        legacy_scope = False
        sections = {}
        section_writers = set()
        writer = None
        for table, kind, name, order, value, *_ in rows:
            if table != self._SECTION_MARKER_TABLE:
                if value.startswith("g:"):
                    snapshots.add(int(value[2:]))
            elif kind == self._TUNING_TYPE_TUNED_TABLE:
                if order > 0:
                    tables.setdefault(order, set()).add(name)
                    if order == generation:
                        members.setdefault(name, []).append(value)
                else:
                    legacy_scope = True
            elif kind == self._TUNING_TYPE_RUN_KIND and order > 0:
                writers.setdefault(order, set()).add(value)
                if order == generation:
                    if writer is not None:
                        raise TuningRecordIntegrityError("Ambiguous tuning generation; database reuse is unsafe")
                    writer = name
            elif order < 0:
                snapshots.add(-order)
                if order == -generation:
                    if kind in sections:
                        raise TuningRecordIntegrityError("Ambiguous tuning generation; database reuse is unsafe")
                    sections[kind] = value
                    if kind in (self._TUNING_TYPE_SCHEMA_VERSION, self._TUNING_TYPE_COLUMNS_HASH):
                        section_writers.add(name)
            elif not generation:
                if kind in legacy:
                    raise TuningRecordIntegrityError("Ambiguous legacy tuning metadata; database reuse is unsafe")
                legacy[kind] = value
        self._require_recorded_scopes(tables, writers, snapshots)
        self._require_completed_members(members, settings)
        if not generation:
            if legacy or legacy_scope:
                self._check_legacy_sections(legacy, legacy_scope)
            return legacy
        self._check_numbered_sections(rows, writer, section_writers, sections)
        return sections

    def _check_numbered_sections(
        self, rows: list[tuple], writer: str | None, section_writers: set[str], sections: dict[str, str]
    ) -> None:
        required = self._required_sections(self._METADATA_SCHEMA_VERSION) | {self._TUNING_TYPE_COLUMNS_HASH}
        if writer is None or section_writers != {writer} or not required.issubset(sections):
            raise TuningRecordIntegrityError("Incomplete tuning generation; database reuse is unsafe")
        if writer.partition(":")[2] != self._legacy_boundary(rows):
            raise TuningRecordIntegrityError(
                "Legacy tuning records changed since the load started; database reuse is unsafe"
            )

    def _check_legacy_sections(self, markers: dict[str, str], scoped: bool) -> None:
        version = int(markers.get(self._TUNING_TYPE_SCHEMA_VERSION, "1"))
        required = self._required_sections(version)
        if scoped:
            required.add(self._TUNING_TYPE_RUN_KIND)
        if version > self._METADATA_SCHEMA_VERSION or not required.issubset(markers):
            raise TuningRecordIntegrityError("Incomplete tuning metadata section markers; database reuse is unsafe")

    def _require_legacy_ownership(self, rows: list[tuple], scope: set[str], states: dict[str, tuple[int, str]]) -> None:
        names: set[str] = set()
        columns: set[str] = set()
        fingerprints: set[str] = set()
        has_legacy = False
        for table, kind, name, order, value, *_ in rows:
            if table != self._SECTION_MARKER_TABLE:
                if not value.startswith("g:"):
                    columns.add(table.lower())
                continue
            if order < 0 or (order > 0 and kind in (self._TUNING_TYPE_RUN_KIND, self._TUNING_TYPE_TUNED_TABLE)):
                continue
            has_legacy = True
            if kind == self._TUNING_TYPE_TUNED_TABLE:
                incomplete = value in (self._TUNED_RUN_VALUE, self._RETIRED_VALUE)
                if name in names or name == self._UNSCOPED_TUNED_RUN or incomplete:
                    raise TuningRecordIntegrityError("Ambiguous legacy tunings; database reuse is unsafe")
                names.add(name)
                fingerprints.add(value)
        if not has_legacy and not columns:
            return
        if not columns.issubset(names) or len(fingerprints) != 1:
            raise TuningRecordIntegrityError(
                "Cannot establish table ownership for legacy tunings; database reuse is unsafe"
            )
        self._require_retirement_boundary(rows, scope, states)

    def _require_retirement_boundary(
        self, rows: list[tuple], scope: set[str], states: dict[str, tuple[int, str]]
    ) -> None:
        boundary = self._legacy_boundary(rows)
        writers: dict[int, list[str]] = {}
        for table, kind, writer, generation, *_ in rows:
            if table == self._SECTION_MARKER_TABLE and kind == self._TUNING_TYPE_RUN_KIND and generation > 0:
                writers.setdefault(generation, []).append(writer.partition(":")[2])
        retired = {
            name
            for name, (generation, value) in states.items()
            if value == self._RETIRED_VALUE and writers.get(generation) == [boundary]
        }
        if not scope or not scope.issubset(retired):
            raise TuningRecordIntegrityError(
                "No recorded reset of legacy tunings for this scope; database reuse is unsafe"
            )

    def _snapshot_records(self) -> list[tuple]:
        query_sql = f"""
        SELECT table_name, tuning_type, column_name, column_order,
               configuration_hash, created_at, platform
        FROM {self._metadata_table_name}
        WHERE table_name <> '{self._REFRESH_STATE_TABLE}'
        ORDER BY table_name, tuning_type, column_order
        """
        with self._managed_connection() as conn:
            return self._fetch_all(
                conn,
                query_sql,
                (
                    "table_name",
                    "tuning_type",
                    "column_name",
                    "column_order",
                    "configuration_hash",
                    "created_at",
                    "platform",
                ),
            )

    def _snapshot_states(self, rows: list[tuple]) -> dict[str, tuple[int, str]]:
        return self._latest_tuned_states(
            (row[2], row[3], row[4])
            for row in rows
            if row[0] == self._SECTION_MARKER_TABLE and row[1] == self._TUNING_TYPE_TUNED_TABLE
        )

    def load_tunings(self, benchmark_name: Optional[str] = None) -> Optional[BenchmarkTunings]:
        snapshot = self._load_snapshot(benchmark_name)
        return snapshot.tunings if snapshot else None

    def _load_snapshot(self, benchmark_name: str | None) -> _TuningSnapshot | None:
        try:
            self.last_load_error = None
            self.last_load_records_invalid = False
            if not self._table_exists_check():
                return None

            results = self._snapshot_records()
            if not results:
                return None

            states = self._snapshot_states(results)
            active = self._active_states(states)
            generation, settings = self._applicable_tuned_state(active)
            sections = self._check_snapshot_evidence(results, generation, settings)
            scope = self._benchmark_tables()
            disjoint = scope and self._UNSCOPED_TUNED_RUN not in active and scope.isdisjoint(active)
            if states and (not active or disjoint):
                self._require_legacy_ownership(results, scope, states)
                return None
            if active and settings in (self._TUNED_RUN_VALUE, self._RETIRED_VALUE):
                raise TuningRecordIntegrityError("Incomplete tuning generation; database reuse is unsafe")
            if generation:
                tag = f"g:{generation}"
                results = [row for row in results if row[4] == tag]
                columns_hash = self._hash_section({"columns": sorted(row[:4] for row in results)})
                if sections[self._TUNING_TYPE_COLUMNS_HASH] != columns_hash:
                    raise TuningRecordIntegrityError(
                        "Incomplete or changed tuning column records; database reuse is unsafe"
                    )
            else:
                results = [row for row in results if not row[4].startswith("g:")]
            tunings = self._rebuild_tunings_from_records(results, benchmark_name or "loaded")
            return _TuningSnapshot(tunings, sections, settings if states else None, bool(generation))

        except Exception as e:
            self.last_load_error = str(e) or type(e).__name__
            self.last_load_records_invalid = isinstance(e, TuningRecordIntegrityError)
            self.logger.error(f"Failed to load tunings: {self.last_load_error}")
            return None

    def _table_exists_check(self) -> bool:
        if self._table_exists is not None:
            return self._table_exists

        try:
            with self._managed_connection() as conn:
                if self._platform_key() in _POSTGRES_CATALOG_PLATFORMS:
                    name = self._format_literal(self._metadata_table_name)
                    row = self._fetch_one(
                        conn,
                        "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_class "
                        f"WHERE relname = {name} AND pg_catalog.pg_table_is_visible(oid))",
                    )
                    self._table_exists = bool(_first_column(row))
                else:
                    query_sql = self._first_row_query(f"SELECT COUNT(*) FROM {self._metadata_table_name}")
                    self._fetch_one(conn, query_sql)
                    self._table_exists = True
                return self._table_exists
        except Exception as exc:
            if self._is_missing_metadata_table_error(exc):
                if getattr(self.platform_adapter, "_tuning_inventory_in_current_schema", False) is True:
                    try:
                        with self._managed_connection() as conn:
                            absent = self._metadata_table_name not in self._legacy_tuning_inventory(conn)
                    except Exception as inventory_error:
                        self.last_load_error = str(inventory_error) or type(inventory_error).__name__
                        return False
                    if not absent:
                        self.last_load_error = str(exc) or type(exc).__name__
                        return False
                self._table_exists = False
            else:
                self.last_load_error = str(exc) or type(exc).__name__
            return False

    def _rebuild_tunings_from_records(self, records: list[tuple], benchmark_name: str) -> BenchmarkTunings:
        benchmark_tunings = BenchmarkTunings(benchmark_name=benchmark_name)

        tables = {}
        for record in records:
            (
                table_name,
                tuning_type,
                column_name,
                column_order,
                config_hash,
                created_at,
                platform,
            ) = record

            if table_name == self._SECTION_MARKER_TABLE:
                continue
            if tuning_type not in _COLUMN_TUNING_TYPE_VALUES:
                continue

            if table_name not in tables:
                tables[table_name] = {
                    TuningType.PARTITIONING.value: [],
                    TuningType.CLUSTERING.value: [],
                    TuningType.DISTRIBUTION.value: [],
                    TuningType.SORTING.value: [],
                }

            tables[table_name][tuning_type].append(
                TuningColumn(
                    name=column_name,
                    type="UNKNOWN",
                    order=column_order,
                )
            )

        for table_name, tuning_columns in tables.items():
            table_tuning = TableTuning(
                table_name=table_name,
                partitioning=tuning_columns[TuningType.PARTITIONING.value] or None,
                clustering=tuning_columns[TuningType.CLUSTERING.value] or None,
                distribution=tuning_columns[TuningType.DISTRIBUTION.value] or None,
                sorting=tuning_columns[TuningType.SORTING.value] or None,
            )

            if table_tuning.has_any_tuning():
                benchmark_tunings.add_table_tuning(table_tuning)

        return benchmark_tunings

    def validate_tunings(self, expected_tunings: BenchmarkTunings) -> MetadataValidationResult:
        return self._validate_loaded_tunings(expected_tunings, self.load_tunings(expected_tunings.benchmark_name))

    def _validate_loaded_tunings(
        self, expected_tunings: BenchmarkTunings, existing_tunings: BenchmarkTunings | None
    ) -> MetadataValidationResult:
        result = MetadataValidationResult()

        try:
            if existing_tunings is None:
                if self.last_load_error:
                    result.add_error(f"Failed to load tuning metadata: {self.last_load_error}")
                    if not self.last_load_records_invalid:
                        result.check_error = self.last_load_error
                else:
                    result.add_error(NO_TUNING_METADATA_ERROR)
                return result

            self._compare_tuning_configurations(expected_tunings, existing_tunings, result)

            if result.is_valid:
                self.logger.info("Tuning configuration validation passed")
            else:
                self.logger.warning(f"Tuning validation failed with {len(result.errors)} errors")

            return result

        except Exception as e:
            result.add_error(f"Validation failed with error: {e}")
            return result

    def _compare_tuning_configurations(
        self,
        expected: BenchmarkTunings,
        existing: BenchmarkTunings,
        result: MetadataValidationResult,
    ) -> None:
        expected_hash = expected.get_configuration_hash()
        existing_hash = existing.get_configuration_hash()

        if expected_hash == existing_hash:
            return

        expected_tables = _column_tuned_table_names(expected)
        existing_tables = _column_tuned_table_names(existing)

        result.missing_tables = expected_tables - existing_tables
        result.extra_tables = existing_tables - expected_tables

        for table_name in result.missing_tables:
            result.add_error(f"Expected tuning for table '{table_name}' not found in database")

        for table_name in result.extra_tables:
            result.add_error(f"Unexpected tuning found for table '{table_name}' in database")

        common_tables = expected_tables & existing_tables
        for table_name in common_tables:
            self._compare_table_tunings(
                expected.get_table_tuning(table_name),
                existing.get_table_tuning(table_name),
                result,
            )

    def _compare_table_tunings(
        self,
        expected: Optional[TableTuning],
        existing: Optional[TableTuning],
        result: MetadataValidationResult,
    ) -> None:
        if not expected or not existing:
            return

        table_name = expected.table_name

        for tuning_type in TuningType:
            expected_columns = expected.get_columns_by_type(tuning_type)
            existing_columns = existing.get_columns_by_type(tuning_type)

            expected_spec = sorted([(col.name, col.order) for col in expected_columns])
            existing_spec = sorted([(col.name, col.order) for col in existing_columns])

            if expected_spec != existing_spec:
                result.configuration_mismatches[f"{table_name}.{tuning_type.value}"] = (
                    f"Expected: {expected_spec}, Found: {existing_spec}"
                )
                result.add_error(
                    f"Table '{table_name}' {tuning_type.value} tuning mismatch: "
                    f"expected {expected_spec}, found {existing_spec}"
                )

    def _has_unattributed_tunings(self) -> bool:
        sql = (
            f"SELECT COUNT(*) FROM {self._metadata_table_name} WHERE table_name <> '{self._REFRESH_STATE_TABLE}' "
            f"AND ((table_name <> '{self._SECTION_MARKER_TABLE}' AND configuration_hash NOT LIKE 'g:%') "
            f"OR (table_name = '{self._SECTION_MARKER_TABLE}' AND column_order >= 0 "
            f"AND (column_order = 0 OR tuning_type NOT IN "
            f"('{self._TUNING_TYPE_RUN_KIND}', '{self._TUNING_TYPE_TUNED_TABLE}'))))"
        )
        with self._managed_connection() as conn:
            row = self._fetch_one(conn, sql)
        return row is None or int(row[0]) != 0

    def clear_tunings(self, benchmark_name: Optional[str] = None) -> bool:
        try:
            self.last_load_error = None
            if not self._table_exists_check():
                return self.last_load_error is None

            delete_sql = f"DELETE FROM {self._metadata_table_name} WHERE table_name <> '{self._REFRESH_STATE_TABLE}'"
            tables = self._benchmark_tables()
            truncate = self._platform_key() in _TRUNCATE_ONLY_PLATFORMS
            if tables:
                if self._has_unattributed_tunings():
                    self.logger.error("Cannot clear tuning records without table ownership")
                    return False
                self._check_snapshot_evidence(self._snapshot_records(), 0)
                retained = self._tuned_table_states().keys() - tables
                if retained and (truncate or self._UNSCOPED_TUNED_RUN in retained):
                    self.logger.error("Cannot clear tuning records shared with another benchmark")
                    return False
                if retained:
                    names = ", ".join(self._format_literal(table) for table in sorted(tables))
                    delete_sql = self._retire_tables_sql(self._metadata_table_name, names)
            with self._managed_connection() as conn:
                if truncate:
                    if self._refreshed_tables() or self._load_layout_records():
                        self.logger.error("Cannot truncate a table containing refresh or layout records")
                        return False
                    delete_sql = f"TRUNCATE TABLE {self._metadata_table_name}"
                self._execute_sql(conn, delete_sql)

            self.logger.info("Cleared tuning metadata")
            return True

        except Exception as e:
            self.logger.error(f"Failed to clear tunings: {e}")
            return False

    def get_metadata_summary(self) -> dict[str, Any]:
        try:
            if not self._table_exists_check():
                return {"table_exists": False}

            summary_sql = f"""
            SELECT
                COUNT(*) as total_records,
                COUNT(DISTINCT table_name) as unique_tables,
                COUNT(DISTINCT tuning_type) as unique_tuning_types,
                COUNT(DISTINCT platform) as unique_platforms,
                MIN(created_at) as oldest_record,
                MAX(created_at) as newest_record
            FROM {self._metadata_table_name}
            WHERE table_name != '{self._SECTION_MARKER_TABLE}'
            """

            with self._managed_connection() as conn:
                result = self._fetch_one(
                    conn,
                    summary_sql,
                    (
                        "total_records",
                        "unique_tables",
                        "unique_tuning_types",
                        "unique_platforms",
                        "oldest_record",
                        "newest_record",
                    ),
                )
            if result:
                return {
                    "table_exists": True,
                    "total_records": result[0],
                    "unique_tables": result[1],
                    "unique_tuning_types": result[2],
                    "unique_platforms": result[3],
                    "oldest_record": result[4],
                    "newest_record": result[5],
                }

            return {"table_exists": True, "no_data": True}

        except Exception as e:
            return {"table_exists": False, "error": str(e)}

    def _uses_raw_cursor(self, connection) -> bool:
        return self._platform_key() in _TSQL_PLATFORMS and hasattr(connection, "cursor")

    def _execute_sql(self, connection, sql: str, params: Optional[list] = None) -> Any:
        if hasattr(self.platform_adapter, "execute_query") and not self._uses_raw_cursor(connection):
            if not hasattr(connection, "cursor"):
                sql = self._qualify_metadata_read_sql(sql)
            result = self.platform_adapter.execute_query(connection, sql, "metadata")
            if (err := failed_platform_error(result)) is not None:
                raise RuntimeError(f"Tuning metadata execution failed: {err}")
            return result.get("result", result.get("results"))
        with _statement_cursor(connection) as cursor:
            if params:
                cursor.execute(sql, params)
            else:
                cursor.execute(sql)

            if (err := failed_platform_error(cursor)) is not None:
                raise RuntimeError(f"Tuning metadata execution failed: {err}")

            try:
                return cursor.fetchall()
            except Exception:
                return None

    def _qualify_metadata_read_sql(self, sql: str) -> str:
        qualify = getattr(self.platform_adapter, "_qualify_table_names", None)
        if callable(qualify):
            return qualify(sql)
        return sql

    def _fetch_all(self, connection, sql: str, columns: tuple[str, ...] = ()) -> list[tuple]:
        execute = self._execute_sql if callable(getattr(self.platform_adapter, "execute_query", None)) else None
        return read_rows(
            self.platform_adapter, connection, sql, self._qualify_metadata_read_sql, columns=columns, execute=execute
        )

    def _fetch_one(self, connection, sql: str, columns: tuple[str, ...] = ()) -> Optional[tuple]:
        if hasattr(connection, "cursor"):
            with _statement_cursor(connection, sql) as cursor:
                return cursor.fetchone()
        return next(iter(self._fetch_all(connection, sql, columns)), None)
