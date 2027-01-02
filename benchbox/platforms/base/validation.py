from __future__ import annotations

from abc import ABC, abstractmethod
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from benchbox.core.exceptions import FileLayoutMismatchError
from benchbox.core.validation.expected_tables import created_table_names, expected_table_names
from benchbox.platforms.base.connection_lifecycle import BOOKKEEPING_TABLES, DATABASE_MARKER
from benchbox.platforms.base.external_objects import TABLE
from benchbox.platforms.base.models import DatabaseValidationResult
from benchbox.platforms.base.phase_tracking import staging_tables_that_may_be_empty
from benchbox.utils.tpcds_row_counts import TPCDS_LINEAR_TABLES, TPCDS_ROW_COUNTS, tpcds_spec_row_count


@dataclass
class ValidationResult:
    is_valid: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    database_empty: bool = False
    foreign_tables: set[str] = field(default_factory=set)
    holds_tables: bool = True
    object_type_issue: str | None = None
    object_type_check_error: str | None = None
    check_error: str | None = None
    present_tables: set[str] = field(default_factory=set)
    extra_rows: list[str] = field(default_factory=list)

    def add_error(self, error: str) -> None:
        self.errors.append(error)
        self.is_valid = False

    def add_warning(self, warning: str) -> None:
        self.warnings.append(warning)


class BaseValidator(ABC):
    def __init__(self, adapter: Any, connection_config: dict[str, Any], open_connection: Any = None):
        self.adapter = adapter
        self.connection_config = connection_config
        self.open_connection = open_connection

    @abstractmethod
    def validate(self) -> ValidationResult:
        pass

    def _benchmark(self) -> Any:
        return getattr(self.adapter, "benchmark_instance", None) or getattr(self.adapter, "benchmark", None)


class ConnectionValidator(BaseValidator):
    @contextmanager
    def create_temporary_connection(self):
        if self.open_connection is not None:
            yield self.open_connection
            return
        self.adapter.get_database_path(**self.connection_config)

        if hasattr(self.adapter, "_create_direct_connection"):
            connection = self.adapter._create_direct_connection(**self.connection_config)
        else:
            self.adapter._validating_database = True
            try:
                connection = self.adapter.create_connection(**self.connection_config)
            finally:
                self.adapter._validating_database = False

        try:
            yield connection
        finally:
            self.adapter.close_connection(connection)

    def validate(self) -> ValidationResult:
        result = ValidationResult(is_valid=True)
        try:
            with self.create_temporary_connection():
                pass
        except Exception as e:
            result.add_error(f"Failed to establish connection: {str(e)}")
        return result


class TuningValidator(BaseValidator):
    def validate(self) -> ValidationResult:
        result = ValidationResult(is_valid=True)

        if self.open_connection is not None:
            tuning_result = self.adapter._validate_tunings_on(self.open_connection, self.connection_config)
        else:
            tuning_result = self.adapter._validate_database_tunings(**self.connection_config)
        for warning in tuning_result.warnings:
            result.add_warning(warning)
        if not tuning_result.is_valid:
            for error in tuning_result.errors[:3]:
                result.add_error(f"Tuning: {error}")
            if len(tuning_result.errors) > 3:
                result.add_error(f"Tuning: ... and {len(tuning_result.errors) - 3} more tuning errors")
        result.check_error = getattr(tuning_result, "check_error", None)

        return result


