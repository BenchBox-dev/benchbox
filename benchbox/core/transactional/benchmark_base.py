from __future__ import annotations

import hashlib
import math
import re
import sqlite3
from abc import abstractmethod
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any, Generic, Optional, TypeVar, Union

from benchbox.base import BaseBenchmark, GeneratorOutputDirMixin
from benchbox.core.connection import DatabaseConnection
from benchbox.core.operations import OperationExecutor
from benchbox.core.primitives_benchmark_utils import (
    failed_platform_error,
    fetch_count_probe,
    probe_table,
    quote_identifier_for_dialect,
    table_exists,
)
from benchbox.core.transactional.operations_registry_base import OperationsRegistryBase
from benchbox.core.transactional.questdb_sql import questdb_cleanup_statements, rewrite_questdb_operation_sql
from benchbox.core.transactional.staging_types import staging_table_suffix
from benchbox.sql_compat.local_exemptions import compat_local
from benchbox.utils.datagen_backend import DatagenBackendError
from benchbox.utils.dialect_utils import translate_sql_query
from benchbox.utils.part_publication import publication_lock

SCRIPT_SOURCE_DIALECT = "duckdb"
ResultT = TypeVar("ResultT")
_SQL_ROLLBACK_AFTER_ERROR_DIALECTS = frozenset({"databricks"})
_NO_TRUNCATE_DIALECTS = frozenset({"sqlite"})
_STARROCKS_BETWEEN_RE = re.compile(r"(?P<column>\w+)\s+BETWEEN\s+(?P<lo>\S+)\s+AND\s+(?P<hi>\S+)", re.IGNORECASE)
_STARROCKS_UNCONDITIONAL_DELETE_RE = re.compile(r"^\s*DELETE\s+FROM\s+\S+\s*$", re.IGNORECASE)


def _starrocks_cleanup_statement(statement: str) -> str:
    if not statement.lstrip().upper().startswith("DELETE"):
        return statement
    if _STARROCKS_UNCONDITIONAL_DELETE_RE.match(statement):
        return f"{statement.strip()} WHERE 1 = 1"
    return _STARROCKS_BETWEEN_RE.sub(r"\g<column> >= \g<lo> AND \g<column> <= \g<hi>", statement)


def _sql_escape(value: Any) -> str:
    return str(value).replace("'", "''")


