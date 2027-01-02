from __future__ import annotations

import ipaddress
import re
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from benchbox.core.benchmark_mixins import CursorValidationQueryExecutionMixin
from benchbox.core.manifest.file_headers import table_file_headers
from benchbox.core.results.platform_timing import StatementTiming, is_throughput_stream_active
from benchbox.core.results.timer_scope import TIMING_METHOD_QUERY_ONLY, RequestLedger, outside_query_timer
from benchbox.platforms.base.data_loading import resolve_adapter_data_source
from benchbox.platforms.base.external_table_mixin import HiveExternalTableMixin
from benchbox.platforms.cloud_shared import split_leading_sql_comments
from benchbox.platforms.presto_trino_bulk import BulkLoadSettings, bulk_load_table, remove_stage_root
from benchbox.platforms.presto_trino_utils import (
    fetch_columns,
    load_file_batches,
    load_table_folder,
    normalize_existing_files,
    show_tables_lower,
    validate_catalog_exists,
)
from benchbox.utils.clock import elapsed_seconds, mono_time

from .base import PlatformAdapter

_RUNTIME_QUERY_ID = re.compile(r"[A-Za-z0-9_]+")
_RUNTIME_QUERIES_BUDGET_SECONDS = 5.0
_RUNTIME_QUERIES_POLL_SECONDS = 0.25

_UNQUALIFIED_TARGET_RE = re.compile(
    r"\s*(?:(?:CREATE(?:\s+OR\s+REPLACE)?|DROP|ALTER|TRUNCATE)\s+TABLE\s+(?:IF\s+(?:NOT\s+)?EXISTS\s+)?"
    r"|COMMENT\s+ON\s+TABLE\s+|ANALYZE\s+|INSERT\s+INTO\s+|DELETE\s+FROM\s+)"
    r'(?=[\w"])(?!IF\s|(?:\w+|"[^"]+")\.)',
    re.IGNORECASE,
)


def _in_schema(statement: str, schema: str) -> str:
    comments, sql = split_leading_sql_comments(statement)
    match = _UNQUALIFIED_TARGET_RE.match(sql)
    return f"{comments}{sql[: match.end()]}{schema}.{sql[match.end() :]}" if match else statement