class SchemaValidator(BaseValidator):
    def validate(self, connection: Any) -> ValidationResult:
        result = ValidationResult(is_valid=True)
        if not self._benchmark():
            result.check_error = "Its tables were not checked: no benchmark is set on the adapter"
            return result

        existing_tables: set[str] = set()
        try:
            expected_tables = self._get_expected_tables()
            existing_tables = self._get_existing_tables(connection)
            if not expected_tables:
                result.check_error = "Its tables were not checked: the benchmark schema has no tables defined"
                return result

            interrupted_before_tables = existing_tables <= BOOKKEEPING_TABLES - {DATABASE_MARKER} and not getattr(
                self.adapter, "resets_tables_in_place", False
            )
            result.holds_tables = not interrupted_before_tables and bool(existing_tables - {DATABASE_MARKER})

            result.present_tables = expected_tables & existing_tables
            missing_tables = expected_tables - existing_tables
            extra_tables = existing_tables - expected_tables

            if missing_tables:
                result.add_error(f"Missing tables: {', '.join(sorted(missing_tables))}")
                result.database_empty = missing_tables == expected_tables

            if extra_tables:
                extra_tables = self._filter_system_tables(extra_tables)
                if extra_tables:
                    result.foreign_tables = set(extra_tables)
                    with suppress(Exception):
                        result.foreign_tables = self._without_benchbox_owned(extra_tables, existing_tables)
                    result.add_warning(f"Extra tables found: {', '.join(sorted(extra_tables))}")

        except Exception as e:
            result.add_warning(f"Table validation failed: {str(e)}")
            result.check_error = str(e) or type(e).__name__

        names = created_table_names(self._benchmark())
        if names:
            names = names | self._tpcdi_staging_names()
            self._check_object_types(connection, names, result)
            if result.object_type_check_error:
                self._clear_type_check_error_if_nothing_at_risk(connection, names, existing_tables, result)

        return result

    def _clear_type_check_error_if_nothing_at_risk(
        self, connection: Any, names: set[str], existing_tables: set[str], result: ValidationResult
    ) -> None:
        try:
            views = set(self.adapter.unlisted_views(connection))
        except Exception as e:
            result.object_type_check_error += f". Could not list views either: {e}"
            return
        if getattr(self.adapter, "resets_tables_in_place", False) is True:
            at_risk = bool(names & (existing_tables | views))
        else:
            at_risk = result.holds_tables or bool(views - {DATABASE_MARKER})
        if not at_risk:
            result.object_type_check_error = None

    def _check_object_types(self, connection: Any, names: set[str], result: ValidationResult) -> None:
        external = getattr(self.adapter, "table_mode", "native") == "external"
        try:
            objects = self.adapter.relation_objects(connection, names)
        except Exception as e:
            message = f"Could not check whether existing tables are native or external: {e}"
            if external:
                result.object_type_issue = message
                result.add_error(message)
            else:
                result.object_type_check_error = message
                result.add_warning(message)
            return
        if external:
            found = sorted(name for name, kind in objects if kind == TABLE)
            label = "Existing real (non-external) tables"
        else:
            found = sorted(f"{name} ({kind})" for name, kind in objects if kind != TABLE)
            label = "Not native tables"
        if found:
            result.object_type_issue = f"{label}: {', '.join(found)}"
            result.add_error(result.object_type_issue)

    def _get_expected_tables(self) -> set[str]:
        benchmark = self._benchmark()
        return set(expected_table_names(benchmark) or created_table_names(benchmark))

    def _get_existing_tables(self, connection: Any) -> set[str]:
        existing_table_list = self.adapter._get_existing_tables(connection)
        return {t.lower() for t in existing_table_list}

    def _tpcdi_staging_names(self) -> frozenset[str]:
        from benchbox.core.benchmark_table_ownership import benchmark_family_of, tpcdi_staging_tables

        family = benchmark_family_of(self._benchmark())
        return tpcdi_staging_tables() if family == "tpcdi" else frozenset()

    def _without_benchbox_owned(self, tables: set[str], existing: set[str]) -> set[str]:
        from benchbox.core.benchmark_table_ownership import (
            benchmark_family_of,
            is_benchbox_staging_table,
            tables_owned_by_benchmark_family,
            without_working_suffix,
        )

        benchmark = self._benchmark()
        family = benchmark_family_of(benchmark)
        created = created_table_names(benchmark)
        owned = created | (tables_owned_by_benchmark_family(family) if family else frozenset())
        staging = self._tpcdi_staging_names()
        if (created - staging) - existing:
            owned -= staging
        suffix = getattr(self.adapter, "load_staging_suffix", "")
        if suffix:
            owned = owned | {f"{name}{suffix}" for name in owned}
        return {t for t in tables if without_working_suffix(t) not in owned and not is_benchbox_staging_table(t)}

    def unrelated_tables(self, existing: set[str]) -> set[str]:
        return self._without_benchbox_owned(self._filter_system_tables(existing), existing)

    def _filter_system_tables(self, tables: set[str]) -> set[str]:
        user_tables = tables - BOOKKEEPING_TABLES
        if getattr(self.adapter, "platform_name", "") == "SQLite":
            user_tables.discard("sqlite_sequence")
        return user_tables


