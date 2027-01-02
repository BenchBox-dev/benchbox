from __future__ import annotations

import inspect
import logging
import re
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable, Iterator

from benchbox.core.validation.expected_tables import created_table_names
from benchbox.platforms.cloud_shared import split_leading_sql_comments
from benchbox.utils.printing import quiet_console

if TYPE_CHECKING:
    from benchbox.platforms.base.models import ConnectionConfig

DATABASE_MARKER = "benchbox_database_marker"
TUNING_METADATA_TABLE = "benchbox_tuning_metadata"
BOOKKEEPING_TABLES = frozenset({TUNING_METADATA_TABLE, "__benchbox_refresh_state__", DATABASE_MARKER})
_NO_SERVER_MARKER = (
    f"it has no BenchBox marker (a table named {DATABASE_MARKER}; benchbox_tuning_metadata does not count)"
)
_CREATED_TABLE_RE = re.compile(
    r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:EXTERNAL|REFERENCE|ROWSTORE)\s+)?TABLE\s+(IF\s+NOT\s+EXISTS\s+)?(?:[`\"\[]?[\w-]+[`\"\]]?\.)*[`\"\[]?(\w+)",
    re.IGNORECASE,
)


def _in_benchmark_runs_dir(path: str | Path) -> bool:
    from benchbox.utils.path_utils import resolve_benchmark_runs_dir

    return Path(path).resolve().is_relative_to(resolve_benchmark_runs_dir().resolve())


class ConnectionLifecycleMixin:
    platform_name: str
    logger: logging.Logger
    connection_pool: Any
    platform_config: dict[str, Any]
    _load_source: Any = None
    database_marker_write_sql: str | None = None
    database_marker_replaceable_sql: str | None = None
    creation_target_sql: str | None = None
    _session_created_tables: frozenset[str] = frozenset()
    _creation_connection: Any = None
    _creation_namespace: tuple[str, ...] = ()
    _creation_scope_is_current = False
    _inside_create_schema = False
    _new_marker_connection: Any = None
    _new_marker_namespace: tuple[str, ...] = ()
    _deferred_marker = False
    _pending_marker_commit = True
    marks_server_database = False
    marks_managed_database = False
    checks_rows_before_replacement = False
    guards_unmarked_tables = False
    resets_tables_in_place = False
    drop_unrelated_tables = False
    load_staging_suffix = ""
    _database_removed = False
    connection_target_keys: tuple[str, ...] = ()
    manual_drop_hint: str | None = None

    def test_connection(self, connection_config: ConnectionConfig | None = None) -> bool:
        try:
            test_conn = self.create_connection(**(connection_config.__dict__ if connection_config else {}))
            self.close_connection(test_conn)
            return True
        except Exception as e:
            self.logger.error(f"Connection test failed: {e}")
            return False

    @staticmethod
    def validate_platform_dependencies() -> dict[str, bool]:
        return {
            "duckdb": ConnectionLifecycleMixin._check_import("duckdb"),
            "databricks": ConnectionLifecycleMixin._check_databricks_dependencies(),
            "clickhouse": ConnectionLifecycleMixin._check_import("clickhouse_driver"),
            "cloudpathlib": ConnectionLifecycleMixin._check_import("cloudpathlib"),
            "snowflake": ConnectionLifecycleMixin._check_import("snowflake.connector"),
            "psutil": ConnectionLifecycleMixin._check_import("psutil"),
        }

    @staticmethod
    def _check_import(module_name: str) -> bool:
        try:
            __import__(module_name)
            return True
        except ImportError:
            return False

    @staticmethod
    def _check_databricks_dependencies() -> bool:
        required_modules = ["databricks.sql", "databricks.sdk"]
        return all(ConnectionLifecycleMixin._check_import(module) for module in required_modules)

    @staticmethod
    def require_dependencies(required: list[str], exit_on_missing: bool = True) -> dict[str, bool]:
        available_deps = ConnectionLifecycleMixin.validate_platform_dependencies()
        missing_deps = [dep for dep in required if not available_deps.get(dep, False)]

        if missing_deps:
            quiet_console.print("❌ Missing required dependencies:")
            for dep in missing_deps:
                quiet_console.print(f"   - {dep}")

            quiet_console.print("\n💡 Installation instructions:")
            for dep in missing_deps:
                install_cmd = ConnectionLifecycleMixin._get_install_command(dep)
                if install_cmd:
                    quiet_console.print(f"   {dep}: {install_cmd}")

            if exit_on_missing:
                sys.exit(1)
        else:
            quiet_console.print("✅ All required dependencies are available")

        return available_deps

    @staticmethod
    def _get_install_command(dependency: str) -> str | None:
        install_commands = {
            "duckdb": "uv add duckdb",
            "databricks": "uv add databricks-sql-connector databricks-sdk",
            "clickhouse": "uv add clickhouse-driver",
            "cloudpathlib": "uv add cloudpathlib",
            "snowflake": "uv add snowflake-connector-python",
            "psutil": "uv add psutil",
        }
        return install_commands.get(dependency)

    def get_connection_from_pool(self) -> Any:
        if self.connection_pool:
            return self.connection_pool.get_connection()
        return self._create_unpooled_connection()

    def _create_unpooled_connection(self) -> Any:
        try:
            parameters = inspect.signature(self.create_connection).parameters
        except (TypeError, ValueError):
            return self.create_connection(**self.platform_config)
        if any(param.kind == inspect.Parameter.VAR_KEYWORD for param in parameters.values()):
            return self.create_connection(**self.platform_config)
        if "connection_config" in parameters:
            return self.create_connection(connection_config=dict(self.platform_config))
        return self.create_connection()

    def get_database_path(self, **connection_config) -> str | None:
        return None

    def check_database_exists(self, **connection_config) -> bool:
        db_path = self.get_database_path(**connection_config)
        if db_path and db_path != ":memory:":
            return Path(db_path).exists()

        return self.check_server_database_exists(**connection_config)

    def check_server_database_exists(self, **connection_config) -> bool:
        return False

    def _validate_database_compatibility(self, **connection_config):
        from benchbox.platforms.base.validation import DatabaseValidator

        validator = DatabaseValidator(adapter=self, connection_config=connection_config)
        return validator.validate()

    def check_benchmark_tables_exist(self, **connection_config) -> bool | None:
        return None

    @contextmanager
    def non_destructive_connection_context(self) -> Iterator[None]:
        prior = getattr(self, "_validating_database", False)
        self._validating_database = True
        try:
            yield
        finally:
            self._validating_database = prior

    def _adopt_connection_target(self, connection_config: dict[str, Any]) -> None:
        if not getattr(self, "_existing_db_decided", False):
            for key, configured in vars(self).pop("_configured_target", {}).items():
                setattr(self, key, configured)
        for key in self.connection_target_keys:
            override = connection_config.get(key)
            if override and override != getattr(self, key):
                vars(self).setdefault("_configured_target", {}).setdefault(key, getattr(self, key))
                setattr(self, key, override)

    def _check_managed_database(self, **connection_config: Any) -> None:
        tables_exist = self.check_benchmark_tables_exist(**connection_config)
        if tables_exist is None and self._current_benchmark() is not None:
            raise RuntimeError(
                f"Could not check existing database '{self._server_database_name(**connection_config)}': "
                f"{self.platform_name} cannot tell whether its benchmark tables are loaded. It was left unchanged."
            )
        retains_tables = tables_exist is False and getattr(self, "_managed_load_retains_tables", False)
        if tables_exist is False and not retains_tables:
            self.log_verbose("Managed database cannot be safely reused - treating as fresh database")
            self._check_pending_load()
            self._clear_stale_refresh_marker(**connection_config)
            self.database_was_reused = False
            return
        if tables_exist is True or retains_tables:
            self._require_unrefreshed_managed_database(**connection_config)
        if self.tuning_metadata_unsupported_reason() is None:
            with self.non_destructive_connection_context():
                tuning_result = self._validate_database_tunings(**connection_config)
            if not tuning_result.is_valid:
                issues = "; ".join(tuning_result.errors)
                raise RuntimeError(
                    f"Refusing to reuse the managed database: {issues}. "
                    "BenchBox does not drop managed databases; fix the reported problem or use another database."
                )
        if retains_tables:
            self._check_pending_load()
        self.database_was_reused = tables_exist is not False

    def handle_existing_database(self, **connection_config) -> None:
        self._adopt_connection_target(connection_config)
        self.log_operation_start("Database validation", "Checking existing database compatibility")

        if self.dry_run or getattr(self, "dry_run_mode", False):
            self.log_verbose("Database validation skipped (dry run mode)")
            return

        if getattr(self, "skip_database_management", False):
            self.log_verbose("Database management skipped (managed cloud database)")
            if not getattr(self, "_validating_database", False):
                self._check_managed_database(**connection_config)
            return

        if getattr(self, "_validating_database", False) or getattr(self, "_existing_db_decided", False):
            self.log_very_verbose("Validating, or already decided for this run - skipping reuse/recreate logic.")
            return

        if not self.force_recreate and self._current_benchmark() is None:
            self.log_very_verbose("No benchmark is being loaded - leaving any existing database as it is.")
            self.database_was_reused = self.check_database_exists(**connection_config)
            return
        self._existing_db_decided = True
        self._database_removed = False
        self.database_was_reused = False

        self.log_very_verbose("Checking if database exists...")
        if not self.check_database_exists(**connection_config):
            self.log_very_verbose("Database does not exist. Returning.")
            self._check_pending_load()
            return
        self.log_verbose("Existing database found")

        db_path = self.get_database_path(**connection_config)
        is_file_based = db_path and db_path != ":memory:"

        if is_file_based:
            file_size = Path(db_path).stat().st_size
            size_mb = file_size / (1024 * 1024)
            db_info = f"{Path(db_path).name} ({size_mb:.1f} MB)"
        else:
            db_info = f"'{self._server_database_name(**connection_config)}'"

        if self.force_recreate:
            self._check_pending_load()
            self.log_verbose(f"Force recreate enabled - removing existing database: {db_info}")
            self._refuse_forced_recreate_over_unrelated_tables(is_file_based, db_path, db_info, **connection_config)
            self._remove_database(is_file_based, db_path, **connection_config)
            return

        self.log_verbose(f"Database {db_info} already exists, validating compatibility...")
        validation_result = self._validate_database_compatibility(**connection_config)

        for warning in validation_result.warnings or ():
            self.logger.warning(f"⚠️ {warning}")

        if validation_result.issues:
            from benchbox.core.tuning.metadata import NO_TUNING_METADATA_ERROR

            fresh_database_issue = f"Tuning: {NO_TUNING_METADATA_ERROR}"
            for issue in validation_result.issues:
                if getattr(validation_result, "database_empty", False) and (
                    issue == fresh_database_issue or issue.startswith("Missing tables:")
                ):
                    self.log_verbose(issue)
                else:
                    self.logger.error(f"❌ {issue}")

        self._refuse_unsafe_replacement(validation_result, db_info)

        if validation_result.is_valid:
            self.log_verbose("Database is configured for this run")
            self.log_verbose(f"Using existing database: {db_info}")
            self.log_verbose("Database being reused - skipping schema creation and data loading")
            self.database_was_reused = True
            self.log_operation_complete(
                "Database validation", details="Database reused - compatible with current configuration"
            )
        elif self._needs_replacing(validation_result, db_info, is_file_based):
            if validation_result.can_reuse:
                self.log_verbose("Database has compatibility issues - recreating for reliable results")
            else:
                self.log_verbose("Database is not configured for this run - recreating")

            if getattr(validation_result, "refreshed", False) is True:
                self._require_recreatable_refreshed_database(is_file_based, db_path, db_info)
            self._check_pending_load()
            self.log_verbose("Recreating database...")
            self.database_was_reused = False
            self._remove_database(
                is_file_based,
                db_path,
                foreign_tables=tuple(getattr(validation_result, "foreign_tables", ()) or ()),
                **connection_config,
            )
            self.log_operation_complete("Database validation", details="Database recreated due to incompatibility")

    def _check_pending_load(self) -> None:
        benchmark = self._current_benchmark()
        if benchmark is not None:
            self._check_load_source(benchmark)

    def _existence_check_failed(self, error: Exception) -> bool:
        if self.force_recreate and self.drop_unrelated_tables:
            return True
        failure = f"Could not check whether database '{self._server_database_name()}' exists: {error}. "
        if self._database_removed:
            raise RuntimeError(f"{failure}Fix the problem and re-run.") from error
        if not self.force_recreate:
            raise RuntimeError(f"{failure}It was left unchanged. Fix the problem and re-run.") from error
        raise RuntimeError(
            f"{failure}It was left unchanged. Fix the problem and re-run{self._replacement_advice('replace it')}"
        ) from error

    def _require_disposable_uninspectable_file(self, path: str | Path, db_info: str, error: Exception) -> None:
        if _in_benchmark_runs_dir(path):
            self.logger.warning(f"Could not inspect {db_info} ({error}); deleting it as --force requests")
            return
        raise RuntimeError(
            f"Could not inspect {db_info}: {error}. It is outside the BenchBox output directory, so it was left "
            "unchanged. Delete the file yourself, or re-run with --force datagen "
            "--platform-option drop_unrelated_tables=true."
        ) from error

    def _refuse_forced_recreate_over_unrelated_tables(
        self, is_file_based: Any, db_path: str | None, db_info: str, **connection_config
    ) -> None:
        if self.drop_unrelated_tables or (self.resets_tables_in_place and not is_file_based):
            return
        try:
            foreign = self.find_unrelated_objects(**connection_config)
        except Exception as e:
            if is_file_based:
                self._require_disposable_uninspectable_file(db_path, db_info, e)
                return
            raise RuntimeError(
                f"Could not check which tables database {db_info} holds: {e}. "
                f"It was left unchanged. Fix the problem and re-run{self._replacement_advice('replace it')}"
            ) from e
        self._refuse_to_delete_unrelated_tables(foreign)

    def _refuse_to_delete_unrelated_tables(self, tables: tuple[str, ...]) -> None:
        if tables and not self.drop_unrelated_tables:
            raise RuntimeError(self._unrelated_tables_refusal(tables))

    @staticmethod
    def _first_names(tables: tuple[str, ...]) -> str:
        return ", ".join(tables[:10]) + (f" and {len(tables) - 10} more" if len(tables) > 10 else "")

    def _unrelated_tables_refusal(self, tables: tuple[str, ...]) -> str:
        remedy = (
            self.manual_drop_hint + "."
            if self.manual_drop_hint
            else "Remove them yourself, or re-run with --force datagen --platform-option drop_unrelated_tables=true "
            "to delete everything."
        )
        return (
            f"refusing to drop the database: it holds objects that do not belong to this benchmark "
            f"({self._first_names(tables)}), and recreating it would delete them. {remedy}"
        )

    def _needs_replacing(self, validation_result: Any, db_info: str, is_file_based: Any) -> bool:
        if getattr(self, "table_mode", "native") == "external":
            reason = "external tables are replaced one at a time"
        elif is_file_based or getattr(validation_result, "holds_tables", True) is not False:
            return True
        else:
            reason = "it holds no tables to replace"
        self._check_pending_load()
        self.database_was_reused = False
        self.log_verbose(f"Loading into existing database {db_info}: {reason}")
        self.log_operation_complete("Database validation", details="Existing database kept for loading")
        return False

    def _rebuild_loss_warning(self, validation_result: Any) -> str:
        unrelated = getattr(validation_result, "foreign_tables", None)
        if not isinstance(unrelated, tuple) or not unrelated or self.manual_drop_hint or self.resets_tables_in_place:
            return ""
        return (
            f" That option would also delete objects that do not belong to this benchmark: "
            f"{self._first_names(unrelated)}."
        )

    def _refuse_unsafe_replacement(self, validation_result: Any, db_info: str) -> None:
        check_error = getattr(validation_result, "check_error", None)
        if isinstance(check_error, str):
            raise RuntimeError(
                f"Could not check existing database {db_info}: {check_error}. "
                "BenchBox will not drop a database it could not inspect. Fix the problem and re-run"
                f"{self._replacement_advice('replace it')}{self._rebuild_loss_warning(validation_result)}"
            )
        issue = getattr(validation_result, "object_type_issue", None)
        if isinstance(issue, str):
            mode = "an external" if getattr(self, "table_mode", "native") == "external" else "a native"
            raise RuntimeError(
                f"Existing database {db_info} cannot be used for {mode} run. {issue}. "
                "BenchBox will not drop or replace it. Use another database or schema, or remove those objects"
                f"{self._replacement_advice('recreate it')}{self._rebuild_loss_warning(validation_result)}"
            )
        extra_rows = getattr(validation_result, "extra_rows", None)
        complete_refresh = (
            getattr(validation_result, "refreshed", False) is True and validation_result.tables_valid is True
        )
        if isinstance(extra_rows, tuple) and not complete_refresh:
            self._refuse_excess_rows(extra_rows, db_info, validation_result)

    def _check_stored_rows(self, connection: Any, tables: set[str]) -> None:
        from benchbox.platforms.base.validation import benchmark_scale, excess_rows, row_count_strategy

        if not tables or self.force_recreate or getattr(self, "table_mode", "native") == "external":
            return
        benchmark = self._current_benchmark()
        scale = benchmark_scale(benchmark, self)
        if scale is None:
            return
        strategy = row_count_strategy(benchmark, scale)
        extra = []
        for table in sorted(tables):
            bounds = strategy.get_expected_range(table)
            if bounds is None:
                continue
            try:
                rows = self.get_table_row_count(connection, table)
            except Exception as e:
                raise RuntimeError(f"Could not count the rows in table {table}: {e}. Nothing was changed.") from e
            if rows > bounds[1]:
                extra.append(excess_rows(table, rows, bounds[1]))
        self._refuse_excess_rows(tuple(extra), f"'{self._server_database_name()}'")

    def _warn_before_rebuild(self, target: str, reason: str) -> None:
        self.logger.warning(
            f"Deleting and reloading {target}, because {reason}. Any rows that BenchBox did not load into it are lost."
        )

    def _refuse_excess_rows(self, extra_rows: tuple[str, ...], db_info: str, validation_result: Any = None) -> None:
        if extra_rows and getattr(self, "table_mode", "native") != "external":
            raise RuntimeError(
                f"Existing database {db_info} holds more rows than this run loads: {', '.join(extra_rows)}. "
                "They were added after BenchBox loaded it, or they come from a run at a larger scale. BenchBox will "
                "not rebuild the database, because that would delete them. Nothing was changed. Use another database"
                f"{self._replacement_advice('delete and rebuild it')}{self._rebuild_loss_warning(validation_result)}"
            )

    def _clear_stale_refresh_marker(self, **connection_config) -> None:
        from benchbox.core.tuning.metadata import TuningMetadataManager

        if getattr(self, "supports_refresh_functions", False) is not True or getattr(
            self, "_validating_database", False
        ):
            return
        if self.tuning_metadata_unsupported_reason() is not None:
            return
        try:
            TuningMetadataManager(self, connection_config=connection_config).clear_refresh_marker()
        except Exception as exc:
            self.logger.warning(f"Could not clear the stale refresh marker: {exc}")

    def _require_unrefreshed_managed_database(self, **connection_config) -> None:
        from benchbox.core.tuning.metadata import TuningMetadataManager

        if getattr(self, "supports_refresh_functions", False) is not True or getattr(
            self, "_validating_database", False
        ):
            return
        if self.tuning_metadata_unsupported_reason() is not None:
            return
        manager = TuningMetadataManager(self, connection_config=connection_config)
        if manager.has_refresh_marker():
            raise RuntimeError(
                "Refusing to reuse the managed database: refresh functions or data maintenance modified it in an "
                "earlier run, so its rows no longer match the generated data. BenchBox does not drop managed "
                "databases; reset the benchmark tables yourself and re-run."
            )

    def _require_recreatable_refreshed_database(self, is_file_based: bool, db_path: str | None, db_info: str) -> None:
        if is_file_based and db_path and _in_benchmark_runs_dir(db_path):
            self.logger.warning(f"⚠️ Recreating {db_info}: it was modified by refresh functions or data maintenance")
            return
        raise RuntimeError(
            f"Refusing to reuse or recreate database {db_info}: refresh functions or data maintenance modified it in an "
            "earlier run, or that could not be ruled out, and it is outside the BenchBox output directory so "
            "BenchBox will not delete it. "
            f"Delete or reset it yourself{self._replacement_advice('recreate it')}"
        )

    def _remove_database(
        self, is_file_based: bool, db_path: str, *, foreign_tables: tuple[str, ...] = (), **connection_config
    ) -> None:
        try:
            may_remove = self.force_recreate or self.may_delete_database(**connection_config)
            if may_remove and not self.force_recreate and (self.resets_tables_in_place or not foreign_tables):
                self._warn_before_rebuild(
                    str(db_path) if is_file_based else self._server_database_name(**connection_config),
                    "of the problems listed above",
                )
            if may_remove and not is_file_based and self.reset_database_in_place(**connection_config):
                self._database_removed = True
                self.logger.warning("Reset the existing tables in place; the database was kept for reload")
            elif self.resets_tables_in_place and not may_remove:
                self._refuse_to_replace(self._existing_benchmark_tables(**connection_config), **connection_config)
                self._forget_records_of_missing_tables(**connection_config)
                self.log_verbose("The database holds none of this benchmark's tables, so nothing in it is reset")
            elif foreign_tables:
                raise RuntimeError(self._unrelated_tables_refusal(foreign_tables))
            elif not may_remove:
                name = self._server_database_name(**connection_config)
                target, reason, alternative = (
                    (db_path, "it has no BenchBox marker", "path")
                    if is_file_based
                    else (f"database '{name}'", _NO_SERVER_MARKER, "name")
                )
                raise RuntimeError(
                    f"refusing to delete {target}: {reason}, so BenchBox cannot tell that it "
                    f"made this database. It was left unchanged. Use another database {alternative}"
                    f"{self._replacement_advice('delete and rebuild it')}"
                )
            elif is_file_based:
                db_path_obj = Path(db_path)
                if db_path_obj.is_file():
                    db_path_obj.unlink()
                    self.logger.warning(f"Deleted database file: {db_path_obj}")
                elif db_path_obj.is_dir():
                    import shutil

                    shutil.rmtree(db_path_obj)
                    self.logger.warning(f"Deleted database directory: {db_path_obj}")
                else:
                    self.logger.warning("Database path exists but is neither file nor directory")
            else:
                self.drop_database(**connection_config)
                self._database_removed = True
                self.logger.warning("Dropped database")
        except Exception as e:
            self.logger.error(f"Failed to remove database: {e}")
            raise RuntimeError(f"Could not remove existing database: {e}") from e

    def write_database_marker(self, connection: Any, *, commit_marker: bool = True, defer: bool = False) -> None:
        if self.dry_run or getattr(self, "dry_run_mode", False):
            return
        if self.database_marker_write_sql:
            if self._is_marked_or_empty(connection):
                connection.execute(self.database_marker_write_sql)
        elif (
            (self.marks_server_database or self.guards_unmarked_tables)
            and getattr(self, "table_mode", "native") != "external"
            and not self._cannot_mark_managed_database()
        ):
            self._mark_new_server_database(connection, commit_marker=commit_marker, defer=defer)

    def _mark_new_server_database(self, connection: Any, *, commit_marker: bool, defer: bool) -> None:
        self._create_database_container(connection)
        try:
            existing = {name.lower() for name in self._get_existing_tables(connection)}
        except Exception as e:
            raise RuntimeError(
                f"Could not check which tables database '{self._server_database_name()}' holds: {e}. "
                "BenchBox will not load into a database it could not inspect."
            ) from e
        if DATABASE_MARKER in existing or self._marker_is_pending(connection):
            if self.checks_rows_before_replacement:
                occupied = self._tables_of_this_benchmark(existing)
                self._check_stored_rows(connection, occupied)
                if occupied:
                    self._warn_before_rebuild(
                        f"tables {', '.join(sorted(occupied))}", "the adapter reloads these tables"
                    )
            return
        if not self.force_recreate:
            self._refuse_to_replace(self._tables_of_this_benchmark(existing))
        marked = False
        try:
            if (
                self.marks_server_database
                and not self._unrelated_tables(existing)
                and not self.unlisted_objects_in_database(connection)
            ):
                raw = self._raw_schema_connection(connection)
                namespace = self._creation_target(raw)
                if not defer:
                    self._publish_server_marker(raw, commit_marker)
                self._new_marker_connection = raw
                self._new_marker_namespace = namespace
                self._deferred_marker = defer
                self._pending_marker_commit = commit_marker
                marked = True
        except Exception as e:
            self.logger.debug(f"Could not mark the database: {e}")
        if not marked:
            self._warn_unmarked_database()

    def _drop_leftover_records(self, connection: Any) -> None:
        if (
            self.is_dry_run
            or not (self.marks_server_database or self.guards_unmarked_tables)
            or self.resets_tables_in_place
            or getattr(self, "table_mode", "native") == "external"
            or getattr(self, "skip_database_management", False)
        ):
            return
        existing = {name.lower() for name in self._get_existing_tables(connection)}
        if not existing or not existing <= BOOKKEEPING_TABLES - {DATABASE_MARKER}:
            return
        if unlisted := self.unlisted_objects_in_database(connection):
            records = ", ".join(sorted(existing))
            raise RuntimeError(
                f"Database '{self._server_database_name()}' holds BenchBox records ({records}) but none of the tables "
                f"they describe, and it also holds {', '.join(sorted(unlisted)[:5])}. BenchBox will not load into it, "
                f"because the old records could describe the new tables. Nothing was changed. Drop {records} yourself, "
                f"or use another database or schema{self._replacement_advice('recreate it')}"
            )
        for name in sorted(existing):
            self._drop_bookkeeping_table(connection, name)

    def _drop_bookkeeping_table(self, connection: Any, name: str) -> None:
        from benchbox.core.tuning.metadata import TuningMetadataManager

        if schema := self._marker_table_schema():
            name = f"{schema}.{name}"
        TuningMetadataManager(self, connection=connection)._create_table(f"DROP TABLE IF EXISTS {name}")

    def _warn_unmarked_database(self) -> None:
        self.logger.warning(
            "Could not mark this database as made by BenchBox. If this load is interrupted, the next run "
            "will not replace its tables. In that case use another database name"
            f"{self._replacement_advice('replace them')}"
        )

    def _replacement_advice(self, action: str) -> str:
        if self.manual_drop_hint:
            return f", or remove this database yourself first. {self.manual_drop_hint}."
        if self.resets_tables_in_place:
            return f", or re-run with --force datagen to {action}."
        return (
            f", or re-run with --force datagen to {action} (add --platform-option drop_unrelated_tables=true "
            "if it holds other tables or cannot be inspected)."
        )

    def _tables_of_this_benchmark(self, existing: set[str]) -> set[str]:
        return (existing - BOOKKEEPING_TABLES) & (created_table_names(self._current_benchmark()) or existing)

    def _clear_tuning_records_statements(
        self, qualified_name: str, existing: set[str], *, reset_tables: set[str] | None = None
    ) -> list[str]:
        from benchbox.core.tuning.metadata import TuningMetadataManager

        if reset_tables is None:
            reset_tables = self._tables_to_reset()
        if kept_tables := existing - BOOKKEEPING_TABLES - reset_tables:
            return TuningMetadataManager(self).forget_tunings_statements(qualified_name, reset_tables, kept_tables)
        return [f"TRUNCATE TABLE {qualified_name}"]

    def _unrelated_tables(self, existing: set[str]) -> set[str]:
        return existing - BOOKKEEPING_TABLES - created_table_names(self._current_benchmark())

    def _existing_benchmark_tables(self, **connection_config) -> set[str]:
        from benchbox.platforms.base.validation import ConnectionValidator

        with ConnectionValidator(self, connection_config).create_temporary_connection() as connection:
            return self._tables_of_this_benchmark({name.lower() for name in self._get_existing_tables(connection)})

    def _refuse_to_replace(self, tables: set[str], **connection_config) -> None:
        if not tables:
            return
        action = "replace only these tables" if self.resets_tables_in_place else "drop the whole database"
        raise RuntimeError(
            f"refusing to replace table(s) {', '.join(sorted(tables))} in database "
            f"'{self._server_database_name(**connection_config)}': {_NO_SERVER_MARKER}, so BenchBox cannot tell "
            f"that it made them, and will not replace them or add rows to them. They were left unchanged. "
            f"Use another database name{self._replacement_advice(action)}"
        )

    def claim_database_for_schema(self, benchmark: Any, connection: Any, *, commit_marker: bool = True) -> None:
        previous = getattr(self, "benchmark_instance", None)
        self.benchmark_instance = benchmark
        try:
            self.write_database_marker(connection, commit_marker=commit_marker, defer=True)
            unmarked_mode = getattr(self, "table_mode", "native") == "external" or self._cannot_mark_managed_database()
            if unmarked_mode:
                self.require_ownership_to_load(benchmark, connection)
        finally:
            self.benchmark_instance = previous

    def _cannot_mark_managed_database(self) -> bool:
        return getattr(self, "skip_database_management", False) and not self.marks_managed_database

    def require_ownership_to_load(self, benchmark: Any, connection: Any, tables: Iterable[str] = ()) -> None:
        if self.is_dry_run or self.force_recreate:
            return
        previous = getattr(self, "benchmark_instance", None)
        self.benchmark_instance = benchmark
        try:
            self._scope_created_tables(connection)
            sources = {name.strip('"`[]').lower() for name in tables}
            existing = {name.lower() for name in self._get_existing_tables(connection)}
            self._refuse_loads_written_elsewhere(connection, sources | created_table_names(benchmark), existing)
            targets = self._tables_of_this_benchmark(existing) | (existing & sources) - BOOKKEEPING_TABLES
            self._require_proof(connection, targets, existing)
        finally:
            self.benchmark_instance = previous

    def _refuse_loads_written_elsewhere(self, connection: Any, names: set[str], existing: set[str]) -> None:
        return None

    def _refuse_upload_elsewhere(self, connection: Any, names: set[str], method: str) -> None:
        current = self._creation_target(connection)[:1]
        if current not in ((), ("",), (self.database,)):
            self._refuse_elsewhere(
                names, f"{method} writes to database '{self.database}' but the connection is in '{current[0]}'"
            )

    def _refuse_elsewhere(self, names: set[str], reason: str) -> None:
        if names:
            raise RuntimeError(
                f"refusing to load table(s) {', '.join(sorted(names))} because {reason}. BenchBox will not add rows "
                "to a table it cannot check. Nothing was changed."
            )

    def _creation_target(self, connection: Any) -> tuple[str, ...]:
        if self.creation_target_sql is not None:
            return self._query_creation_target(connection, self.creation_target_sql)
        return tuple(str(getattr(self, key, "")) for key in ("project_id", "dataset_id", "database", "schema"))

    @staticmethod
    def _query_creation_target(connection: Any, sql: str) -> tuple[str, ...]:
        cursor = connection.cursor()
        try:
            cursor.execute(sql)
            row = cursor.fetchone()
            if isinstance(row, (tuple, list)) and all(isinstance(value, str) for value in row):
                return tuple(row)
            return ()
        finally:
            cursor.close()

    @staticmethod
    def _raw_schema_connection(connection: Any) -> Any:
        from benchbox.core.tuning.applied_ledger import RecordingConnection
        from benchbox.platforms.base.connection_wrappers import PlatformAdapterConnection

        while isinstance(connection, (RecordingConnection, PlatformAdapterConnection)):
            connection = connection._conn if isinstance(connection, RecordingConnection) else connection.connection
        return connection

    def _scope_created_tables(self, connection: Any) -> None:
        connection = self._raw_schema_connection(connection)
        namespace = self._creation_target(connection)
        if self._creation_connection is not connection or self._creation_namespace != namespace:
            self._session_created_tables = frozenset()
            self._creation_connection = connection
            self._creation_namespace = namespace

    def tables_before_create(self, connection: Any, statements: Iterable[str]) -> set[str] | None:
        matches = (_CREATED_TABLE_RE.match(split_leading_sql_comments(sql)[1].lstrip()) for sql in statements)
        if self.is_dry_run or not any(match and match[1] for match in matches):
            return None
        return {name.lower() for name in self._get_existing_tables(self._raw_schema_connection(connection))}

    def remember_created_table(
        self, statement: str, *, created: Callable[[], bool] | None = None, before: set[str] | None = None
    ) -> str | None:
        match = _CREATED_TABLE_RE.match(split_leading_sql_comments(statement)[1].lstrip())
        if match and (
            not match[1]
            or (created is not None and created())
            or (before is not None and match[2].lower() not in before)
        ):
            self.remember_created_table_name(match[2])
            return match[2]
        return None

    def remember_created_table_name(self, name: str) -> None:
        if self._creation_namespace:
            self._session_created_tables |= {name.lower()}

    def require_ownership(self, connection: Any, table_names: Iterable[str], existing: set[str] | None = None) -> None:
        if getattr(self, "force_recreate", False):
            return
        if self._session_created_tables:
            self._scope_created_tables(connection)
        self._require_proof(connection, table_names, existing)

    def _require_proof(self, connection: Any, table_names: Iterable[str], existing: set[str] | None) -> None:
        unproven = {name.strip('"`').lower() for name in table_names} - self._session_created_tables
        if not unproven:
            return
        if existing is None:
            existing = {name.lower() for name in self._get_existing_tables(connection)}
        if self._marker_is_pending(connection) or not self._proves_ownership(connection, existing):
            self._refuse_to_replace(unproven)

    def _marker_is_pending(self, connection: Any) -> bool:
        raw = self._raw_schema_connection(connection)
        return (
            raw is not None
            and self._new_marker_connection is raw
            and self._new_marker_namespace == self._creation_target(raw)
        )

    @staticmethod
    def schema_statements(statements: Iterable[str], *, replace: bool = False) -> list[str]:
        selected = []
        for statement in statements:
            prefix, sql = split_leading_sql_comments(statement)
            if not sql.strip():
                continue
            if not replace:
                if re.match(r"\s*(?:DROP|TRUNCATE)\b", sql, flags=re.IGNORECASE):
                    continue
                sql = re.sub(
                    r"^(\s*CREATE)(?:\s+OR\s+REPLACE)?(\s+(?:EXTERNAL\s+)?TABLE\b)(?:\s+IF\s+NOT\s+EXISTS\b)?",
                    r"\1\2",
                    sql,
                    flags=re.IGNORECASE,
                )
            selected.append(prefix + sql)
        return selected

    def nonreplacing_schema_sql(self, sql: str, dialect: str) -> str:
        from benchbox.utils.dialect_utils import split_sql_statements

        return ";\n".join(self.schema_statements(split_sql_statements(sql, dialect)))

    def may_replace_schema_tables(self, connection: Any) -> bool:
        if self.force_recreate:
            return True
        if self.is_dry_run or self._marker_is_pending(connection):
            return False
        return DATABASE_MARKER in {name.lower() for name in self._get_existing_tables(connection)}

    def _publish_server_marker(self, connection: Any, should_commit: bool) -> None:
        from benchbox.core.tuning.metadata import TuningMetadataManager

        TuningMetadataManager(self, connection=connection).create_marker_table(
            DATABASE_MARKER, schema=self._marker_table_schema()
        )
        if should_commit:
            self._commit_if_supported(connection)

    def _finish_pending_marker(
        self, connection: Any, *, should_commit: bool = True, transaction: Callable[[], Any] | None = None
    ) -> None:
        if self._marker_is_pending(connection):
            if self._deferred_marker:
                try:
                    from contextlib import nullcontext

                    with transaction() if transaction is not None else nullcontext():
                        self._publish_server_marker(
                            self._raw_schema_connection(connection), should_commit and self._pending_marker_commit
                        )
                except Exception as error:
                    self.logger.debug(f"Could not mark the database: {error}")
                    self._warn_unmarked_database()
            self._new_marker_connection = None

    def _discard_pending_marker(self, connection: Any) -> None:
        if self._deferred_marker:
            if self._new_marker_connection is self._raw_schema_connection(connection):
                self._new_marker_connection = None
            return
        if not self._marker_is_pending(connection):
            return
        self._drop_bookkeeping_table(connection, DATABASE_MARKER)
        self._new_marker_connection = None

    def require_ownership_to_drop(self, connection: Any, table_name: str, existing: set[str] | None = None) -> None:
        self.require_ownership(connection, (table_name,), existing)

    def require_ownership_to_overwrite(self, connection: Any, table_names: Iterable[str]) -> None:
        if self.is_dry_run or self.force_recreate:
            return
        existing = {name.lower() for name in self._get_existing_tables(connection)}
        self.require_ownership(connection, table_names, existing)

    @staticmethod
    def _commit_if_supported(connection: Any) -> None:
        if getattr(connection, "autocommit", False) is True:
            return
        commit = getattr(connection, "commit", None) or getattr(getattr(connection, "connection", None), "commit", None)
        if callable(commit):
            commit()

    def _is_marked_or_empty(self, connection: Any) -> bool:
        if not self.database_marker_replaceable_sql:
            return False
        result = connection.execute(self.database_marker_replaceable_sql)
        rows = result if isinstance(result, list) else result.fetchall()
        return bool(rows[0][0])

    def _proves_ownership(self, connection: Any, existing: set[str]) -> bool:
        signs = BOOKKEEPING_TABLES if self.database_marker_replaceable_sql else {DATABASE_MARKER}
        return not signs.isdisjoint(existing) or self._is_marked_or_empty(connection)

    def may_delete_database(self, **connection_config) -> bool:
        from benchbox.platforms.base.validation import ConnectionValidator

        with ConnectionValidator(self, connection_config).create_temporary_connection() as connection:
            return self._proves_ownership(connection, {name.lower() for name in self._get_existing_tables(connection)})

    def find_unrelated_objects(self, **connection_config) -> tuple[str, ...]:
        from benchbox.platforms.base.validation import DatabaseValidator

        return DatabaseValidator(self, connection_config).find_unrelated_tables()

    def _server_database_name(self, **connection_config) -> str:
        for key in ("database", "schema", "dataset_id"):
            if name := connection_config.get(key) or getattr(self, key, None):
                return str(name)
        return "default"

    def reset_database_in_place(self, **connection_config) -> bool:
        return False

    def _create_database_container(self, connection: Any) -> None:
        return None

    def _marker_table_schema(self) -> str | None:
        return None

    def _current_benchmark(self) -> Any:
        return getattr(self, "benchmark_instance", None) or getattr(self, "benchmark", None)

    def _forget_records_of_missing_tables(self, **connection_config) -> None:
        from benchbox.core.tuning.metadata import TuningMetadataManager

        manager = TuningMetadataManager(self, connection_config=connection_config)
        tuned = manager.load_tunings() is not None and manager.tuned_records_apply_to_this_benchmark()
        if manager.last_load_error:
            raise RuntimeError(f"Could not read the tuning records: {manager.last_load_error}")
        if tuned or manager.has_refresh_marker():
            self.reset_database_in_place(**connection_config)

    def _tables_to_reset(self) -> set[str]:
        names = created_table_names(self._current_benchmark())
        if not names:
            raise RuntimeError(
                "cannot tell which tables belong to this benchmark, so none are removed from a database "
                "that other benchmarks may share"
            )
        return names

    def unlisted_objects_in_database(self, connection: Any) -> list[str]:
        return []

    def fail_closed_on_force_recreate(self, *, platform_label: str, database: str | None, manual_hint: str) -> None:
        if not getattr(self, "force_recreate", False):
            return
        if getattr(self, "dry_run", False) or getattr(self, "dry_run_mode", False):
            self.log_verbose(f"--force datagen has no automatic drop on {platform_label} (dry run: nothing to drop)")
            return
        name = database or "default"
        raise RuntimeError(
            f"{platform_label} does not support --force datagen (--platform-option force_recreate=true): BenchBox "
            f"cannot drop database '{name}' automatically. {manual_hint} "
            "Then re-run without --force datagen or force_recreate=true."
        )

    def drop_database(self, **connection_config) -> None:
        raise NotImplementedError("drop_database not implemented for this platform")