class PrestoTrinoAdapterBase(CursorValidationQueryExecutionMixin, HiveExternalTableMixin, PlatformAdapter):
    connection_target_keys = ("host", "port", "catalog", "schema")
    column_types_sql = "DESCRIBE {table}"
    platform_key = ""
    platform_log_name = ""
    local_start_hint = ""
    unavailable_catalog_marker = ""
    default_username = ""
    default_table_format = "memory"
    table_format_choices = ("memory",)
    target_dialect = ""
    default_service_port = 8080
    uses_client_source = False
    from_config_optional_fields = (
        "http_scheme",
        "verify_ssl",
        "ssl_cert_path",
        "session_properties",
        "query_timeout",
        "disable_result_cache",
        "table_format",
        "staging_root",
        "source_catalog",
    )
    bulk_native_compression: frozenset[str] = frozenset({".gz"})
    bulk_null_format_property: str | None = "null_format"
    bulk_field_delimiter_property: str = "textfile_field_separator"
    _values_fallback_warned = False
    extra_config_defaults: dict[str, Any] = {}
    olap_session_settings: tuple[str, ...] = ()
    memory_error_markers = ("MEMORY_LIMIT_EXCEEDED",)
    persistent_catalog_hint = "hive, iceberg, or delta catalogs"
    info_platform_name = ""
    include_dialect_in_info = False
    include_session_properties_in_info = False
    include_client_source_in_info = False
    set_engine_version_info = False
    use_version_fallback = False
    default_display_name = ""
    default_driver_package = ""
    platform_config_fields: tuple[str, ...] = ()
    common_platform_config_fields = (
        "host",
        "port",
        "catalog",
        "username",
        "password",
        "http_scheme",
        "verify_ssl",
        "ssl_cert_path",
        "session_properties",
        "query_timeout",
        "table_format",
        "staging_root",
        "schema",
    )
    supported_tuning_type_names: tuple[str, ...] = ()
    driver_module_attr = ""
    timing_method = TIMING_METHOD_QUERY_ONLY
    platform_timing_source = "system.runtime.queries"
    platform_timing_definition = "includes_fetch"
    platform_history_deferrable = False
    runtime_planning_column = "planning_time_ms"

    def _init_connection_config(self, config: dict[str, Any]) -> None:
        self._dialect = self.target_dialect
        self.host = config.get("host") or "localhost"
        self.port = config.get("port") if config.get("port") is not None else 8080
        self.catalog = config.get("catalog")
        self.schema = config.get("schema") or "default"
        self.username = config.get("username") or config.get("user") or self.default_username
        self.password = config.get("password")
        self.http_scheme = config.get("http_scheme") or ("https" if self.password else "http")
        self.verify_ssl = config.get("verify_ssl") if config.get("verify_ssl") is not None else True
        self.ssl_cert_path = config.get("ssl_cert_path")
        self.session_properties = config.get("session_properties") or {}
        self._catalog_was_auto_selected = False
        self.query_timeout = config.get("query_timeout") if config.get("query_timeout") is not None else 0
        self.disable_result_cache = config.get("disable_result_cache", True)
        self.table_format = config.get("table_format") or self.default_table_format
        self.staging_root = config.get("staging_root")
        self.source_catalog = config.get("source_catalog")
        if self.uses_client_source:
            self.source = config.get("source") or "BenchBox"
        for attr, default in self.extra_config_defaults.items():
            setattr(self, attr, config.get(attr, default))

    @classmethod
    def add_cli_arguments(cls, parser) -> None:
        group = parser.add_argument_group(f"{cls.platform_log_name} Arguments")
        group.add_argument(
            "--host", type=str, default="localhost", help=f"{cls.platform_log_name} coordinator hostname"
        )
        group.add_argument("--port", type=int, default=8080, help=f"{cls.platform_log_name} coordinator port")
        group.add_argument("--catalog", type=str, help="Catalog for queries (e.g., hive, iceberg)")
        group.add_argument("--schema", type=str, default="default", help="Default schema within the catalog")
        group.add_argument("--username", type=str, default=cls.default_username, help="Username for authentication")
        group.add_argument("--password", type=str, help="Password for basic authentication")
        group.add_argument(
            "--http-scheme", type=str, choices=["http", "https"], help="HTTP scheme (auto-detected based on password)"
        )
        group.add_argument(
            "--table-format",
            type=str,
            choices=list(cls.table_format_choices),
            default=cls.default_table_format,
            help="Table format for creating benchmark tables",
        )

    @classmethod
    def from_config(cls, config: dict[str, Any]):
        from benchbox.platforms.base.config_utils import build_adapter_config

        return cls(
            **build_adapter_config(
                config,
                platform=cls.platform_key,
                generated_key="schema",
                fields=("host", "port", "catalog", "username", "password", *cls.from_config_optional_fields),
            )
        )

    def get_target_dialect(self) -> str:
        return self.target_dialect

    @classmethod
    def build_platform_config(cls, platform: str, options: dict[str, Any], overrides: dict[str, Any], info: Any) -> Any:
        from benchbox.platforms.base.config_utils import build_platform_config

        return build_platform_config(
            platform_type=cls.platform_key,
            credential_key=cls.platform_key,
            default_display_name=cls.default_display_name,
            default_driver_package=cls.default_driver_package,
            platform_fields=list(cls.platform_config_fields),
            options=options,
            overrides=overrides,
            info=info,
        )

    def _client_library_version(self) -> str | None:
        module = getattr(sys.modules.get(self.__module__), self.driver_module_attr, None)
        return getattr(module, "__version__", None) if module else None

    def get_platform_info(self, connection: Any = None) -> dict[str, Any]:
        configuration: dict[str, Any] = {
            "catalog": self.catalog,
            "schema": self.schema,
            "http_scheme": self.http_scheme,
            "table_format": self.table_format,
            "result_cache_disabled": self.disable_result_cache,
        }
        if self.include_session_properties_in_info:
            configuration["session_properties"] = dict(self.session_properties) if self.session_properties else {}
        if self.include_client_source_in_info:
            configuration["client_source"] = self.source

        platform_info = {
            "platform_type": self.platform_key,
            "platform_name": self.info_platform_name or self.platform_log_name,
            "connection_mode": "remote",
            "host": self.host,
            "port": self.port,
            "configuration": configuration,
            "client_library_version": self._client_library_version(),
        }
        if self.include_dialect_in_info:
            platform_info["dialect"] = self.target_dialect

        if not connection:
            platform_info["platform_version"] = None
            return platform_info

        cursor = None
        try:
            cursor = connection.cursor()
            try:
                cursor.execute("SELECT node_version FROM system.runtime.nodes WHERE coordinator = true LIMIT 1")
                result = cursor.fetchone()
                platform_info["platform_version"] = result[0] if result else None
            except Exception as primary_error:
                self.logger.debug(f"Primary {self.platform_log_name} version query failed: {primary_error}")
                platform_info["platform_version"] = None

            if self.use_version_fallback and platform_info.get("platform_version") is None:
                try:
                    cursor.execute("SELECT version()")
                    result = cursor.fetchone()
                    platform_info["platform_version"] = result[0] if result else None
                except Exception as fallback_error:
                    self.logger.debug(f"Fallback {self.platform_log_name} version query failed: {fallback_error}")

            if self.set_engine_version_info:
                platform_info["engine_version"] = platform_info.get("platform_version")
                platform_info["engine_version_source"] = "sql_query"

            try:
                cursor.execute("SELECT count(*) FROM system.runtime.nodes")
                result = cursor.fetchone()
                if result:
                    configuration["node_count"] = result[0]
            except Exception as node_error:
                self.logger.debug(f"Error collecting {self.platform_log_name} node count: {node_error}")

            try:
                cursor.execute("SHOW CATALOGS")
                configuration["available_catalogs"] = [row[0] for row in cursor.fetchall()]
            except Exception as catalog_error:
                self.logger.debug(f"Error collecting {self.platform_log_name} catalogs: {catalog_error}")

        except Exception as e:
            self.logger.debug(f"Error collecting {self.platform_log_name} platform info: {e}")
            if platform_info.get("platform_version") is None:
                platform_info["platform_version"] = None
        finally:
            if cursor:
                cursor.close()

        return platform_info

    def _connect_with_params(self, params: dict[str, Any]) -> Any:
        raise NotImplementedError

    def _catalog_listing_params(self) -> dict[str, Any]:
        params = self._bootstrap_connection_params()
        params["schema"] = "information_schema"
        return params

    def _bootstrap_connection_params(self) -> dict[str, Any]:
        params = self._get_connection_params()
        params.pop("session_properties", None)
        return params

    def _get_available_catalogs(self) -> list[str]:
        try:
            conn = self._connect_with_params(self._catalog_listing_params())
            cursor = conn.cursor()
            try:
                cursor.execute("SHOW CATALOGS")
                return [row[0] for row in cursor.fetchall()]
            finally:
                cursor.close()
                conn.close()
        except Exception as e:
            self.logger.debug(f"Error getting available catalogs: {e}")
            return []

    def _auto_select_catalog(self) -> str | None:
        available = self._get_available_catalogs()
        if not available:
            return None

        usable_catalogs = [catalog for catalog in available if catalog not in {"jmx", "system"}]
        if not usable_catalogs:
            return None

        for catalog in ["hive", "iceberg", "delta", "memory", "tpch"]:
            if catalog in usable_catalogs:
                return catalog
        return usable_catalogs[0]

    def _validate_catalog_exists(self, catalog: str | None) -> str:
        validated_catalog, auto_selected = validate_catalog_exists(
            catalog,
            platform_name=self.platform_log_name,
            auto_select_catalog=self._auto_select_catalog,
            get_available_catalogs=self._get_available_catalogs,
            logger=self.logger,
        )
        if auto_selected:
            self._catalog_was_auto_selected = True
        return validated_catalog

    @staticmethod
    def _server_overrides(connection_config: dict[str, Any]) -> dict[str, Any]:
        return {key: connection_config[key] for key in ("host", "port") if connection_config.get(key)}

    def _drop_target(self, connection_config: dict[str, Any]) -> tuple[str, str]:
        catalog = connection_config.get("catalog")
        schema = connection_config.get("schema")
        if catalog is None:
            catalog = self.catalog
        if schema is None:
            schema = self.schema
        if not self._validate_identifier(catalog) or not self._validate_identifier(schema):
            raise ValueError(f"Invalid catalog or schema identifier: {catalog}.{schema}")
        return catalog, schema

    def check_server_database_exists(self, **connection_config) -> bool:
        try:
            catalog = connection_config.get("catalog") or self.catalog
            schema = connection_config.get("schema") or self.schema
            validated_catalog = self._validate_catalog_exists(catalog)

            if not self.catalog or self._catalog_was_auto_selected:
                self.catalog = validated_catalog
            catalog = validated_catalog

            if not self._validate_identifier(catalog) or not self._validate_identifier(schema):
                self.logger.warning(f"Invalid catalog or schema identifier: {catalog}.{schema}")
                return False

            params = self._bootstrap_connection_params() | self._server_overrides(connection_config)
            params["catalog"] = catalog
            params["schema"] = "information_schema"

            conn = self._connect_with_params(params)
            cursor = conn.cursor()
            try:
                cursor.execute(
                    f"SELECT schema_name FROM information_schema.schemata "
                    f"WHERE catalog_name = '{catalog}' AND schema_name = '{schema}'"
                )
                return cursor.fetchone() is not None
            finally:
                cursor.close()
                conn.close()

        except Exception as e:
            if (
                "ConfigurationError" in type(e).__name__
                or "server is unreachable" in str(e)
                or self.unavailable_catalog_marker in str(e)
            ):
                raise
            self.logger.debug(f"Error checking schema existence: {e}")
            return self._existence_check_failed(e)

    def list_schemas(self, catalog: str) -> list[str]:
        params = self._bootstrap_connection_params()
        params["catalog"] = catalog
        params["schema"] = "information_schema"
        conn = self._connect_with_params(params)
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT schema_name FROM information_schema.schemata")
            return [row[0] for row in cursor.fetchall()]
        finally:
            cursor.close()
            conn.close()

    def _validate_identifier(self, identifier: str) -> bool:
        if not identifier:
            return False
        return bool(re.match(r"^[a-zA-Z_][a-zA-Z0-9_-]*$", identifier)) and len(identifier) <= 128

    def _save_auto_selected_catalog(self) -> None:
        try:
            from benchbox.security.credentials import CredentialManager

            cred_manager = CredentialManager()
            existing = cred_manager.get_platform_credentials(self.platform_key) or {}
            existing["catalog"] = self.catalog
            existing["host"] = self.host
            existing["port"] = self.port

            cred_manager.save_platform_credentials(self.platform_key, existing)
            self.logger.info(
                f"Saved '{self.catalog}' as default catalog for future {self.platform_key} runs. "
                f"Override with --platform-option catalog=<name> or edit ~/.benchbox/credentials.yaml"
            )
        except Exception as e:
            self.logger.debug(f"Could not save credentials: {e}")

    def _is_local_host(self, host: str | None) -> bool:
        if not host:
            return False
        normalized = host.strip().lower()
        if normalized in {"localhost", "127.0.0.1", "::1"}:
            return True
        try:
            return ipaddress.ip_address(normalized).is_loopback
        except ValueError:
            return normalized.endswith(".local")

    def _error_indicates_connection_refused(self, exc: Exception) -> bool:
        message = str(exc).lower()
        return any(
            marker in message
            for marker in [
                "connection refused",
                "failed to establish a new connection",
                "max retries exceeded",
                "errno 61",
                "errno 111",
            ]
        )

    def _build_friendly_connection_error(self, exc: Exception) -> str | None:
        if not self._is_local_host(self.host) or not self._error_indicates_connection_refused(exc):
            return None

        host = self.host or "localhost"
        port = self.port or 8080
        return (
            f"{self.platform_log_name} is not running on {host}:{port}. {self.local_start_hint}"
            " or configure host and port for a running cluster in the platform "
            "configuration before retrying."
        )

    def create_connection(self, **connection_config) -> Any:
        self.log_operation_start(f"{self.platform_log_name} connection")
        self.handle_existing_database(**connection_config)

        params = self._get_connection_params()
        target_schema = params.get("schema", self.schema)
        target_catalog = params.get("catalog", self.catalog)

        if not self.database_was_reused and not self.check_server_database_exists(
            **{**connection_config, "schema": target_schema, "catalog": target_catalog}
        ):
            if target_catalog is None and self.catalog:
                target_catalog = self.catalog
                params["catalog"] = target_catalog
            self.log_verbose(f"Creating schema: {target_catalog}.{target_schema}")
            temp_params = params.copy()
            temp_params.pop("session_properties", None)
            temp_params["schema"] = "information_schema"
            temp_conn = self._connect_with_params(temp_params)
            temp_cursor = temp_conn.cursor()
            try:
                temp_cursor.execute(f"CREATE SCHEMA IF NOT EXISTS {target_catalog}.{target_schema}")
                self.logger.info(f"Created schema {target_catalog}.{target_schema}")
            finally:
                temp_cursor.close()
                temp_conn.close()
        elif target_catalog is None and self.catalog:
            target_catalog = self.catalog
            params["catalog"] = target_catalog

        self.log_very_verbose(
            f"{self.platform_log_name} connection params: host={params.get('host')}, catalog={target_catalog}"
        )

        try:
            connection = self._connect_with_params(params)
            cursor = connection.cursor()
            cursor.execute("SELECT 1")
            cursor.fetchone()
            cursor.close()

            self.logger.info(f"Connected to {self.platform_log_name} coordinator at {params['host']}:{params['port']}")
            if self._catalog_was_auto_selected:
                self._save_auto_selected_catalog()
            self.log_operation_complete(
                f"{self.platform_log_name} connection", details=f"Connected to {params['host']}:{params['port']}"
            )
            return connection

        except Exception as e:
            friendly_message = self._build_friendly_connection_error(e)
            if friendly_message:
                self.logger.error(friendly_message)
                raise RuntimeError(friendly_message) from e
            self.logger.error(f"Failed to connect to {self.platform_log_name}: {e}")
            raise

    ddl_memory_table_formats: tuple[str, ...] = ("memory",)
    ddl_memory_catalog_names: tuple[str, ...] = ()
    ddl_format_property_formats: tuple[str, ...] = ("hive",)
    ddl_no_not_null_formats: tuple[str, ...] = ("hive",)

    def _ddl_options(self) -> dict[str, Any]:
        memory = (
            self.table_format in self.ddl_memory_table_formats or (self.catalog or "") in self.ddl_memory_catalog_names
        )
        with_format = not memory and self.table_format in self.ddl_format_property_formats
        return {
            "strip_primary_keys": True,
            "strip_not_null": memory or self.table_format in self.ddl_no_not_null_formats,
            "table_case": "lower",
            "default_layout": {"format": "PARQUET"} if with_format else None,
        }

    def _load_target(self) -> str | None:
        return f"{self.catalog}.{self.schema}" if self.catalog and self.schema else None

    def _marker_table_schema(self) -> str | None:
        return self._load_target()

    def tuning_metadata_schema(self, connection_config: Mapping[str, Any]) -> str | None:
        catalog = connection_config.get("catalog") or self.catalog
        schema = connection_config.get("schema") or self.schema
        return f"{catalog}.{schema}" if catalog and schema else None

    def _record_primitive_table_created(self, benchmark: Any, connection: Any, table_name: str | None) -> None:
        from benchbox.core.transactional.benchmark_base import TransactionalBenchmarkBase

        target = getattr(benchmark, "_impl", benchmark)
        if isinstance(target, TransactionalBenchmarkBase) and self._load_target():
            raw = self._raw_schema_connection(connection)
            session = getattr(raw, "_client_session", raw)
            namespace = f"{getattr(session, 'catalog', None)}.{getattr(session, 'schema', None)}"
            if namespace.lower() != self._load_target().lower():
                return
        super()._record_primitive_table_created(benchmark, connection, table_name)

    def _get_existing_tables(self, connection: Any) -> list[str]:
        target = self._load_target()
        if target is None:
            return show_tables_lower(connection)
        cursor = connection.cursor()
        try:
            cursor.execute(f"SHOW TABLES FROM {target}")
            return [row[0].lower() for row in cursor.fetchall()]
        finally:
            cursor.close()

    def _schema_ddl(self, schema_sql: str) -> list[str]:
        from benchbox.utils.dialect_utils import translate_ddl

        options = self._ddl_options()
        statements: list[str] = []
        for statement in (part.strip() for part in schema_sql.split(";")):
            if statement:
                statements.extend(translate_ddl(statement, self.get_target_dialect(), **options))
        return statements

    def create_schema(self, benchmark, connection: Any) -> float:
        from benchbox.platforms.presto_trino_utils import execute_schema_statements

        start_time = mono_time()
        self.claim_database_for_schema(benchmark, connection)
        schema_sql = self._create_schema_with_tuning(benchmark, source_dialect=self.get_target_dialect())
        statements = self._schema_ddl(schema_sql)
        if not self.may_replace_schema_tables(connection):
            statements = self.schema_statements(statements)
        if target := self._load_target():
            statements = [_in_schema(statement, target) for statement in statements]
        execute_schema_statements(
            statements=statements,
            connection=connection,
            logger=self.logger,
            extract_table_name=self._extract_table_name,
            log_notice=self.log_notice,
            require_ownership_to_drop=self.require_ownership_to_drop,
            on_created=lambda statement: self._record_primitive_ddl(benchmark, connection, statement),
        )
        return elapsed_seconds(start_time)

    def _resolve_data_files(self, benchmark: Any, data_dir: Path) -> dict[str, Any]:
        return resolve_adapter_data_source(self, benchmark, data_dir).tables

    def _load_table_data(
        self,
        cursor: Any,
        table_name: str,
        file_paths: Any,
        target_catalog: str,
        target_schema: str,
        benchmark: Any | None = None,
        data_source: Any | None = None,
    ) -> tuple[int, int] | None:
        from benchbox.platforms.base.data_loading import resolve_csv_dialect

        if self.requested_table_format in ("delta", "iceberg"):
            paths = file_paths if isinstance(file_paths, list) else [file_paths]
            missing = next((path for path in paths if not Path(path).exists()), None)
            if missing is not None:
                raise FileNotFoundError(f"table folder {missing} does not exist")
        valid_files = normalize_existing_files(file_paths)
        table_name_lower = table_name.lower()

        if not valid_files:
            self.logger.warning(f"Skipping {table_name} - no valid data files")
            return None

        if not self._validate_identifier(table_name_lower):
            self.logger.warning(f"Skipping {table_name} - invalid table identifier")
            return None

        chunk_info = f" from {len(valid_files)} file(s)" if len(valid_files) > 1 else ""
        self.log_verbose(f"Loading data for table: {table_name}{chunk_info}")

        dialect = None
        if data_source is not None and benchmark is not None:
            dialect = resolve_csv_dialect(data_source, table_name, valid_files[0], benchmark)
        file_headers = table_file_headers(data_source, table_name)

        qualified_table = f"{target_catalog}.{target_schema}.{table_name_lower}"
        columns = fetch_columns(cursor, qualified_table)

        if any(path.is_dir() for path in valid_files):
            if self.source_catalog:
                self.logger.warning(f"External-table bulk load skipped for {qualified_table}: it is a table folder")
            rows_loaded = sum(load_table_folder(cursor, path, qualified_table, columns=columns) for path in valid_files)
            return rows_loaded, len(valid_files)

        if self.source_catalog:
            bulk_rows = bulk_load_table(
                cursor,
                settings=BulkLoadSettings(
                    self.source_catalog,
                    self.bulk_native_compression,
                    self.bulk_null_format_property,
                    self.bulk_field_delimiter_property,
                ),
                target_table=qualified_table,
                ext_name=f"{target_schema}_{table_name_lower}",
                columns=columns,
                files=valid_files,
                dialect=dialect,
                logger=self.logger,
                file_headers=file_headers,
            )
            if bulk_rows is not None:
                return bulk_rows, len(valid_files)
        elif not self._values_fallback_warned:
            self._values_fallback_warned = True
            self.logger.warning(
                f"{self.platform_log_name} loads through INSERT ... VALUES statements, which is slow at larger scale "
                "factors. Set --platform-option source_catalog=<hive catalog> and mount the BenchBox data directory "
                "into the server at the same path to load through an external table."
            )

        rows_loaded = 0
        for file_path in valid_files:
            file_dialect = dialect
            if dialect is not None and file_path.name in file_headers:
                file_dialect = replace(dialect, has_header=file_headers[file_path.name])
            rows_loaded += load_file_batches(cursor, file_path, qualified_table, dialect=file_dialect, columns=columns)

        return rows_loaded, len(valid_files)

    def load_data(
        self, benchmark, connection: Any, data_dir: Path
    ) -> tuple[dict[str, int], float, dict[str, Any] | None]:
        start_time = mono_time()
        table_stats = {}
        cursor = connection.cursor()
        target_catalog = self.catalog
        target_schema = self.schema

        if not self._validate_identifier(target_catalog) or not self._validate_identifier(target_schema):
            raise ValueError(f"Invalid catalog or schema for load: {target_catalog}.{target_schema}")

        try:
            data_source = resolve_adapter_data_source(self, benchmark, data_dir)
            self.require_ownership_to_load(benchmark, connection, data_source.tables)
            for table_name, file_paths in data_source.tables.items():
                try:
                    load_start = mono_time()
                    table_result = self._load_table_data(
                        cursor,
                        table_name,
                        file_paths,
                        target_catalog,
                        target_schema,
                        benchmark=benchmark,
                        data_source=data_source,
                    )
                    table_name_lower = table_name.lower()
                    if table_result is None:
                        table_stats[table_name_lower] = 0
                        continue

                    total_rows_loaded, file_count = table_result
                    table_stats[table_name_lower] = total_rows_loaded
                    chunk_info = f" from {file_count} file(s)" if file_count > 1 else ""
                    self.logger.info(
                        f"✅ Loaded {total_rows_loaded:,} rows into {table_name_lower}{chunk_info} in "
                        f"{elapsed_seconds(load_start):.2f}s"
                    )

                except Exception as e:
                    error_str = str(e)
                    self._log_memory_limit_guidance(error_str)
                    if self.requested_table_format in ("delta", "iceberg") or any(
                        path.is_dir() for path in normalize_existing_files(file_paths)
                    ):
                        raise RuntimeError(f"Failed to load {table_name} from its table folder: {e}") from e
                    self.logger.error(f"Failed to load {table_name}: {error_str[:100]}...")
                    table_stats[table_name.lower()] = 0

            total_time = elapsed_seconds(start_time)
            total_rows = sum(table_stats.values())
            self.logger.info(f"✅ Loaded {total_rows:,} total rows in {total_time:.2f}s")

        except Exception as e:
            self.logger.error(f"Data loading failed: {e}")
            raise
        finally:
            try:
                if self.source_catalog:
                    remove_stage_root(data_dir)
            finally:
                cursor.close()

        return table_stats, total_time, None

    def _log_memory_limit_guidance(self, error_str: str) -> None:
        error_text = error_str.lower()
        if not any(marker.lower() in error_text for marker in self.memory_error_markers) or hasattr(
            self, "_memory_error_logged"
        ):
            return

        self._memory_error_logged = True
        name = self.platform_log_name
        self.logger.error(
            "\n"
            f"{name.upper()} MEMORY LIMIT EXCEEDED\n"
            f"The {name} server has insufficient memory for this data load.\n"
            f"Options: increase {name} memory, use a smaller scale factor "
            f"(`benchbox run --platform {self.platform_key} --scale 0.1 ...`), or use "
            f"{self.persistent_catalog_hint} instead of the memory catalog."
        )

    def _olap_session_statements(self, cursor: Any) -> tuple[str, ...]:
        return self.olap_session_settings

    def configure_for_benchmark(self, connection: Any, benchmark_type: str) -> None:
        cursor = connection.cursor()
        try:
            if benchmark_type.lower() not in {"olap", "analytics", "tpch", "tpcds"}:
                return
            for setting in self._olap_session_statements(cursor):
                try:
                    cursor.execute(setting)
                    self.logger.debug(f"Applied setting: {setting}")
                except Exception as e:
                    self.logger.warning(f"Failed to apply setting {setting}: {e}")
        finally:
            cursor.close()

    def _make_power_connection_adapter(self, connection: Any, benchmark_id: str, scale_factor: float) -> Any:
        return self._make_direct_power_connection_adapter(connection, benchmark_id, scale_factor)

    def supports_tuning_type(self, tuning_type: Any) -> bool:
        try:
            from benchbox.core.tuning.interface import TuningType

            return tuning_type in {getattr(TuningType, name) for name in self.supported_tuning_type_names}
        except ImportError:
            return False

    def analyze_table(self, connection: Any, table_name: str) -> None:
        if self.table_format == "memory":
            self.logger.debug(f"ANALYZE not supported for memory catalog - skipping {table_name}")
            return

        table_name_lower = table_name.lower()
        if not self._validate_identifier(table_name_lower):
            self.logger.warning(f"Skipping analyze for invalid table identifier: {table_name}")
            return
        target = self._load_target()
        target_table = f"{target}.{table_name_lower}" if target else table_name_lower

        cursor = connection.cursor()
        try:
            cursor.execute(f"ANALYZE {target_table}")
        finally:
            cursor.close()

    def _extract_table_name(self, statement: str) -> str | None:
        from benchbox.core.sql_utils import extract_table_name

        return extract_table_name(statement)

    def get_query_plan(self, connection: Any, query: str) -> str | None:
        from benchbox.platforms.base.sql_execution import get_query_plan_from_cursor

        return get_query_plan_from_cursor(connection, query, explain_prefix="EXPLAIN (FORMAT JSON)", logger=self.logger)

    def get_query_plan_parser(self):
        from benchbox.core.query_plans.parsers.presto_trino import PrestoTrinoQueryPlanParser

        return PrestoTrinoQueryPlanParser(platform_name=self.platform_key or "presto_trino")

    def execute_query(
        self,
        connection: Any,
        query: str,
        query_id: str,
        benchmark_type: str | None = None,
        scale_factor: float | None = None,
        validate_row_count: bool = True,
        stream_id: int | None = None,
    ) -> dict[str, Any]:
        return self.execute_query_with_plan_capture(
            self._execute_timed_query,
            connection=connection,
            query=query.rstrip().rstrip(";").rstrip(),
            query_id=query_id,
            benchmark_type=benchmark_type,
            scale_factor=scale_factor,
            validate_row_count=validate_row_count,
            stream_id=stream_id,
        )

    def _execute_timed_query(
        self,
        connection: Any,
        query: str,
        query_id: str,
        benchmark_type: str | None = None,
        scale_factor: float | None = None,
        validate_row_count: bool = True,
        stream_id: int | None = None,
    ) -> dict[str, Any]:
        ledger = RequestLedger()
        with outside_query_timer():
            cursor = connection.cursor()
        start_time = mono_time()

        try:
            self._cursor_started(cursor)
            request = ledger.add_request()
            cursor.execute(query)
            request.statement_id = self.probe_statement_id(cursor)
            result = cursor.fetchall()

            execution_time = elapsed_seconds(start_time)
            actual_row_count = len(result) if result else 0
            query_stats = self._build_query_stats(
                execution_time,
                connection=connection,
                query_id=query_id,
            )

            validation_result = None
            if validate_row_count and benchmark_type:
                validation_result = self._validate_row_count_and_log(
                    benchmark_type, query_id, actual_row_count, scale_factor, stream_id
                )

            result_dict = self._build_query_result_with_validation(
                query_id=query_id,
                execution_time=execution_time,
                actual_row_count=actual_row_count,
                first_row=result[0] if result else None,
                validation_result=validation_result,
                materialized_rows=result,
                timing_fields=self.timing_fields_for(
                    connection,
                    ledger,
                    rows=result,
                    elapsed_seconds=execution_time,
                    is_throughput=is_throughput_stream_active(),
                ),
            )
            self._attach_query_stats(result_dict, query_stats)
            return result_dict

        except Exception as e:
            execution_time = elapsed_seconds(start_time)
            return {
                "query_id": query_id,
                "status": "FAILED",
                "execution_time_seconds": execution_time,
                "rows_returned": 0,
                "error": self._format_query_error(e),
                "error_type": type(e).__name__,
            }
        finally:
            self._cursor_finished(cursor)
            cursor.close()

    def _cursor_started(self, cursor: Any) -> None:
        return None

    def _cursor_finished(self, cursor: Any) -> None:
        return None

    def probe_statement_id(self, cursor: Any) -> str | None:
        statement_id = getattr(cursor, "query_id", None)
        return statement_id if isinstance(statement_id, str) and statement_id else None

    def fetch_platform_timings(self, connection: Any, statement_ids: Sequence[str]) -> Mapping[str, StatementTiming]:
        wanted = list(dict.fromkeys(statement_ids))
        if not all(_RUNTIME_QUERY_ID.fullmatch(statement_id) for statement_id in wanted):
            raise ValueError("unsupported statement id format")
        id_list = ", ".join(f"'{statement_id}'" for statement_id in wanted)
        sql = (
            f"SELECT query_id, queued_time_ms, analysis_time_ms, {self.runtime_planning_column}, "
            f"date_diff('millisecond', created, \"end\") FROM system.runtime.queries "
            f'WHERE query_id IN ({id_list}) AND "end" IS NOT NULL'
        )
        found: dict[str, StatementTiming] = {}
        deadline = mono_time() + _RUNTIME_QUERIES_BUDGET_SECONDS
        while True:
            cursor = connection.cursor()
            try:
                cursor.execute(sql)
                rows = cursor.fetchall()
            finally:
                cursor.close()
            for row in rows:
                timing = self._statement_timing_from_runtime_row(row)
                if timing is not None:
                    found[timing.statement_id] = timing
            if all(statement_id in found for statement_id in wanted) or mono_time() >= deadline:
                return found
            time.sleep(_RUNTIME_QUERIES_POLL_SECONDS)

    @staticmethod
    def _statement_timing_from_runtime_row(row: Sequence[Any]) -> StatementTiming | None:
        statement_id, queued_ms, analysis_ms, planning_ms, elapsed_ms = row
        if elapsed_ms is None:
            return None
        compile_ms = None if analysis_ms is None or planning_ms is None else float(analysis_ms) + float(planning_ms)
        fields = {
            name: value
            for name, value in (
                ("elapsed_ms", elapsed_ms),
                ("queued_time_ms", queued_ms),
                ("analysis_time_ms", analysis_ms),
                ("planning_time_ms", planning_ms),
            )
            if value is not None
        }
        return StatementTiming(
            statement_id=str(statement_id),
            fields=fields,
            platform_ms=float(elapsed_ms),
            queue_ms=None if queued_ms is None else float(queued_ms),
            compile_ms=compile_ms,
        )

    def close_connection(self, connection: Any) -> None:
        try:
            if connection and hasattr(connection, "close"):
                connection.close()
        except Exception as e:
            self.logger.warning(f"Error closing connection: {e}")

    def test_connection(self) -> bool:
        try:
            params = self._bootstrap_connection_params()
            params["schema"] = "information_schema"
            conn = self._connect_with_params(params)
            cursor = conn.cursor()
            try:
                cursor.execute("SELECT 1")
                cursor.fetchone()
                return True
            finally:
                cursor.close()
                conn.close()
        except Exception as e:
            self.logger.debug(f"Connection test failed: {e}")
            return False

    def apply_unified_tuning(self, unified_config: Any, connection: Any) -> None:
        from benchbox.platforms.base.tuning_config import apply_standard_unified_tuning

        apply_standard_unified_tuning(self, unified_config, connection)

    def apply_platform_optimizations(self, platform_config: Any, connection: Any) -> None:
        if platform_config:
            self.logger.info(f"{self.platform_log_name} platform optimizations applied via session properties")

    def apply_constraint_configuration(self, primary_key_config: Any, foreign_key_config: Any, connection: Any) -> None:
        if primary_key_config and primary_key_config.enabled:
            self.logger.info(
                f"Primary key constraints enabled for {self.platform_log_name} (informational only, not enforced)"
            )

        if foreign_key_config and foreign_key_config.enabled:
            self.logger.info(
                f"Foreign key constraints enabled for {self.platform_log_name} (informational only, not enforced)"
            )