def unrelated_unlisted_objects(adapter: Any, connection: Any) -> set[str]:
    objects = set(adapter.unlisted_objects_in_database(connection))
    prefix = f"{getattr(adapter, 'schema', '')}."
    names = {o: o.removeprefix(prefix).lower() for o in objects if o.startswith(prefix)}
    if not names:
        return objects
    validator = SchemaValidator(adapter, {})
    leftovers: set[str] = set()
    with suppress(Exception):
        candidates = set(names.values()) - created_table_names(validator._benchmark())
        leftovers = candidates - validator._without_benchbox_owned(candidates, candidates)
    return {o for o in objects if names.get(o) not in leftovers}


def unrelated_storage_entries(adapter: Any, directory: Path) -> list[str]:
    if not directory.exists():
        return []
    entries = [entry for entry in directory.iterdir() if entry.name != ".DS_Store"]
    tables = {entry.stem.lower(): entry.name for entry in entries if entry.suffix == ".parquet"}
    unrelated = SchemaValidator(adapter, {}).unrelated_tables(set(tables))
    return sorted([entry.name for entry in entries if entry.suffix != ".parquet"] + [tables[t] for t in unrelated])


class RowCountStrategy(ABC):
    def __init__(self, scale_factor: float):
        self.scale_factor = scale_factor

    @abstractmethod
    def get_sample_tables(self, available_tables: set[str]) -> list[str]:
        pass

    @abstractmethod
    def get_expected_range(self, table: str) -> tuple[float, float] | None:
        pass


_TPCH_EXACT_ROWS_PER_SCALE = {
    "customer": 150_000,
    "orders": 1_500_000,
    "part": 200_000,
    "partsupp": 800_000,
    "supplier": 10_000,
}
_TPCH_FIXED_ROWS = {"nation": 25, "region": 5}
_TPCH_LINEITEM_ROWS_PER_SCALE = 6_000_000
_TPCH_LINEITEM_TOLERANCE = 0.005


class TPCHRowCountStrategy(RowCountStrategy):
    def get_sample_tables(self, available_tables: set[str]) -> list[str]:
        return list(available_tables)

    def get_expected_range(self, table: str) -> tuple[float, float] | None:
        name = table.lower()
        if name in _TPCH_FIXED_ROWS:
            rows = float(_TPCH_FIXED_ROWS[name])
            return (rows, rows)
        scale = self.scale_factor if self.scale_factor >= 1 else int(1000 * self.scale_factor) / 1000
        if name in _TPCH_EXACT_ROWS_PER_SCALE:
            rows = float(round(_TPCH_EXACT_ROWS_PER_SCALE[name] * scale))
            return (rows, rows)
        if name == "lineitem":
            expected = _TPCH_LINEITEM_ROWS_PER_SCALE * scale
            return (expected * (1 - _TPCH_LINEITEM_TOLERANCE), expected * (1 + _TPCH_LINEITEM_TOLERANCE))
        return None


_TPCDS_FRACTIONAL_LINEAR_TABLES = TPCDS_LINEAR_TABLES | {"customer"}


class TPCDSRowCountStrategy(RowCountStrategy):
    def get_sample_tables(self, available_tables: set[str]) -> list[str]:
        return list(available_tables)

    def get_expected_range(self, table: str) -> tuple[float, float] | None:
        name = table.lower()
        scale = float(self.scale_factor)
        spec_rows = tpcds_spec_row_count(name, scale)
        if spec_rows is not None:
            expected = float(spec_rows)
        elif name in TPCDS_LINEAR_TABLES or (scale < 1 and name in _TPCDS_FRACTIONAL_LINEAR_TABLES):
            expected = TPCDS_ROW_COUNTS[name][0] * scale
        else:
            return None
        return (expected * 0.8, expected * 1.2)