class TransactionalBenchmarkBase(GeneratorOutputDirMixin, BaseBenchmark, OperationExecutor, Generic[ResultT]):
    _benchmark_label: str
    _staging_tables: dict[str, Any]

    operations_manager: OperationsRegistryBase[Any]
    data_generator: Any
    tables: dict[str, Path]
    _setup_dialect: str = "standard"
    _SCRIPT_TARGET_DIALECTS: Mapping[str, str] = MappingProxyType(
        {
            "bigquery": "bigquery",
            "doris": "doris",
            "postgres": "postgres",
            "postgresql": "postgres",
            "questdb": "questdb",
            "singlestore": "singlestore",
            "snowflake": "snowflake",
            "starrocks": "starrocks",
        }
    )

    @abstractmethod
    def setup(
        self,
        connection: DatabaseConnection,
        force: bool = False,
        dialect: str = "standard",
    ) -> dict[str, Any]:
        pass

    @abstractmethod
    def is_setup(self, connection: DatabaseConnection) -> bool:
        pass

    DATA_SOURCE_BENCHMARK = "tpch"
    AUXILIARY_DATA_FOLDER = True

    def generate_data(self, tables: Optional[list[str]] = None) -> list[Union[str, Path]]:
        self.log_verbose(f"Generating {self._benchmark_label} data at scale factor {self.scale_factor}...")
        self.tables = self.data_generator.generate()
        self.log_verbose(f"Base TPC-H data available: {len(self.tables)} tables")
        return list(self.tables.values())

    def ensure_auxiliary_data_files(self) -> None:
        self.data_generator.ensure_bulk_load_files()

    def _skipped_operation(self, result: Callable[..., ResultT], operation_id: str, reason: str) -> ResultT:
        self.log_verbose(f"Skipping operation {operation_id}: {reason}")
        return result(
            operation_id=operation_id,
            success=True,
            write_duration_ms=0.0,
            rows_affected=0,
            validation_duration_ms=0.0,
            validation_passed=True,
            validation_results=[],
            cleanup_duration_ms=0.0,
            cleanup_success=True,
            status="SKIPPED",
            skip_reason=reason,
        )

    def _bulk_file_skip_reason(self, operation: Any, bulk_inputs: ExitStack | None) -> str | None:
        dependencies = getattr(operation, "file_dependencies", None)
        if not dependencies:
            return None

        try:
            directory = self.data_generator.files_dir.resolve()
            unverified = dependencies
            if directory.is_dir():
                if bulk_inputs is not None:
                    bulk_inputs.enter_context(publication_lock(directory, wait=True))
                unverified = self.data_generator.unverified_bulk_load_dependencies(dependencies)
        except (DatagenBackendError, OSError) as exc:
            return f"Operation '{operation.id}' is skipped because bulk-load files could not be verified: {exc}"

        if unverified:
            return (
                f"Operation '{operation.id}' is skipped because required bulk-load files are missing or unverified: "
                f"{', '.join(unverified)}"
            )
        return None

    def get_all_operations(self) -> dict[str, Any]:
        return self.operations_manager.get_all_operations()

    def get_operation_categories(self) -> list[str]:
        return self.operations_manager.get_operation_categories()

    def get_operation(self, operation_id: str) -> Any:
        return self.operations_manager.get_operation(operation_id)

    def get_operations_by_category(self, category: str) -> dict[str, Any]:
        return self.operations_manager.get_operations_by_category(category)

    def get_benchmark_info(self) -> dict[str, Any]:
        return {
            "name": self._name,
            "version": self._version,
            "description": self._description,
            "scale_factor": self.scale_factor,
            "total_operations": self.operations_manager.get_operation_count(),
            "categories": self.get_operation_categories(),
            "tables": list(self._staging_tables.keys()),
            "data_source": "tpch",
        }

    def get_query(self, query_id: Union[int, str], **kwargs: Any) -> str:
        operation = self.operations_manager.get_operation(str(query_id))
        return operation.write_sql

    def get_queries(self, dialect: Optional[str] = None) -> dict[str, str]:
        operations = self.operations_manager.get_all_operations()
        return {op_id: op.write_sql for op_id, op in operations.items()}

    def get_queries_by_category(self, category: str) -> dict[str, str]:
        operations = self.operations_manager.get_operations_by_category(category)
        return {op_id: op.write_sql for op_id, op in operations.items()}

    def _prepare_operation(
        self,
        operation_id: str,
        connection: DatabaseConnection,
        **kwargs: Any,
    ) -> tuple[Any, Optional[str], Optional[str], Optional[str]]:
        if not connection:
            raise ValueError("Connection is None")
        if not hasattr(connection, "execute"):
            raise ValueError(f"Invalid connection type: {type(connection).__name__}")

        platform_key: Optional[str] = kwargs.get("platform_key")
        fallback_key: Optional[str] = kwargs.get("platform_fallback_key")
        sql_override: Optional[str] = kwargs.get("sql_override")

        operation = self.operations_manager.get_operation(operation_id)

        if platform_key:
            self._setup_dialect = platform_key
        if operation.requires_setup and not self.is_setup(connection):
            self.log_verbose("Staging tables not initialized - running setup() automatically...")
            try:
                self.setup(connection, force=False, dialect=platform_key or "standard")
                self.log_verbose("Setup completed successfully")
            except Exception as e:
                self._rollback_connection_after_error(connection)
                raise RuntimeError(f"Failed to initialize staging tables before executing '{operation_id}': {e}") from e

        if (platform_key or "").lower() == "sqlite":
            connection.commit()

        return operation, platform_key, fallback_key, sql_override

    @staticmethod
    def _lookup_platform_override(
        overrides: dict[str, Any] | None,
        platform_key: str | None,
        fallback_key: str | None = None,
    ) -> tuple[bool, Any]:
        if overrides:
            if platform_key and platform_key in overrides:
                return True, overrides[platform_key]
            if fallback_key and fallback_key in overrides:
                return True, overrides[fallback_key]
        return False, None

    def _translate_transactional_script(self, sql: str, platform_key: str | None) -> str:
        target = self._SCRIPT_TARGET_DIALECTS.get((platform_key or "").lower())
        if target is None:
            return sql
        translated = translate_sql_query(
            sql,
            target,
            source_dialect=SCRIPT_SOURCE_DIALECT,
            identify=False,
            rewrites=[("lower_series_selects", {"dialect": target})],
        )
        if sql.rstrip().endswith(";") and not translated.rstrip().endswith(";"):
            translated += ";"
        return translated

    def _rewrite_transactional_sql_for_platform(self, sql: str, platform_key: str | None) -> str:
        if (platform_key or "").lower() == "questdb":
            return rewrite_questdb_operation_sql(sql)
        return sql

    def _execute_cleanup_sql(self, connection: DatabaseConnection, cleanup_sql: str, platform_key: str | None) -> None:
        if (platform_key or "").lower() == "questdb":
            statements = questdb_cleanup_statements(rewrite_questdb_operation_sql(cleanup_sql))
        elif (platform_key or "").lower() == "starrocks":
            statements = [
                _starrocks_cleanup_statement(statement) for statement in cleanup_sql.split(";") if statement.strip()
            ]
        else:
            statements = [cleanup_sql]
        for statement in statements:
            cleanup_res = connection.execute(statement)
            if (cleanup_err := failed_platform_error(cleanup_res)) is not None:
                raise RuntimeError(cleanup_err)

    def _rollback_connection_after_error(self, connection: DatabaseConnection) -> None:
        try:
            if hasattr(connection, "rollback"):
                connection.rollback()
        except Exception as exc:
            self.log_verbose(f"Warning: rollback after operation error failed: {exc}")
        if (getattr(self, "_setup_dialect", None) or "").lower() in _SQL_ROLLBACK_AFTER_ERROR_DIALECTS:
            try:
                connection.execute("ROLLBACK")
            except Exception as exc:
                self.log_verbose(f"SQL ROLLBACK after operation error was not needed or failed: {exc}")

    _STAGING_MANIFEST_TABLE = "benchbox_staging_manifest_v3"
    _STAGING_TABLE_NAMES: tuple[str, ...] = ()
    _PRIOR_STAGING_TABLE_NAMES: tuple[tuple[str, ...], ...] = ()

    _LEGACY_STAGING_MANIFEST_TABLES: tuple[str, ...] = (
        "benchbox_staging_manifest_v2",
        "benchbox_staging_manifest",
    )

    def _quote_identifier(self, identifier: str) -> str:
        return quote_identifier_for_dialect(identifier, getattr(self, "_setup_dialect", "standard"))

    def _table_exists(self, connection: DatabaseConnection, table_name: str) -> bool:
        return table_exists(connection, table_name, self.log_verbose, getattr(self, "_setup_dialect", None))

    def _require_source_tables(self, connection: DatabaseConnection, tables: list[str], dialect: str) -> None:
        for table in tables:
            try:
                source = self._quote_identifier(table) if dialect.lower() == "bigquery" else table
                probe = connection.execute(f"SELECT 1 FROM {source} LIMIT 1")
                if (err := failed_platform_error(probe)) is not None:
                    raise RuntimeError(f"Source table check failed: {err}")
                if fetchone := getattr(probe, "fetchone", None):
                    fetchone()
            except Exception as e:
                raise RuntimeError(
                    f"Required TPC-H table '{table}' not found. "
                    f"Please load TPC-H data first using generate_data() and loading the files. "
                    f"Error: {e}"
                ) from e

    def _staging_table_present(self, connection: DatabaseConnection, table_name: str) -> bool:
        try:
            return probe_table(connection, table_name, getattr(self, "_setup_dialect", None))
        except Exception as e:
            raise RuntimeError(
                f"refusing to replace table {table_name}: BenchBox could not check whether it exists ({e}). "
                "Nothing was changed. Fix the problem and run again."
            ) from e

    def _present_staging_tables(self, connection: DatabaseConnection) -> list[str]:
        return [name for name in self._STAGING_TABLE_NAMES if self._staging_table_present(connection, name)]

    def _legacy_manifest_rows(self, connection: DatabaseConnection, manifest: str) -> tuple[int, int]:
        if not self._table_exists(connection, manifest):
            return 0, 0
        benchmark_id, _scale, _spec = self._staging_provenance_key()
        quoted_table = self._quote_identifier(manifest)
        try:
            row = self._newest_manifest_row(connection, manifest)
            if not row or row[0] in {"unfinished", "released"}:
                return 0, 0
            own = fetch_count_probe(
                connection, f"SELECT COUNT(*) FROM {quoted_table} WHERE benchmark = '{_sql_escape(benchmark_id)}'"
            )
            total = fetch_count_probe(connection, f"SELECT COUNT(*) FROM {quoted_table}")
        except Exception as e:
            self.log_verbose(f"Staging manifest {manifest} not readable ({e})")
            return 0, 0
        return own, total

    def _drop_legacy_staging_manifests(self, connection: DatabaseConnection) -> None:
        for legacy in self._LEGACY_STAGING_MANIFEST_TABLES:
            own, total = self._legacy_manifest_rows(connection, legacy)
            if not own:
                continue
            quoted_table = self._quote_identifier(legacy)
            try:
                if own == total:
                    connection.execute(f"DROP TABLE IF EXISTS {quoted_table}")
                elif (getattr(self, "_setup_dialect", None) or "").lower() != "questdb":
                    benchmark_id, _scale, _spec = self._staging_provenance_key()
                    connection.execute(f"DELETE FROM {quoted_table} WHERE benchmark = '{_sql_escape(benchmark_id)}'")
            except Exception as e:
                self.log_verbose(f"Staging manifest {legacy} not cleared ({e})")

    def _staging_provenance_key(self) -> tuple[str, str, str]:
        benchmark_id = getattr(self, "_benchmark_label", self.__class__.__name__)
        try:
            scale = str(float(self.scale_factor))
        except (TypeError, ValueError):
            scale = str(self.scale_factor)
        return str(benchmark_id), scale, str(getattr(self, "_version", "unknown"))

    def _staging_source_digest(self, connection: DatabaseConnection, source_tables: list[str]) -> str:
        parts = []
        for table in source_tables:
            try:
                quoted = self._quote_identifier(table)
                res = connection.execute(f"SELECT COUNT(*) FROM {quoted}")
                if failed_platform_error(res) is not None:
                    count = 0
                else:
                    result = res.fetchone()
                    count = result[0] if result else 0
            except Exception:
                count = 0
            parts.append(f"{table}:{count}")
        payload = "|".join(parts)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @compat_local(
        kind="type_mapping",
        platform_specific=True,
        reason=(
            "Selects the text column type for the staging manifest table: STRING on Databricks, BigQuery and "
            "StarRocks, TEXT on SingleStore, VARCHAR elsewhere. The manifest is harness bookkeeping, not benchmark SQL."
        ),
    )
    def _manifest_text_type(self) -> str:
        dialect = (getattr(self, "_setup_dialect", None) or "standard").lower()
        if dialect in ("databricks", "bigquery", "spark", "starrocks"):
            return "STRING"
        if dialect == "tsql":
            return "VARCHAR(255)"
        return "TEXT" if dialect == "singlestore" else "VARCHAR"

    def _ensure_staging_manifest_table(self, connection: DatabaseConnection) -> None:
        quoted_table = self._quote_identifier(self._STAGING_MANIFEST_TABLE)
        text_type = self._manifest_text_type()
        dialect = (getattr(self, "_setup_dialect", None) or "standard").lower()
        create = "CREATE TABLE IF NOT EXISTS"
        if dialect == "tsql":
            if self._staging_table_present(connection, self._STAGING_MANIFEST_TABLE):
                return
            create = "CREATE TABLE"
        res = connection.execute(
            f"{create} {quoted_table} ("
            f"benchmark {text_type}, scale {text_type}, spec_version {text_type}, "
            f"source_digest {text_type}, created_at {text_type})"
            f"{staging_table_suffix(dialect, {'columns': []})}"
        )
        if (err := failed_platform_error(res)) is not None:
            raise RuntimeError(f"Failed to create staging manifest table: {err}")

    def _manifest_rows(self, connection: DatabaseConnection, manifest: str) -> list[tuple[Any, ...]]:
        benchmark_id, _scale, _spec = self._staging_provenance_key()
        sql = (
            "SELECT source_digest, scale, spec_version, created_at FROM "
            f"{self._quote_identifier(manifest)} WHERE benchmark = '{_sql_escape(benchmark_id)}'"
        )
        return self._fetch_unsampled_rows(connection, sql, "Failed to read the staging manifest")

    @staticmethod
    def _fetch_unsampled_rows(connection: DatabaseConnection, sql: str, failure: str) -> list[tuple[Any, ...]]:
        if fetch_all := getattr(type(connection), "fetch_unsampled_rows", None):
            return fetch_all(connection, sql)
        cursor = connection.execute(sql)
        if (error := failed_platform_error(cursor)) is not None:
            raise RuntimeError(f"{failure}: {error}")
        return cursor.fetchall()

    @staticmethod
    def _manifest_timestamp(value: Any) -> datetime | None:
        if not isinstance(value, str):
            return None
        try:
            timestamp = datetime.fromisoformat(value)
        except ValueError:
            return None
        return timestamp if timestamp.utcoffset() == timedelta(0) else None

    def _latest_manifest_entry(self, rows: list[tuple[Any, ...]]) -> tuple[tuple[Any, ...], datetime, bool] | None:
        latest = None
        for row in rows:
            if len(row) != 4 or (timestamp := self._manifest_timestamp(row[3])) is None:
                return None
            if latest is None or timestamp > latest[1]:
                latest = row, timestamp, True
            elif timestamp == latest[1]:
                latest = latest[0], timestamp, False
        return latest

    def _newest_manifest_row(
        self, connection: DatabaseConnection, manifest: str | None = None
    ) -> tuple[str, ...] | None:
        manifest = manifest or self._STAGING_MANIFEST_TABLE
        if not self._staging_table_present(connection, manifest):
            return None
        rows = self._manifest_rows(connection, manifest)
        if not rows:
            return None
        latest = self._latest_manifest_entry(rows)
        if latest is None or not latest[2] or not all(isinstance(value, str) for value in latest[0]):
            return ()
        digest, scale, spec, _created_at = latest[0]
        try:
            valid_scale = math.isfinite(float(scale)) and float(scale) > 0
        except ValueError:
            return ()
        if not valid_scale or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", spec):
            return ()
        if digest.startswith("created:"):
            fingerprint, _, receipt = digest.removeprefix("created:").partition(":")
            names = self._staging_names_for_digest(fingerprint)
            if not re.fullmatch(r"[1-9a-f][0-9a-f]*", receipt) or int(receipt, 16).bit_length() > len(names):
                return ()
        elif digest not in {"unfinished", "released"} and not re.fullmatch(r"[0-9a-f]{64}", digest):
            return ()
        return digest, scale, spec

    def _adopt_dialect(self, connection: DatabaseConnection, dialect: str = "standard") -> str:
        if dialect == "standard":
            found = getattr(connection, "dialect", None)
            if isinstance(found, str) and found:
                dialect = found
            elif self._setup_dialect == "standard" and type(connection).__module__.split(".")[0] in {
                "psycopg",
                "psycopg2",
            }:
                dialect = "postgres"
            else:
                dialect = self._setup_dialect
        self._setup_dialect = dialect
        return dialect

    def _owned_staging_tables(self, connection: DatabaseConnection) -> set[str]:
        if (row := self._newest_manifest_row(connection)) is not None:
            if not row or row[0] in {"released", "unfinished"}:
                return set()
            if row[0].startswith("created:"):
                _, fingerprint, receipt = row[0].split(":")
                names = self._staging_names_for_digest(fingerprint)
                return {name for index, name in enumerate(names) if int(receipt, 16) & (1 << index)}
            return set(self._STAGING_TABLE_NAMES)
        for legacy in self._LEGACY_STAGING_MANIFEST_TABLES:
            try:
                row = self._newest_manifest_row(connection, legacy)
            except Exception as e:
                self.log_verbose(f"Staging manifest {legacy} not readable ({e})")
                return set()
            if row is not None:
                return set(self._STAGING_TABLE_NAMES) if row and re.fullmatch(r"[0-9a-f]{64}", row[0]) else set()
        return set()

    def require_staging_ownership(self, connection: DatabaseConnection) -> None:
        owned = self._owned_staging_tables(connection)
        self._refuse_existing_staging_tables(connection, owned)
        if owned != set(self._STAGING_TABLE_NAMES):
            raise RuntimeError("No complete staging ownership record found. Run setup() before resetting staged data.")

    def _refuse_existing_staging_tables(self, connection: DatabaseConnection, owned: set[str] | None = None) -> None:
        self._refuse_staging_names(
            [name for name in self._present_staging_tables(connection) if not owned or name not in owned]
        )

    def _refuse_staging_names(self, present: list[str]) -> None:
        if present:
            raise RuntimeError(
                f"refusing to replace table(s) {', '.join(present)}: the staging manifest "
                f"({self._STAGING_MANIFEST_TABLE}) does not record that BenchBox made them. They were left unchanged. "
                "Use another database or schema, rename the tables, or call setup(force=True) to replace them."
            )

    def record_staging_ownership(self, connection: DatabaseConnection, dialect: str, force: bool = False) -> bool:
        self._adopt_dialect(connection, dialect)
        owned = self._owned_staging_tables(connection)
        if not force and any(name not in owned for name in self._present_staging_tables(connection)):
            return False
        if owned:
            return True
        self._record_staging_manifest(connection, "unfinished")
        return True

    def _remove_nothing_unless_owned(self, connection: DatabaseConnection) -> bool:
        owned = self._owned_staging_tables(connection)
        present = self._present_staging_tables(connection)
        if owned == set(self._STAGING_TABLE_NAMES):
            self._record_staging_manifest(connection, "released")
            return False
        self.logger.warning(
            f"Teardown removed nothing: the staging manifest ({self._STAGING_MANIFEST_TABLE}) does not record that "
            f"BenchBox made the staging tables{' (' + ', '.join(present) + ')' if present else ''}. "
            "To replace them, call setup(force=True) first."
        )
        return True

    def _prepare_staging_tables(
        self, connection: DatabaseConnection, source_tables: list[str], force: bool
    ) -> tuple[bool, bool]:
        owned = set(self._STAGING_TABLE_NAMES) if force else self._owned_staging_tables(connection)
        if force and self._setup_dialect in {"postgres", "postgresql"}:
            self._present_staging_tables(connection)
        if not force:
            self._refuse_existing_staging_tables(connection, owned)
            if owned and self._staging_manifest_matches(connection, source_tables):
                return False, False
        row = self._newest_manifest_row(connection) if owned and not force else None
        recovering = bool(row and row[0].startswith("created:") and row[1:] == self._staging_provenance_key()[1:])
        rebuild = owned == set(self._STAGING_TABLE_NAMES) and not recovering
        if not owned or rebuild:
            self._record_staging_manifest(connection, "unfinished")
        if rebuild:
            self._drop_legacy_staging_manifests(connection)
        return rebuild, bool(owned) and not rebuild

    def _require_existing_staging_table(self, connection: DatabaseConnection, table_name: str) -> None:
        if table_name not in self._owned_staging_tables(connection):
            self._refuse_staging_names([table_name])

    def _clear_table_sql(self, table_name: str) -> str:
        verb = "DELETE FROM" if self._setup_dialect.lower() in _NO_TRUNCATE_DIALECTS else "TRUNCATE TABLE"
        return f"{verb} {self._quote_identifier(table_name)}"

    def _clear_owned_staging_table(self, connection: DatabaseConnection, table_name: str) -> None:
        if (error := failed_platform_error(connection.execute(self._clear_table_sql(table_name)))) is not None:
            raise RuntimeError(f"Failed to clear {table_name}: {error}")

    def _staging_names_digest(self, names: tuple[str, ...] | None = None) -> str:
        return hashlib.sha256(",".join(sorted(names or self._STAGING_TABLE_NAMES)).encode()).hexdigest()

    def _staging_names_for_digest(self, digest: str) -> list[str]:
        for names in (self._STAGING_TABLE_NAMES, *self._PRIOR_STAGING_TABLE_NAMES):
            if digest == self._staging_names_digest(names):
                return sorted(names)
        return []

    def record_created_staging_table(self, connection: DatabaseConnection, table_name: str) -> None:
        if table_name in self._STAGING_TABLE_NAMES:
            owned = self._owned_staging_tables(connection) | {table_name}
            bits = sum(1 << index for index, name in enumerate(sorted(self._STAGING_TABLE_NAMES)) if name in owned)
            self._record_staging_manifest(connection, f"created:{self._staging_names_digest()}:{bits:x}")

    def _write_staging_manifest(self, connection: DatabaseConnection, source_tables: list[str]) -> None:
        self._record_staging_manifest(connection, self._staging_source_digest(connection, source_tables))

    def _record_staging_manifest(self, connection: DatabaseConnection, source_digest: str) -> None:
        benchmark_id, scale, spec_version = self._staging_provenance_key()
        quoted_table = self._quote_identifier(self._STAGING_MANIFEST_TABLE)

        self._ensure_staging_manifest_table(connection)

        now = datetime.now(timezone.utc)
        if rows := self._manifest_rows(connection, self._STAGING_MANIFEST_TABLE):
            latest = self._latest_manifest_entry(rows)
            if latest is None:
                raise RuntimeError("Cannot write a staging ownership transition after an invalid manifest timestamp.")
            now = max(now, latest[1] + timedelta(microseconds=1))
        created_at = now.isoformat(timespec="microseconds")
        res3 = connection.execute(
            f"INSERT INTO {quoted_table} (benchmark, scale, spec_version, source_digest, created_at) VALUES "
            f"('{_sql_escape(benchmark_id)}', '{_sql_escape(scale)}', '{_sql_escape(spec_version)}', "
            f"'{_sql_escape(source_digest)}', '{_sql_escape(created_at)}')"
        )
        if (err := failed_platform_error(res3)) is not None:
            raise RuntimeError(f"Failed to insert staging manifest entry: {err}")

    def _staging_manifest_matches(self, connection: DatabaseConnection, source_tables: list[str]) -> bool:
        _benchmark_id, scale, spec_version = self._staging_provenance_key()
        try:
            row = self._newest_manifest_row(connection)
            if not row or row[1:] != (scale, spec_version) or not re.fullmatch(r"[0-9a-f]{64}", row[0]):
                return False
            if isinstance(connection, sqlite3.Connection) and not connection.in_transaction:
                return self._sqlite_staging_digest_matches(connection, source_tables, row[0])
            return row[0] == self._staging_source_digest(connection, source_tables)
        except Exception:
            return False

    def _sqlite_staging_digest_matches(
        self, connection: sqlite3.Connection, source_tables: list[str], expected: str
    ) -> bool:
        if any(name not in {"main", "temp"} for _, name, _ in connection.execute("PRAGMA database_list")):
            return expected == self._staging_source_digest(connection, source_tables)
        key = (
            tuple(source_tables),
            expected,
            connection.total_changes,
            connection.execute("PRAGMA main.data_version").fetchone()[0],
            connection.execute("PRAGMA main.schema_version").fetchone()[0],
            connection.execute("PRAGMA temp.schema_version").fetchone()[0],
        )
        cache = getattr(self, "_sqlite_staging_digest_match", None)
        if cache is not None and cache[0] is connection and cache[1] == key:
            return True
        if expected != self._staging_source_digest(connection, source_tables):
            return False
        self._sqlite_staging_digest_match = (connection, key)
        return True

    def run_benchmark(
        self,
        connection: DatabaseConnection,
        operation_ids: Optional[list[str]] = None,
        categories: Optional[list[str]] = None,
    ) -> list[ResultT]:
        if operation_ids:
            operations = {op_id: self.get_operation(op_id) for op_id in operation_ids}
        elif categories:
            operations = {}
            for category in categories:
                operations.update(self.get_operations_by_category(category))
        else:
            operations = self.get_all_operations()

        self.log_verbose(f"Running {len(operations)} write operations...")

        results: list[ResultT] = []
        for op_id in operations:
            result = self.execute_operation(op_id, connection)
            results.append(result)

            status = "✓" if result.success and result.validation_passed else "✗"
            self.log_verbose(
                f"{status} {op_id}: {result.write_duration_ms:.2f}ms write, "
                f"{result.validation_duration_ms:.2f}ms validation"
            )

        return results