class SSBRowCountStrategy(RowCountStrategy):
    def get_sample_tables(self, available_tables: set[str]) -> list[str]:
        return list(available_tables)

    def get_expected_range(self, table: str) -> tuple[float, float] | None:
        ranges = {
            "lineorder": (6000000 * self.scale_factor * 0.8, 6000000 * self.scale_factor * 1.2),
            "customer": (30000 * self.scale_factor * 0.8, 30000 * self.scale_factor * 1.2),
        }
        return ranges.get(table)


class JoinOrderRowCountStrategy(RowCountStrategy):
    def __init__(self, scale_factor: float, benchmark_instance: Any):
        super().__init__(scale_factor)
        self.benchmark_instance = benchmark_instance

    def get_sample_tables(self, available_tables: set[str]) -> list[str]:
        return list(available_tables)

    def get_expected_range(self, table: str) -> tuple[float, float] | None:
        row_count_getter = getattr(self.benchmark_instance, "get_table_row_count", None)
        if row_count_getter is None:
            return None

        expected_rows = int(row_count_getter(table))
        if expected_rows <= 0:
            return None
        return (float(expected_rows), float(expected_rows))


class GenericRowCountStrategy(RowCountStrategy):
    def get_sample_tables(self, available_tables: set[str]) -> list[str]:
        return list(available_tables)

    def get_expected_range(self, table: str) -> tuple[float, float] | None:
        return None


def row_count_strategy(benchmark: Any, scale: float) -> RowCountStrategy:
    benchmark_name = getattr(benchmark, "__class__", type(benchmark)).__name__.lower()
    if "tpch" in benchmark_name:
        return TPCHRowCountStrategy(scale)
    if "tpcds" in benchmark_name:
        return TPCDSRowCountStrategy(scale)
    if "ssb" in benchmark_name:
        return SSBRowCountStrategy(scale)
    if benchmark_name in {"joinorder", "joinorderbenchmark"}:
        return JoinOrderRowCountStrategy(scale, benchmark._impl if benchmark_name == "joinorder" else benchmark)
    return GenericRowCountStrategy(scale)


def benchmark_scale(benchmark: Any, adapter: Any) -> float | None:
    scale = getattr(benchmark, "scale_factor", None)
    if not isinstance(scale, (int, float)):
        scale = getattr(adapter, "scale_factor", None)
    return scale if isinstance(scale, (int, float)) and scale > 0 else None


def excess_rows(table: str, actual: int, maximum: float) -> str:
    return f"{table} ({actual:,} rows, at most {int(maximum):,} expected)"


class RowCountValidator(BaseValidator):
    def validate(self, connection: Any, expected_tables: set[str]) -> ValidationResult:
        result = ValidationResult(is_valid=True)

        if not expected_tables or benchmark_scale(self._benchmark(), self.adapter) is None:
            return result

        try:
            strategy = self._get_strategy()
            if isinstance(strategy, GenericRowCountStrategy) and not getattr(self.adapter, "scale_factor", None):
                return result

            sample_tables = strategy.get_sample_tables(expected_tables)
            may_be_empty = staging_tables_that_may_be_empty(self._benchmark())

            for table in sample_tables:
                self._validate_table_row_count(connection, table, strategy, may_be_empty, result)

        except Exception as e:
            result.check_error = f"Row counts were not checked: {str(e) or type(e).__name__}"

        return result

    def _get_strategy(self) -> RowCountStrategy:
        benchmark_instance = self._benchmark()
        if not benchmark_instance:
            raise ValueError("benchmark_instance not set on adapter - cannot determine row count strategy")

        scale = benchmark_scale(benchmark_instance, self.adapter)
        if scale is None:
            raise ValueError("benchmark scale is missing")
        return row_count_strategy(benchmark_instance, scale)

    def _validate_table_row_count(
        self,
        connection: Any,
        table: str,
        strategy: RowCountStrategy,
        may_be_empty: set[str],
        result: ValidationResult,
    ) -> None:
        try:
            actual_rows = self.adapter.get_table_row_count(connection, table)
        except Exception as e:
            problem = f"Could not count the rows in table {table}: {e}"
            if getattr(self.adapter, "table_mode", "native") == "external":
                result.add_error(problem)
            else:
                result.check_error = result.check_error or problem
            return

        try:
            expected_range = strategy.get_expected_range(table)

            if expected_range:
                min_rows, max_rows = expected_range
                if actual_rows > max_rows:
                    result.extra_rows.append(excess_rows(table, actual_rows, max_rows))
                if not (min_rows <= actual_rows <= max_rows):
                    result.add_error(
                        f"Table {table}: expected ~{int(min_rows):,}-{int(max_rows):,} rows, found {actual_rows:,}"
                    )
            elif actual_rows == 0 and table.lower() not in may_be_empty:
                result.add_error(f"Table {table} is empty")

        except Exception as e:
            result.add_warning(f"Could not validate row count for table {table}: {str(e)}")


REFRESHED_DATABASE_ISSUE = (
    "Database was modified by refresh functions or data maintenance in an earlier run, "
    "so its rows no longer match the generated data"
)


UNREADABLE_REFRESH_STATE_ISSUE = (
    "Could not determine whether refresh functions or data maintenance modified this database"
)


class DatabaseValidator:
    def __init__(self, adapter: Any, connection_config: dict[str, Any], open_connection: Any = None):
        self.adapter = adapter
        self.connection_config = connection_config

        self.connection_validator = ConnectionValidator(adapter, connection_config, open_connection)
        self.tuning_validator = TuningValidator(adapter, connection_config, open_connection)
        self.schema_validator = SchemaValidator(adapter, connection_config)
        self.row_count_validator = RowCountValidator(adapter, connection_config)

    def find_unrelated_tables(self) -> tuple[str, ...]:
        with self.connection_validator.create_temporary_connection() as connection:
            existing = self.schema_validator._get_existing_tables(connection)
            foreign = self.schema_validator.unrelated_tables(existing)
            foreign.update(unrelated_unlisted_objects(self.adapter, connection))
        return tuple(sorted(foreign))

    def validate(self) -> DatabaseValidationResult:
        self.adapter.log_operation_start(
            "Database compatibility validation", "Checking schema, data, and tuning compatibility"
        )

        benchmark_instance = getattr(self.adapter, "benchmark_instance", None)
        if benchmark_instance:
            self.adapter.log_very_verbose(f"benchmark_instance available: {type(benchmark_instance).__name__}")
        else:
            self.adapter.log_very_verbose("benchmark_instance NOT SET - validation may fail")

        issues, warnings = [], []
        tuning_valid = tables_valid = row_counts_valid = None
        database_empty = refreshed = False
        foreign_tables: set[str] = set()
        row_count_result = ValidationResult(is_valid=True)
        holds_tables = True
        object_type_issue = object_type_check_error = check_error = None

        try:
            with self.connection_validator.create_temporary_connection() as connection:
                tuning_result = self.tuning_validator.validate()
                tuning_valid = tuning_result.is_valid
                issues.extend(tuning_result.errors)
                warnings.extend(tuning_result.warnings)

                schema_result = self.schema_validator.validate(connection)
                tables_valid = schema_result.is_valid
                database_empty = schema_result.database_empty
                foreign_tables = schema_result.foreign_tables
                holds_tables = schema_result.holds_tables
                object_type_issue = schema_result.object_type_issue
                object_type_check_error = schema_result.object_type_check_error
                check_error = schema_result.check_error or getattr(tuning_result, "check_error", None)
                issues.extend(schema_result.errors)
                warnings.extend(schema_result.warnings)

                check_layout = getattr(self.adapter, "require_loaded_file_layout", None)
                if not check_error and not database_empty:
                    if callable(check_layout):
                        check_layout(connection, allow_unrecorded=not tables_valid)
                    refresh_issue = self._refresh_issue(connection)
                    if refresh_issue is not None:
                        refreshed = True
                        issues.append(refresh_issue)
                        if refresh_issue.startswith(UNREADABLE_REFRESH_STATE_ISSUE):
                            check_error = refresh_issue
                if not check_error and (tables_valid or schema_result.present_tables):
                    row_count_result = self.row_count_validator.validate(connection, schema_result.present_tables)
                    check_error = row_count_result.check_error
                    if tables_valid:
                        row_counts_valid = row_count_result.is_valid
                        issues.extend(row_count_result.errors)
                        warnings.extend(row_count_result.warnings)

                if issues and not check_error:
                    foreign_tables = foreign_tables | unrelated_unlisted_objects(self.adapter, connection)

        except FileLayoutMismatchError:
            raise
        except Exception as e:
            issues.append(f"Database validation failed: {str(e)}")
            return DatabaseValidationResult(
                is_valid=False,
                can_reuse=False,
                issues=issues,
                warnings=warnings,
                foreign_tables=tuple(sorted(foreign_tables)),
                check_error=str(e) or type(e).__name__,
            )

        is_valid, can_reuse = self._determine_validity(tuning_valid, tables_valid, row_counts_valid)
        if refreshed or check_error:
            is_valid = can_reuse = False
        if not is_valid:
            check_error = check_error or object_type_check_error

        status = "valid" if is_valid else ("reusable" if can_reuse else "invalid")
        self.adapter.log_operation_complete(
            "Database compatibility validation",
            details=f"Status: {status}, issues: {len(issues)}, warnings: {len(warnings)}",
        )

        return DatabaseValidationResult(
            is_valid=is_valid,
            can_reuse=can_reuse,
            issues=issues,
            warnings=warnings,
            tuning_valid=tuning_valid,
            tables_valid=tables_valid,
            row_counts_valid=row_counts_valid,
            database_empty=database_empty,
            holds_tables=holds_tables,
            object_type_issue=object_type_issue,
            foreign_tables=tuple(sorted(foreign_tables)),
            refreshed=refreshed,
            check_error=check_error,
            extra_rows=tuple(sorted(row_count_result.extra_rows)),
        )

    def _refresh_issue(self, connection: Any) -> str | None:
        from benchbox.core.tuning.metadata import TuningMetadataManager, metadata_store_unsupported_reason

        if getattr(self.adapter, "supports_refresh_functions", False) is not True:
            return None
        platform = getattr(self.adapter, "canonical_platform_type", None) or getattr(
            self.adapter, "platform_name", None
        )
        if metadata_store_unsupported_reason(platform) is not None:
            return None
        try:
            if TuningMetadataManager(self.adapter, connection=connection).has_refresh_marker():
                return REFRESHED_DATABASE_ISSUE
        except Exception as exc:
            return f"{UNREADABLE_REFRESH_STATE_ISSUE}: {exc}"
        return None

    def _determine_validity(
        self, tuning_valid: bool | None, tables_valid: bool | None, row_counts_valid: bool | None
    ) -> tuple[bool, bool]:
        has_benchmark = hasattr(self.adapter, "benchmark_instance") and self.adapter.benchmark_instance
        if tables_valid is None and not has_benchmark:
            return False, False

        is_valid = (
            (tuning_valid is None or tuning_valid)
            and (tables_valid is None or tables_valid)
            and (row_counts_valid is None or row_counts_valid)
        )

        can_reuse = bool(is_valid or (tables_valid and (tuning_valid is None or tuning_valid)))

        return is_valid, can_reuse


__all__ = [
    "ValidationResult",
    "BaseValidator",
    "ConnectionValidator",
    "TuningValidator",
    "SchemaValidator",
    "RowCountValidator",
    "RowCountStrategy",
    "TPCHRowCountStrategy",
    "TPCDSRowCountStrategy",
    "SSBRowCountStrategy",
    "GenericRowCountStrategy",
    "DatabaseValidator",
]
