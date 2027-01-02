from __future__ import annotations

import contextlib
import logging
import os
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from benchbox.core.benchmark_mixins import CursorValidationQueryExecutionMixin
from benchbox.core.deployment import deployment_class, select_adapter_deployment
from benchbox.core.results.platform_timing import is_throughput_stream_active
from benchbox.core.results.timer_scope import (
    REQUEST_KIND_QUERY,
    TIMING_METHOD_QUERY_ONLY,
    RequestLedger,
    outside_query_timer,
)
from benchbox.platforms.base.config_utils import make_registered_platform_config_builder
from benchbox.platforms.base.runtime_metadata import build_default_normalized_result_metadata, with_canonical_compute
from benchbox.platforms.base.tuning import make_informational_constraint_applier
from benchbox.platforms.presto_trino_utils import normalize_existing_files, show_tables_lower
from benchbox.utils.clock import elapsed_seconds, mono_time

logger = logging.getLogger(__name__)

CORE_UPLOAD_MAX_BYTES = 1_000_000_000
CORE_UPLOAD_PART_NAME = "benchbox_load"


class FireboltColumnCountError(ValueError):
    pass


if TYPE_CHECKING:
    from benchbox.core.tuning.interface import (
        PlatformOptimizationConfiguration,
        UnifiedTuningConfiguration,
    )

from ..core.exceptions import ConfigurationError
from ..utils.dependencies import (
    check_platform_dependencies,
    get_dependency_error_message,
)
from .base import DriverIsolationCapability, PlatformAdapter
from .base.data_loading import (
    FileFormatRegistry,
    NoCompressionHandler,
    header_stripped_copy,
    normalize_line_breaks,
)

try:
    from firebolt.client.auth import ClientCredentials
    from firebolt.client.auth.firebolt_core import FireboltCore
    from firebolt.db import connect as firebolt_connect

    FIREBOLT_AVAILABLE = True
except ImportError:
    FIREBOLT_AVAILABLE = False
    firebolt_connect = None
    ClientCredentials = None
    FireboltCore = None


def _resolve_firebolt_deployment_mode(
    config: dict, url: str | None, client_id: str | None, client_secret: str | None
) -> str:
    selected = select_adapter_deployment("firebolt", config, None)
    if selected is not None:
        return selected

    if url and not (client_id or client_secret):
        return "core"
    if client_id and client_secret:
        if url:
            raise ValueError(
                "Firebolt configuration is ambiguous: both Core URL and Cloud credentials provided. "
                "Specify --platform firebolt:core or firebolt:cloud explicitly."
            )
        return "cloud"

    return "core"


def _compact_metadata(payload: Mapping[str, Any]) -> dict[str, Any]:
    return {str(key): value for key, value in payload.items() if value not in (None, "", {}, [], ())}


def _endpoint_class_from_url(url: Any) -> str:
    url_value = str(url or "").strip()
    if not url_value:
        return "unknown"
    parsed = urlparse(url_value if "://" in url_value else f"//{url_value}")
    host = (parsed.hostname or "").lower()
    if host in {"localhost", "127.0.0.1", "::1"}:
        return "localhost_port"
    return "remote_host" if host else "unknown"


def _host_from_url(url: Any) -> str | None:
    url_value = str(url or "").strip()
    if not url_value:
        return None
    parsed = urlparse(url_value if "://" in url_value else f"//{url_value}")
    return parsed.hostname or url_value.split("/", 1)[0].split(":", 1)[0]


def _validate_firebolt_mode_config(adapter: FireboltAdapter) -> None:
    if adapter.deployment_mode == "core":
        if not adapter.url:
            adapter.url = "http://localhost:3473"
    else:
        missing = [
            name
            for name, val in [
                ("client_id", adapter.client_id),
                ("client_secret", adapter.client_secret),
                ("account_name", adapter.account_name),
                ("engine_name", adapter.engine_name),
            ]
            if not val
        ]
        if missing:
            raise ConfigurationError(
                f"Firebolt Cloud configuration is incomplete. Missing: {', '.join(missing)}\n"
                "Configure with:\n"
                "  1. Environment variables: FIREBOLT_CLIENT_ID, FIREBOLT_CLIENT_SECRET, "
                "FIREBOLT_ACCOUNT_NAME, FIREBOLT_ENGINE_NAME\n"
                "  2. CLI options: --platform-option client_id=<id> --platform-option client_secret=<secret>\n"
                "\n"
                "Create service account credentials in the Firebolt console under Settings > Service Accounts."
            )


class _AutocommitConnection:
    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)

    def commit(self) -> None:
        return None


class FireboltAdapter(CursorValidationQueryExecutionMixin, PlatformAdapter):
    connection_target_keys = ("database",)
    column_types_sql = PlatformAdapter.information_schema_column_types_sql
    column_types_schema = "public"
    has_to_regclass = False
    marks_server_database = True
    plan_capture_phase_eligible = True
    timing_method = TIMING_METHOD_QUERY_ONLY

    driver_isolation_capability = DriverIsolationCapability.FEASIBLE_CLIENT_ONLY

    def __init__(self, **config):
        super().__init__(**config)

        if not FIREBOLT_AVAILABLE:
            available, missing = check_platform_dependencies("firebolt")
            if not available:
                error_msg = get_dependency_error_message("firebolt", missing)
                raise ImportError(error_msg)

        self._dialect = "postgres"

        self.url = config.get("url") or config.get("engine_url")
        self.client_id = (
            config.get("client_id") or os.environ.get("FIREBOLT_CLIENT_ID") or os.environ.get("SERVICE_ACCOUNT_ID")
        )
        self.client_secret = (
            config.get("client_secret")
            or os.environ.get("FIREBOLT_CLIENT_SECRET")
            or os.environ.get("SERVICE_ACCOUNT_SECRET")
        )

        self.deployment_mode = _resolve_firebolt_deployment_mode(config, self.url, self.client_id, self.client_secret)
        self.deployment_selected = self.deployment_mode
        self.deployment_selected_class = deployment_class("firebolt", self.deployment_mode)

        self.database = config.get("database") or os.environ.get("FIREBOLT_DATABASE") or "benchbox"

        self.account_name = config.get("account_name") or os.environ.get("FIREBOLT_ACCOUNT_NAME")
        self.engine_name = config.get("compute_resource") or os.environ.get("FIREBOLT_ENGINE_NAME")
        self.api_endpoint = (
            config.get("api_endpoint") or os.environ.get("FIREBOLT_API_ENDPOINT") or "api.app.firebolt.io"
        )
        self.region = config.get("region") or config.get("cloud_region") or os.environ.get("FIREBOLT_REGION")
        self.cloud_provider = config.get("cloud_provider") or os.environ.get("FIREBOLT_CLOUD_PROVIDER")
        self.engine_type = config.get("engine_type")
        self.engine_size = config.get("compute_size")
        self.node_family = config.get("node_family")
        self.edition = config.get("edition")

        _validate_firebolt_mode_config(self)

        self.s3_staging_url = config.get("s3_staging_url") or os.environ.get("FIREBOLT_S3_STAGING_URL") or None
        self.s3_region = config.get("s3_region") or os.environ.get("FIREBOLT_S3_REGION") or None

        if self.s3_staging_url:
            if not self.s3_staging_url.startswith("s3://"):
                raise ConfigurationError(
                    f"Invalid S3 staging URL: '{self.s3_staging_url}'. "
                    "Must start with 's3://' (e.g., s3://my-bucket/benchbox-staging/)"
                )
            if not self.s3_staging_url.endswith("/"):
                self.s3_staging_url += "/"

        self.disable_result_cache = self._coerce_bool(config.get("disable_result_cache"), True)
        self._result_cache_disable_failed = False
        self.core_native_load = self._coerce_bool(config.get("core_native_load"), True)
        self.strict_validation = self._coerce_bool(config.get("strict_validation"), False)

    @property
    def manual_drop_hint(self) -> str | None:
        if self.deployment_mode != "core":
            return (
                "BenchBox cannot create a Firebolt database, so it never drops one: drop the database yourself "
                "and create it again"
            )
        return (
            "Core creates databases implicitly and offers no DROP DATABASE: drop the "
            "benchmark tables manually, or remove the Core data directory and restart Core"
        )

    @property
    def platform_name(self) -> str:
        return f"Firebolt ({self.deployment_mode.title()})"

    @staticmethod
    def add_cli_arguments(parser) -> None:
        firebolt_group = parser.add_argument_group("Firebolt Arguments")

        firebolt_group.add_argument(
            "--url",
            type=str,
            default="http://localhost:3473",
            help="Firebolt Core endpoint URL (default: http://localhost:3473)",
        )

        firebolt_group.add_argument(
            "--client-id",
            type=str,
            help="Firebolt Cloud OAuth client ID",
        )
        firebolt_group.add_argument(
            "--client-secret",
            type=str,
            help="Firebolt Cloud OAuth client secret",
        )
        firebolt_group.add_argument(
            "--account-name",
            type=str,
            help="Firebolt Cloud account name",
        )
        firebolt_group.add_argument(
            "--compute-resource",
            type=str,
            help="Firebolt Cloud engine name",
        )
        firebolt_group.add_argument(
            "--api-endpoint",
            type=str,
            default="api.app.firebolt.io",
            help="Firebolt Cloud API endpoint",
        )

        firebolt_group.add_argument(
            "--database",
            type=str,
            default="benchbox",
            help="Database name (default: benchbox)",
        )

        firebolt_group.add_argument(
            "--firebolt-s3-staging-url",
            type=str,
            help="S3 URL for staging data files during cloud loading (e.g., s3://bucket/benchbox-staging/)",
        )
        firebolt_group.add_argument(
            "--firebolt-s3-region",
            type=str,
            help="AWS region for the S3 staging bucket (e.g., us-east-1)",
        )

        firebolt_group.add_argument(
            "--disable-result-cache",
            action="store_true",
            default=True,
            help="Disable result cache for accurate benchmarking (default: True)",
        )
        firebolt_group.add_argument(
            "--strict-validation",
            action="store_true",
            default=False,
            help="Enable strict validation mode (fail on warnings)",
        )

    @classmethod
    def from_config(cls, config: dict[str, Any]):
        from benchbox.platforms.base.config_utils import build_adapter_config

        adapter_config = build_adapter_config(
            config,
            platform="firebolt",
            fields=[
                "url",
                "client_id",
                "client_secret",
                "account_name",
                "compute_resource",
                "api_endpoint",
                "region",
                "cloud_region",
                "cloud_provider",
                "engine_type",
                "node_family",
                "edition",
                "compute_size",
                "s3_staging_url",
                "s3_region",
                "core_native_load",
                "disable_result_cache",
                "strict_validation",
            ],
            include_none=False,
        )

        return cls(**adapter_config)

    def get_platform_info(self, connection: Any = None) -> dict[str, Any]:
        platform_info = {
            "platform_type": "firebolt",
            "platform_name": self.platform_name,
            "connection_mode": self.deployment_mode,
            "configuration": {
                "database": self.database,
                "deployment_mode": self.deployment_mode,
                "result_cache_enabled": not self.disable_result_cache or self._result_cache_disable_failed,
                "s3_staging_url": self.s3_staging_url,
                "s3_region": self.s3_region,
            },
        }

        if self.deployment_mode == "core":
            platform_info["url"] = self.url
            platform_info["configuration"]["url"] = self.url
        else:
            platform_info["account_name"] = self.account_name
            platform_info["engine_name"] = self.engine_name
            platform_info["api_endpoint"] = self.api_endpoint
            platform_info["configuration"].update(
                {
                    "account_name": self.account_name,
                    "engine_name": self.engine_name,
                    "api_endpoint": self.api_endpoint,
                    "region": self.region,
                    "cloud_provider": self.cloud_provider,
                    "engine_type": self.engine_type,
                    "engine_size": self.engine_size,
                    "edition": self.edition,
                    "auth_method": "client_credentials",
                }
            )

        try:
            import firebolt

            platform_info["client_library_version"] = firebolt.__version__
        except (ImportError, AttributeError):
            platform_info["client_library_version"] = None

        if connection:
            cursor = None
            try:
                cursor = connection.cursor()
                cursor.execute("SELECT version()")
                result = cursor.fetchone()
                platform_info["platform_version"] = result[0] if result else None
                platform_info["engine_version"] = platform_info["platform_version"]
                platform_info["engine_version_source"] = "sql_query"
                if self.deployment_mode == "cloud":
                    self._collect_firebolt_cloud_engine_metadata(cursor, platform_info)
            except Exception as e:
                self.logger.debug(f"Error collecting Firebolt platform info: {e}")
                platform_info["platform_version"] = None
            finally:
                if cursor:
                    cursor.close()
        else:
            platform_info["platform_version"] = None

        return platform_info

    def _query_firebolt_engine(self, cursor: Any) -> dict[str, Any]:
        engine_name = str(self.engine_name or "").replace("'", "''")
        cursor.execute(
            "SELECT engine_name, type, family, nodes, status, min_clusters, max_clusters "
            "FROM information_schema.engines "
            f"WHERE engine_name = '{engine_name}'"
        )
        row = cursor.fetchone()
        if not row or len(row) < 7:
            return {}
        return _compact_metadata(
            {
                "engine_name": row[0],
                "node_type": row[1],
                "node_family": str(row[2]).lower() if row[2] else None,
                "node_count": row[3],
                "engine_status": row[4],
                "min_cluster_count": row[5],
                "max_cluster_count": row[6],
            }
        )

    def _query_firebolt_account_region(self, cursor: Any) -> str | None:
        account_name = str(self.account_name or "").replace("'", "''")
        try:
            cursor.execute(f"SELECT region FROM information_schema.accounts WHERE account_name = '{account_name}'")
            row = cursor.fetchone()
        except Exception as e:
            self.logger.debug(f"Could not fetch Firebolt account region: {e}")
            return None
        return str(row[0]) if row and row[0] else None

    def _collect_firebolt_cloud_engine_metadata(self, cursor: Any, platform_info: dict[str, Any]) -> None:
        try:
            engine = self._query_firebolt_engine(cursor)
            compute = {
                **engine,
                "engine_metadata_collection_status": "available" if engine else "unavailable",
            }
        except Exception as e:
            self.logger.debug(f"Could not fetch Firebolt engine details: {e}")
            compute = {
                "engine_metadata_collection_status": "unavailable",
                "engine_metadata_error_class": type(e).__name__,
                "engine_metadata_error_message": str(e),
            }
        if self.node_family:
            compute["node_family"] = self.node_family
        platform_info["compute_configuration"] = compute
        if not self.region:
            region = self._query_firebolt_account_region(cursor)
            if region:
                platform_info["configuration"]["region"] = region

    def get_normalized_result_metadata(
        self,
        *,
        connection: Any | None = None,
        platform_info: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        info = dict(platform_info) if isinstance(platform_info, Mapping) else self.get_platform_info(connection)
        metadata = build_default_normalized_result_metadata(self, connection=connection, platform_info=info)
        config = info.get("configuration") if isinstance(info.get("configuration"), Mapping) else {}
        compute = info.get("compute_configuration") if isinstance(info.get("compute_configuration"), Mapping) else {}

        exec_env = self._firebolt_execution_environment(info, config)
        if isinstance(metadata.get("execution_environment"), Mapping):
            client_link = metadata["execution_environment"].get("client_link")
            if client_link:
                exec_env["client_link"] = client_link
        metadata["execution_environment"] = exec_env
        metadata["platform_deployment"] = self._firebolt_deployment_metadata(info, config)
        metadata["platform_cloud"] = self._firebolt_cloud_metadata(config)
        metadata["platform_compute"] = with_canonical_compute(
            metadata.get("platform_compute"), self._firebolt_compute_metadata(config, compute)
        )
        metadata["platform_storage"] = self._firebolt_storage_metadata(config)
        return metadata

    @staticmethod
    def _firebolt_execution_environment(info: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, Any]:
        mode = str(config.get("deployment_mode") or info.get("connection_mode") or "core")
        if mode == "cloud":
            runtime = {
                "runtime_type": "managed_cloud",
                "collection_status": "partial",
                "source": "requested",
                "engine_host": config.get("api_endpoint"),
            }
        else:
            url = config.get("url") or info.get("url")
            runtime = {
                "runtime_type": "remote_server",
                "collection_status": "partial",
                "source": "requested",
                "engine_host": _host_from_url(url),
            }
        return _compact_metadata({"platform_runtime": runtime})

    def _firebolt_deployment_metadata(self, info: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, Any]:
        mode = str(config.get("deployment_mode") or info.get("connection_mode") or "core")
        is_cloud = mode == "cloud"
        url = config.get("url") or info.get("url")
        endpoint_class = "cloud_endpoint" if is_cloud else _endpoint_class_from_url(url)
        return _compact_metadata(
            {
                "deployment_type": "managed_cloud" if is_cloud else "self_hosted",
                "connection_mode": mode,
                "endpoint_class": endpoint_class,
                "metadata_source": "requested",
                "collection_status": "partial",
                "selected": self.deployment_selected,
                "selected_class": self.deployment_selected_class,
                "account": config.get("account_name") if is_cloud else None,
                "engine": config.get("engine_name") if is_cloud else None,
                "database": config.get("database"),
                "api_endpoint": config.get("api_endpoint") if is_cloud else None,
                "url": url if not is_cloud else None,
                "auth_method": config.get("auth_method") if is_cloud else "firebolt_core",
            }
        )

    @staticmethod
    def _firebolt_cloud_metadata(config: Mapping[str, Any]) -> dict[str, Any]:
        is_cloud = config.get("deployment_mode") == "cloud"
        provider = config.get("cloud_provider")
        provider = str(provider).lower() if provider else None
        region = config.get("region") or config.get("cloud_region")
        has_cloud_metadata = bool(
            is_cloud and (provider or region or config.get("account_name") or config.get("api_endpoint"))
        )
        return _compact_metadata(
            {
                "provider": provider,
                "region": region,
                "account": config.get("account_name") if is_cloud else None,
                "service_endpoint": config.get("api_endpoint") if is_cloud else None,
                "region_collection_status": "available" if region else "unavailable",
                "source": "requested" if has_cloud_metadata else "unavailable",
                "collection_status": "partial" if has_cloud_metadata else "unavailable",
            }
        )

    @staticmethod
    def _firebolt_compute_metadata(config: Mapping[str, Any], compute: Mapping[str, Any]) -> dict[str, Any]:
        is_cloud = config.get("deployment_mode") == "cloud"
        observed = compute.get("engine_metadata_collection_status") == "available"
        has_compute_metadata = bool(
            is_cloud
            and (
                observed
                or config.get("compute_resource")
                or config.get("engine_name")
                or config.get("engine_type")
                or config.get("compute_size")
                or config.get("engine_size")
                or config.get("result_cache_enabled") is not None
                or compute.get("engine_metadata_collection_status")
            )
        )
        return _compact_metadata(
            {
                "service_model": "managed" if is_cloud else "core",
                "engine": compute.get("engine_name") or config.get("compute_resource") or config.get("engine_name"),
                "engine_type": compute.get("node_type") or config.get("engine_type"),
                "node_type": compute.get("node_type"),
                "node_family": compute.get("node_family"),
                "node_count": compute.get("node_count"),
                "min_cluster_count": compute.get("min_cluster_count"),
                "max_cluster_count": compute.get("max_cluster_count"),
                "engine_size": config.get("compute_size") or config.get("engine_size"),
                "engine_status": compute.get("engine_status"),
                "result_cache_enabled": config.get("result_cache_enabled") if is_cloud else None,
                "engine_metadata_collection_status": compute.get("engine_metadata_collection_status"),
                "engine_metadata_error_class": compute.get("engine_metadata_error_class"),
                "engine_metadata_error_message": compute.get("engine_metadata_error_message"),
                "source": "observed" if observed else "requested" if has_compute_metadata else "unavailable",
                "collection_status": "available" if observed else "partial" if has_compute_metadata else "unavailable",
            }
        )

    @classmethod
    def _firebolt_storage_metadata(cls, config: Mapping[str, Any]) -> dict[str, Any]:
        staging_url = config.get("s3_staging_url")
        staging = cls._firebolt_s3_staging_metadata(staging_url)
        if config.get("s3_region"):
            staging["region"] = config.get("s3_region")
        has_staging = bool(staging_url)
        return _compact_metadata(
            {
                "table_format": "firebolt_engine_table",
                "staging_location": staging_url,
                "staging_url_type": "s3" if has_staging else None,
                "staging_url_type_status": "available" if has_staging else "unavailable",
                "bucket": staging.get("bucket"),
                "prefix": staging.get("prefix"),
                "region": staging.get("region"),
                "source": "requested" if has_staging else "inferred",
                "collection_status": "partial",
            }
        )

    @staticmethod
    def _firebolt_s3_staging_metadata(staging_url: Any) -> dict[str, Any]:
        url = str(staging_url or "")
        if not url.startswith("s3://"):
            return {}
        from benchbox.utils.cloud_urls import parse_s3_url

        bucket, prefix = parse_s3_url(url)
        return {"bucket": bucket, "prefix": prefix}

    def get_target_dialect(self) -> str:
        return "postgres"

    def _get_connection_params(self) -> dict[str, Any]:
        params: dict[str, Any] = {
            "database": self.database,
        }

        if self.deployment_mode == "core":
            if not FireboltCore:
                raise ImportError("firebolt-sdk is required for Firebolt Core mode")
            params["auth"] = FireboltCore()
            params["url"] = self.url
        else:
            if not ClientCredentials:
                raise ImportError("firebolt-sdk is required for Firebolt Cloud mode")

            params["auth"] = ClientCredentials(self.client_id, self.client_secret)
            params["account_name"] = self.account_name
            params["engine_name"] = self.engine_name
            params["api_endpoint"] = self.api_endpoint

        return params

    def check_server_database_exists(self, **connection_config) -> bool:
        database = connection_config.get("database", self.database)

        if self.deployment_mode == "core":
            try:
                params = self._get_connection_params()
                if database:
                    params["database"] = database
                conn = firebolt_connect(**params)
                cursor = conn.cursor()
                try:
                    cursor.execute("SHOW TABLES")
                    existing_tables = cursor.fetchall() or []
                    has_tables = len(existing_tables) > 0

                    if has_tables:
                        self.log_verbose(
                            f"Firebolt Core database '{database}' exists with {len(existing_tables)} table(s)"
                        )
                    else:
                        self.log_very_verbose(f"Firebolt Core database '{database}' exists but is empty")

                    return has_tables
                finally:
                    cursor.close()
                    conn.close()
            except Exception as e:
                self.logger.debug(f"Core mode database existence check failed: {e}")
                if f"Database '{database}' does not exist" in str(e):
                    return False
                return self._existence_check_failed(e)

        try:
            params = self._get_connection_params()
            params["database"] = database
            firebolt_connect(**params).close()
            return True
        except Exception as e:
            self.logger.debug(f"Error checking database existence: {e}")
            return self._existence_check_failed(
                RuntimeError(
                    f"{str(e) or type(e).__name__}. BenchBox cannot create a Firebolt database, so check that it "
                    "exists and that you can use it"
                )
            )

    def drop_database(self, **connection_config) -> None:
        database = connection_config.get("database", self.database)

        self.fail_closed_on_force_recreate(
            platform_label=f"Firebolt ({self.deployment_mode.title()})",
            database=database,
            manual_hint=self.manual_drop_hint,
        )
        if self.deployment_mode == "core":
            self.log_verbose(f"Firebolt Core: database {database} will be recreated implicitly")
            return
        raise RuntimeError(f"Refusing to drop Firebolt database '{database}'. {self.manual_drop_hint}.")

    def create_connection(self, **connection_config) -> Any:
        mode_str = "Core" if self.deployment_mode == "core" else "Cloud"
        self.log_operation_start(f"Firebolt {mode_str} connection")

        self.handle_existing_database(**connection_config)

        params = self._get_connection_params()

        if "database" in connection_config:
            params["database"] = connection_config["database"]

        self.log_very_verbose(
            f"Firebolt connection params: mode={self.deployment_mode}, database={params.get('database')}"
        )

        try:
            connection = firebolt_connect(**params)

            cursor = connection.cursor()
            cursor.execute("SELECT 1")
            cursor.fetchone()
            cursor.close()

            if self.disable_result_cache and self.deployment_mode == "cloud":
                self._disable_result_cache(connection)

            endpoint = self.url if self.deployment_mode == "core" else f"{self.account_name}/{self.engine_name}"
            self.logger.info(f"Connected to Firebolt {mode_str} at {endpoint}")

            self.log_operation_complete(
                f"Firebolt {mode_str} connection",
                details=f"Connected to {endpoint}",
            )

            return _AutocommitConnection(connection)

        except Exception as e:
            self.logger.error(f"Failed to connect to Firebolt: {e}")
            raise

    def _create_database_container(self, connection: Any) -> None:
        if self.deployment_mode != "core":
            return
        cursor = connection.cursor()
        try:
            cursor.execute(f"CREATE DATABASE IF NOT EXISTS {self._quote_identifier(self.database)}")
        finally:
            cursor.close()

    def create_schema(self, benchmark, connection: Any) -> float:
        start_time = mono_time()

        cursor = connection.cursor()

        try:
            self.claim_database_for_schema(benchmark, connection)
            schema_sql = self._create_schema_with_tuning(benchmark, source_dialect=self.get_target_dialect())

            statements = self._translate_schema_ddl(schema_sql)
            for statement in self.schema_statements(statements, replace=self.may_replace_schema_tables(connection)):
                try:
                    cursor.execute(statement)
                    self.logger.debug(f"Executed schema statement: {statement[:100]}...")
                except Exception as e:
                    if "already exists" in str(e).lower():
                        table_name = self._extract_table_name(statement)
                        if not table_name:
                            raise
                        self.require_ownership_to_drop(connection, table_name)
                        cursor.execute(f"DROP TABLE IF EXISTS {self._quote_identifier(table_name)}")
                        cursor.execute(statement)
                    else:
                        raise
                self._record_primitive_ddl(benchmark, connection, statement)

            self.logger.info("Schema created")

        except Exception as e:
            self.logger.error(f"Schema creation failed: {e}")
            raise
        finally:
            cursor.close()

        return elapsed_seconds(start_time)

    def load_data(
        self, benchmark, connection: Any, data_dir: Path
    ) -> tuple[dict[str, int], float, dict[str, Any] | None]:
        use_s3_staging = self.deployment_mode == "cloud" and self.s3_staging_url is not None

        if use_s3_staging:
            return self._load_data_via_s3(benchmark, connection, data_dir)
        return self._load_data_via_insert(benchmark, connection, data_dir)

    _normalize_existing_files = staticmethod(normalize_existing_files)

    def _resolve_data_files(self, benchmark, data_dir: Path) -> Any:
        from benchbox.platforms.base.data_loading import DataSource, DataSourceResolver

        resolver = DataSourceResolver(
            platform_name=self.platform_name,
            table_mode=self.table_mode,
            platform_config=self.platform_config,
            requested_format=self.requested_table_format,
        )
        data_source = resolver.resolve(benchmark, data_dir)
        if not data_source or not data_source.tables:
            raise ValueError("No data files found. Ensure benchmark.generate_data() was called first.")
        return DataSource(
            source_type=data_source.source_type,
            tables={table: [Path(p) for p in paths] for table, paths in data_source.tables.items()},
            table_formats=dict(data_source.table_formats),
            table_metadata=dict(data_source.table_metadata),
        )

    def _load_data_via_insert(
        self, benchmark, connection: Any, data_dir: Path
    ) -> tuple[dict[str, int], float, dict[str, Any] | None]:
        start_time = mono_time()
        table_stats = {}

        cursor = connection.cursor()
        placeholder = self._get_parameter_placeholder(cursor)

        try:
            data_source = self._resolve_data_files(benchmark, data_dir)
            from benchbox.platforms.base.data_loading import DataSource, resolve_csv_dialect

            if not isinstance(data_source, DataSource):
                data_source = DataSource(source_type="legacy_test_mapping", tables=data_source)
            self.require_ownership_to_load(benchmark, connection, data_source.tables)

            for table_name, file_paths in data_source.tables.items():
                valid_files = self._normalize_existing_files(file_paths)

                if not valid_files:
                    self.logger.warning(f"Skipping {table_name} - no valid data files")
                    table_stats[table_name.lower()] = 0
                    continue

                chunk_info = f" from {len(valid_files)} file(s)" if len(valid_files) > 1 else ""
                self.log_verbose(f"Loading data for table: {table_name}{chunk_info}")

                try:
                    load_start = mono_time()
                    table_name_lower = table_name.lower()
                    table_name_quoted = self._quote_identifier(table_name_lower)
                    total_rows_loaded = 0

                    for file_path in valid_files:
                        file_path = Path(file_path)

                        dialect = resolve_csv_dialect(data_source, table_name, file_path, benchmark)

                        rows_loaded = None
                        if self._core_native_load_eligible(file_path, dialect):
                            rows_loaded = self._load_file_via_core_upload(
                                cursor, table_name_lower, table_name_quoted, file_path, dialect
                            )
                        if rows_loaded is None:
                            rows_loaded = self._load_file_via_insert(
                                cursor, placeholder, table_name_quoted, file_path, dialect
                            )
                        total_rows_loaded += rows_loaded

                    table_stats[table_name_lower] = total_rows_loaded

                    load_time = elapsed_seconds(load_start)
                    self.logger.info(
                        f"Loaded {total_rows_loaded:,} rows into {table_name_lower}{chunk_info} in {load_time:.2f}s"
                    )

                except FireboltColumnCountError as e:
                    self.logger.error(f"Failed to load {table_name}: {e}")
                    raise
                except Exception as e:
                    error_message = str(e) or repr(e) or type(e).__name__
                    self.logger.error(f"Failed to load {table_name}: {error_message}")
                    table_stats[table_name.lower()] = 0

            total_time = elapsed_seconds(start_time)
            total_rows = sum(table_stats.values())
            self.logger.info(f"Loaded {total_rows:,} total rows in {total_time:.2f}s")

        except Exception as e:
            self.logger.error(f"Data loading failed: {e}")
            raise
        finally:
            cursor.close()

        return table_stats, total_time, None

    def _core_upload_enabled(self) -> bool:
        return bool(self.deployment_mode == "core" and self.core_native_load and self.url)

    def _refuse_loads_written_elsewhere(self, connection: Any, names: set[str], existing: set[str]) -> None:
        if self._core_upload_enabled():
            self._refuse_upload_elsewhere(connection, names, "Firebolt Core upload")

    def _core_native_load_eligible(self, file_path: Path, dialect: Any) -> bool:
        if not self._core_upload_enabled():
            return False
        if len(dialect.delimiter) != 1 or dialect.quote is not None:
            return False
        if not isinstance(FileFormatRegistry.get_compression_handler(file_path), NoCompressionHandler):
            return False
        try:
            return file_path.stat().st_size <= CORE_UPLOAD_MAX_BYTES
        except OSError:
            return False

    def _core_table_column_types(self, cursor: Any, table_name_lower: str) -> list[str] | None:
        safe_name = table_name_lower.replace("'", "''")
        try:
            cursor.execute(
                "SELECT data_type FROM information_schema.columns "
                f"WHERE table_name = '{safe_name}' AND table_schema = 'public' ORDER BY ordinal_position"
            )
            types = [str(row[0]) for row in cursor.fetchall() if row and row[0]]
        except Exception as e:
            self.logger.warning(f"Could not read column types for {table_name_lower}: {e}")
            return None
        return types or None

    @staticmethod
    def _build_core_upload_sql(table_name_quoted: str, column_types: list[str], part_name: str, dialect: Any) -> str:
        delimiter = dialect.delimiter.replace("'", "''")
        null_marker = dialect.null_marker
        options = [
            f"URL => 'upload://{part_name}'",
            f"DELIMITER => '{delimiter}'",
            "HEADER => FALSE",
            "INFER_SCHEMA => FALSE",
        ]
        if null_marker is None:
            options.append("EMPTY_FIELD_AS_NULL => FALSE")
        elif null_marker == "":
            options.append("EMPTY_FIELD_AS_NULL => TRUE")
        else:
            options.append(f"NULL_STRING => '{null_marker.replace(chr(39), chr(39) * 2)}'")
            options.append("EMPTY_FIELD_AS_NULL => FALSE")
        projections = []
        for index, column_type in enumerate(column_types):
            source = f"f{index}"
            if null_marker is not None:
                source = f"CASE WHEN LOWER({source}) = 'null' THEN NULL ELSE {source} END"
            projections.append(f"CAST({source} AS {column_type})")
        return f"INSERT INTO {table_name_quoted} SELECT {', '.join(projections)} FROM READ_CSV({', '.join(options)})"

    def _count_rows(self, cursor: Any, table_name_quoted: str) -> int:
        cursor.execute(f"SELECT COUNT(*) FROM {table_name_quoted}")
        result = cursor.fetchone()
        return int(result[0]) if result else 0

    def _post_core_upload(self, sql: str, part_name: str, file_path: Path) -> None:
        import httpx

        with file_path.open("rb") as handle:
            response = httpx.post(
                self.url,
                params={"database": self.database},
                files={
                    "sql": (None, sql),
                    part_name: (file_path.name, handle, "application/octet-stream"),
                },
                timeout=None,
            )
        if response.status_code >= 400:
            raise RuntimeError(f"Firebolt Core upload load failed (HTTP {response.status_code}): {response.text[:500]}")

    def _load_file_via_core_upload(
        self,
        cursor: Any,
        table_name_lower: str,
        table_name_quoted: str,
        file_path: Path,
        dialect: Any,
    ) -> int | None:
        if dialect.has_header:
            with header_stripped_copy(file_path) as stripped:
                return self._load_file_via_core_upload(
                    cursor, table_name_lower, table_name_quoted, stripped, replace(dialect, has_header=False)
                )
        column_types = self._core_table_column_types(cursor, table_name_lower)
        if column_types is None:
            return None
        expected_rows, has_quote, first_row = self._scan_core_upload_file(file_path)
        if has_quote:
            self.logger.warning(f"{file_path.name} contains quote characters, using INSERT batching")
            return None
        field_count = len(first_row.split(dialect.delimiter))
        if dialect.null_marker is not None and first_row.endswith(dialect.delimiter):
            field_count -= 1
        if field_count != len(column_types):
            self.logger.warning(
                f"{file_path.name} has {field_count} fields but {table_name_lower} has {len(column_types)} columns, "
                "using INSERT batching"
            )
            return None
        mismatch = self._find_core_upload_column_mismatch(
            file_path, dialect.delimiter, dialect.null_marker is not None, len(column_types)
        )
        if mismatch is not None:
            line_number, found = mismatch
            raise FireboltColumnCountError(
                f"Inconsistent column count in {file_path}: line {line_number} has {found} fields, "
                f"expected {len(column_types)} for {table_name_lower}"
            )
        part_name = CORE_UPLOAD_PART_NAME
        sql = self._build_core_upload_sql(table_name_quoted, column_types, part_name, dialect)
        try:
            rows_before = self._count_rows(cursor, table_name_quoted)
        except Exception as e:
            self.logger.warning(f"Native Core upload load skipped for {file_path.name}: {e}")
            return None
        start = mono_time()
        try:
            self._post_core_upload(sql, part_name, file_path)
        except Exception as e:
            if self._count_rows(cursor, table_name_quoted) != rows_before:
                raise RuntimeError(
                    f"Native Core upload load of {file_path.name} failed after modifying {table_name_lower}: {e}"
                ) from e
            self.logger.warning(f"Native Core upload load failed for {file_path.name}, using INSERT batching: {e}")
            return None
        rows_loaded = self._count_rows(cursor, table_name_quoted) - rows_before
        if rows_loaded != expected_rows:
            raise RuntimeError(
                f"Native Core upload load of {file_path.name} inserted {rows_loaded} rows, expected {expected_rows}"
            )
        self.log_verbose(
            f"Loaded {rows_loaded:,} rows from {file_path.name} via Core upload in {elapsed_seconds(start):.2f}s"
        )
        return rows_loaded

    @staticmethod
    def _find_core_upload_column_mismatch(
        file_path: Path, delimiter: str, trailing_delimiter: bool, expected: int
    ) -> tuple[int, int] | None:
        delimiter_bytes = delimiter.encode("utf-8")
        with file_path.open("rb") as handle:
            for line_number, raw_line in enumerate(handle, start=1):
                line = raw_line.rstrip(b"\r\n")
                if not line:
                    continue
                found = line.count(delimiter_bytes) + 1
                if trailing_delimiter and line.endswith(delimiter_bytes):
                    found -= 1
                if found != expected:
                    return line_number, found
        return None

    @staticmethod
    def _scan_core_upload_file(file_path: Path) -> tuple[int, bool, str]:
        rows = 0
        has_quote = False
        first_row = ""
        carry = b""
        with file_path.open("rb") as handle:
            while chunk := handle.read(1 << 20):
                has_quote = has_quote or b'"' in chunk
                buffer = carry + chunk
                cut = buffer.rfind(b"\n")
                if cut < 0:
                    carry = buffer
                    continue
                carry = buffer[cut + 1 :]
                segment = normalize_line_breaks(buffer[: cut + 1])
                rows += segment.count(b"\n")
                if not first_row and segment:
                    first_row = segment.split(b"\n", 1)[0].decode("utf-8", errors="replace")
        tail = normalize_line_breaks(carry + b"\n")
        rows += tail.count(b"\n")
        if not first_row and tail:
            first_row = tail.split(b"\n", 1)[0].decode("utf-8", errors="replace")
        return rows, has_quote, first_row

    def _load_file_via_insert(
        self,
        cursor: Any,
        placeholder: str,
        table_name_quoted: str,
        file_path: Path,
        dialect: Any,
    ) -> int:
        delimiter = dialect.delimiter
        compression_handler = FileFormatRegistry.get_compression_handler(file_path)
        total_rows_loaded = 0

        with compression_handler.open(file_path) as f:
            batch_size = 500
            batch_rows: list[tuple[Any, ...]] = []
            insert_sql: str | None = None
            column_count: int | None = None

            if dialect.has_header:
                next(f, None)

            for raw_line in f:
                line = raw_line.rstrip("\n")
                if dialect.null_marker is not None and line and line.endswith(delimiter):
                    line = line[:-1]

                if not line:
                    continue

                values = line.split(delimiter)

                if column_count is None:
                    column_count = len(values)
                    insert_sql = (
                        f"INSERT INTO {table_name_quoted} VALUES "
                        f"({', '.join([placeholder for _ in range(column_count)])})"
                    )
                elif len(values) != column_count:
                    raise FireboltColumnCountError(
                        f"Inconsistent column count in {file_path}: expected {column_count}, got {len(values)}"
                    )

                if dialect.null_marker is None:
                    converted_values = tuple(values)
                else:
                    converted_values = tuple(
                        None if v == dialect.null_marker or v.lower() == "null" else v for v in values
                    )
                batch_rows.append(converted_values)

                if len(batch_rows) >= batch_size:
                    self._execute_batch_insert(cursor, insert_sql, batch_rows)
                    total_rows_loaded += len(batch_rows)
                    batch_rows = []

            if batch_rows:
                self._execute_batch_insert(cursor, insert_sql, batch_rows)
                total_rows_loaded += len(batch_rows)

        return total_rows_loaded

    def _create_s3_client(self) -> Any:
        try:
            import boto3
        except ImportError:
            raise ImportError(
                "boto3 is required for S3 staging data loading.\n"
                "Install with: uv add boto3\n"
                "Alternatively, remove --firebolt-s3-staging-url to use INSERT batching."
            ) from None

        s3_client_kwargs: dict[str, Any] = {}
        if self.s3_region:
            s3_client_kwargs["region_name"] = self.s3_region
        return boto3.client("s3", **s3_client_kwargs)

    def _load_data_via_s3(
        self, benchmark, connection: Any, data_dir: Path
    ) -> tuple[dict[str, int], float, dict[str, Any] | None]:
        s3_client = self._create_s3_client()

        start_time = mono_time()
        table_stats = {}

        aws_key_id = os.environ.get("AWS_ACCESS_KEY_ID", "")
        aws_secret_key = os.environ.get("AWS_SECRET_ACCESS_KEY", "")

        s3_bucket, s3_prefix = self._parse_s3_url(self.s3_staging_url)

        cursor = connection.cursor()

        try:
            data_source = self._resolve_data_files(benchmark, data_dir)
            from benchbox.platforms.base.data_loading import DataSource, resolve_csv_dialect

            if not isinstance(data_source, DataSource):
                data_source = DataSource(source_type="legacy_test_mapping", tables=data_source)
            self.require_ownership_to_load(benchmark, connection, data_source.tables)

            for table_name, file_paths in data_source.tables.items():
                if not isinstance(file_paths, list):
                    file_paths = [file_paths]

                valid_files = []
                for file_path in file_paths:
                    file_path = Path(file_path)
                    if file_path.exists() and file_path.stat().st_size > 0:
                        valid_files.append(file_path)

                if not valid_files:
                    self.logger.warning(f"Skipping {table_name} - no valid data files")
                    table_stats[table_name.lower()] = 0
                    continue

                chunk_info = f" from {len(valid_files)} file(s)" if len(valid_files) > 1 else ""
                self.log_verbose(f"Loading data for table (S3 staging): {table_name}{chunk_info}")

                try:
                    load_start = mono_time()
                    table_name_lower = table_name.lower()
                    table_name_quoted = self._quote_identifier(table_name_lower)
                    total_rows_loaded = 0

                    for file_path in valid_files:
                        dialect = resolve_csv_dialect(data_source, table_name, file_path, benchmark)
                        delimiter = dialect.delimiter

                        upload_source = contextlib.ExitStack()
                        upload_path = file_path
                        if dialect.has_header:
                            upload_path = upload_source.enter_context(header_stripped_copy(file_path))

                        s3_key = f"{s3_prefix}{table_name_lower}/{upload_path.name}"
                        s3_file_url = f"s3://{s3_bucket}/{s3_key}"

                        upload_start = mono_time()
                        self.log_verbose(f"Uploading {file_path.name} to {s3_file_url}")
                        with upload_source:
                            s3_client.upload_file(str(upload_path), s3_bucket, s3_key)
                        upload_time = elapsed_seconds(upload_start)
                        self.log_verbose(f"Uploaded {file_path.name} in {upload_time:.2f}s")

                        s3_type = "CSV" if delimiter == "," else "TSV"

                        safe_key_id = aws_key_id.replace("'", "''")
                        safe_secret = aws_secret_key.replace("'", "''")

                        ingest_sql = (
                            f"INSERT INTO {table_name_quoted} "
                            f"SELECT * FROM s3("
                            f"'{s3_file_url}', "
                            f"'{safe_key_id}', "
                            f"'{safe_secret}', "
                            f"'{s3_type}'"
                            f")"
                        )

                        ingest_start = mono_time()
                        cursor.execute(ingest_sql)
                        ingest_time = elapsed_seconds(ingest_start)

                        rows_loaded = getattr(cursor, "rowcount", -1)
                        if rows_loaded is None or rows_loaded < 0:
                            cursor.execute(f"SELECT COUNT(*) FROM {table_name_quoted}")
                            count_result = cursor.fetchone()
                            rows_loaded = count_result[0] if count_result else 0

                        total_rows_loaded += rows_loaded
                        self.log_verbose(
                            f"Ingested {rows_loaded:,} rows from {file_path.name} via S3 in {ingest_time:.2f}s"
                        )

                    table_stats[table_name_lower] = total_rows_loaded

                    load_time = elapsed_seconds(load_start)
                    self.logger.info(
                        f"Loaded {total_rows_loaded:,} rows into {table_name_lower}{chunk_info} "
                        f"via S3 staging in {load_time:.2f}s"
                    )

                except Exception as e:
                    error_message = str(e) or repr(e) or type(e).__name__
                    self.logger.error(f"Failed to load {table_name} via S3: {error_message}")
                    table_stats[table_name.lower()] = 0

            total_time = elapsed_seconds(start_time)
            total_rows = sum(table_stats.values())
            self.logger.info(f"Loaded {total_rows:,} total rows via S3 staging in {total_time:.2f}s")

        except Exception as e:
            self.logger.error(f"S3 staging data loading failed: {e}")
            raise
        finally:
            cursor.close()

        loading_metadata = {
            "loading_method": "s3_staging",
            "s3_staging_url": self.s3_staging_url,
            "s3_region": self.s3_region,
        }

        return table_stats, total_time, loading_metadata

    @staticmethod
    def _parse_s3_url(s3_url: str) -> tuple[str, str]:
        from benchbox.utils.cloud_urls import parse_s3_url

        return parse_s3_url(s3_url)

    def _execute_batch_insert(self, cursor: Any, insert_sql: str, rows: list[tuple[Any, ...]]) -> None:
        if not rows:
            return

        if hasattr(cursor, "executemany"):
            cursor.executemany(insert_sql, rows)
        else:
            for row in rows:
                cursor.execute(insert_sql, row)

    def _get_parameter_placeholder(self, cursor: Any) -> str:
        paramstyle = getattr(cursor, "paramstyle", None) or getattr(cursor, "paramstyle_name", None)
        if paramstyle in {"format", "pyformat"}:
            return "%s"
        return "?"

    def _coerce_bool(self, value: Any, default: bool) -> bool:
        if value is None:
            return default
        if isinstance(value, str):
            return value.strip().lower() not in {"false", "0", "no", "off"}
        return bool(value)

    def configure_for_benchmark(self, connection: Any, benchmark_type: str) -> None:
        self.log_verbose(f"Configuring Firebolt for {benchmark_type} benchmark")
        if self.disable_result_cache:
            self._disable_result_cache(connection)

        if benchmark_type.lower() in ["olap", "analytics", "tpch", "tpcds"]:
            self.log_verbose("Firebolt vectorized engine optimized for analytical workloads")

    def _extract_table_name(self, statement: str) -> str | None:
        from benchbox.core.sql_utils import extract_table_name

        return extract_table_name(statement)

    def _translate_schema_ddl(self, schema_sql: str) -> list[str]:
        from benchbox.utils.dialect_utils import translate_ddl

        return translate_ddl(
            schema_sql,
            self.get_target_dialect(),
            strip_primary_keys=True,
            strip_foreign_keys=True,
            type_map={"VARCHAR": "TEXT", "CHAR": "TEXT", "DECIMAL": "NUMERIC"},
            drop_type_parameters=["TEXT"],
            table_case="lower",
        )

    def _quote_identifier(self, name: str) -> str:
        if not isinstance(name, str) or not name:
            raise ValueError("Identifier must be a non-empty string")
        return '"' + name.replace('"', '""') + '"'

    def get_query_plan(self, connection: Any, query: str) -> str | None:
        from benchbox.platforms.base.sql_execution import get_query_plan_from_cursor

        return get_query_plan_from_cursor(connection, query)

    def get_query_plan_parser(self):
        from benchbox.core.query_plans.parsers.firebolt import FireboltQueryPlanParser

        return FireboltQueryPlanParser()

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
        if (benchmark_type or "").lower().replace("-", "") == "tpch":
            from benchbox.platforms.firebolt_tpch_rewrites import rewrite_firebolt_tpch_query

            with outside_query_timer():
                query = rewrite_firebolt_tpch_query(query, query_id)

        return self.execute_query_with_plan_capture(
            self._execute_cursor_query,
            connection,
            query,
            query_id,
            benchmark_type=benchmark_type,
            scale_factor=scale_factor,
            validate_row_count=validate_row_count,
            stream_id=stream_id,
        )

    def _execute_cursor_query(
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
        start_time = mono_time()
        cursor = None

        try:
            with outside_query_timer():
                cursor = connection.cursor()
            start_time = mono_time()
            ledger.add_request(REQUEST_KIND_QUERY)
            cursor.execute(query)
            result = cursor.fetchall()

            execution_time = elapsed_seconds(start_time)
            actual_row_count = len(result) if result else 0

            with outside_query_timer():
                query_stats = self._build_query_stats(execution_time, connection=connection, query_id=query_id)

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
            if cursor is not None:
                cursor.close()

    def close_connection(self, connection: Any) -> None:
        try:
            if connection and hasattr(connection, "close"):
                connection.close()
        except Exception as e:
            self.logger.warning(f"Error closing connection: {e}")

    def test_connection(self) -> bool:
        try:
            params = self._get_connection_params()
            conn = firebolt_connect(**params)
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

    _supported_tuning_type_names = ("PARTITIONING", "DISTRIBUTION")

    def generate_tuning_clause(self, table_tuning) -> str:
        if not table_tuning or not table_tuning.has_any_tuning():
            return ""

        clauses = []

        try:
            from benchbox.core.tuning.interface import TuningType

            distribution_columns = table_tuning.get_columns_by_type(TuningType.DISTRIBUTION)
            if distribution_columns:
                sorted_cols = sorted(distribution_columns, key=lambda col: col.order)
                column_names = [col.name for col in sorted_cols]
                clauses.append(f"PRIMARY INDEX ({', '.join(column_names)})")

            partition_columns = table_tuning.get_columns_by_type(TuningType.PARTITIONING)
            if partition_columns:
                sorted_cols = sorted(partition_columns, key=lambda col: col.order)
                column_names = [col.name for col in sorted_cols]
                clauses.append(f"PARTITION BY {', '.join(column_names)}")

        except ImportError:
            pass

        return " ".join(clauses) if clauses else ""

    def apply_table_tunings(self, table_tuning, connection: Any) -> None:
        from benchbox.platforms.base.tuning_utils import log_partition_tunings

        log_partition_tunings(table_tuning, self.logger, "Firebolt")

    def apply_unified_tuning(self, unified_config: UnifiedTuningConfiguration, connection: Any) -> None:
        from benchbox.platforms.base.tuning_config import apply_standard_unified_tuning

        apply_standard_unified_tuning(self, unified_config, connection)

    def apply_platform_optimizations(self, platform_config: PlatformOptimizationConfiguration, connection: Any) -> None:
        if not platform_config:
            return

        self.logger.info("Firebolt platform optimizations noted (engine pre-optimized for analytics)")

    apply_constraint_configuration = make_informational_constraint_applier(
        "Primary key constraints enabled for Firebolt (informational only, not enforced)",
        "Foreign key constraints enabled for Firebolt (informational only, not enforced)",
    )

    creation_target_sql = "SELECT current_database()"
    _get_existing_tables = staticmethod(show_tables_lower)

    def analyze_table(self, connection: Any, table_name: str) -> None:
        self.logger.debug(f"Firebolt collects statistics automatically - skipping explicit ANALYZE for {table_name}")

    def _disable_result_cache(self, connection: Any) -> None:
        if self.deployment_mode != "cloud":
            self.log_very_verbose("Result cache control only applicable to Cloud mode")
            return

        cursor = connection.cursor()
        try:
            cursor.execute("SET enable_result_cache = false")
            self._result_cache_disable_failed = False
            self.log_verbose("Disabled Firebolt result cache for accurate benchmarking")

            if self.strict_validation:
                self.validate_session_cache_control(connection)

        except Exception as e:
            self._result_cache_disable_failed = True
            msg = f"Failed to disable Firebolt result cache: {e}"
            if self.strict_validation:
                raise ConfigurationError(msg) from e
            self.logger.warning(msg)
        finally:
            cursor.close()

    def validate_session_cache_control(self, connection: Any) -> bool:
        if self.deployment_mode != "cloud":
            return True

        cursor = connection.cursor()
        try:
            cursor.execute("SHOW enable_result_cache")
            result = cursor.fetchone()

            if result:
                cache_enabled = str(result[0]).lower() in ("true", "1", "on")
                if cache_enabled:
                    self._result_cache_disable_failed = True
                    msg = "Result cache is still enabled - benchmark results may be cached"
                    if self.strict_validation:
                        raise ConfigurationError(msg)
                    self.logger.warning(msg)
                    return False

            self.log_very_verbose("Validated: result cache is disabled")
            return True

        except Exception as e:
            if "SHOW" in str(e).upper():
                self.logger.debug(f"Could not validate cache settings (SHOW not supported): {e}")
                return True
            if self.strict_validation:
                raise ConfigurationError(f"Cache validation failed: {e}") from e
            self.logger.warning(f"Could not validate cache settings: {e}")
            return False
        finally:
            cursor.close()

    def _create_admin_connection(self) -> Any:
        params = self._get_connection_params()

        if self.deployment_mode == "cloud":
            params["database"] = "information_schema"

        try:
            conn = firebolt_connect(**params)
            self.log_very_verbose(f"Created Firebolt admin connection (mode={self.deployment_mode})")
            return conn
        except Exception as e:
            self.logger.error(f"Failed to create admin connection: {e}")
            raise

    def _get_platform_metadata(self, connection: Any) -> dict[str, Any]:
        metadata: dict[str, Any] = {
            "mode": self.deployment_mode,
            "database": self.database,
        }

        cursor = connection.cursor()
        try:
            cursor.execute("SELECT version()")
            result = cursor.fetchone()
            if result:
                metadata["version"] = result[0]

            if self.deployment_mode == "cloud":
                metadata["account_name"] = self.account_name
                metadata["engine_name"] = self.engine_name
                metadata["api_endpoint"] = self.api_endpoint

                try:
                    engine = self._query_firebolt_engine(cursor)
                    if engine:
                        metadata["engine_type"] = engine.get("node_type")
                        metadata["engine_status"] = engine.get("engine_status")
                except Exception as e:
                    self.logger.debug(f"Could not fetch engine details: {e}")
            else:
                metadata["url"] = self.url

        except Exception as e:
            self.logger.debug(f"Error collecting platform metadata: {e}")
        finally:
            cursor.close()

        return metadata


_build_firebolt_config = make_registered_platform_config_builder(
    "firebolt",
    __name__,
    "Firebolt",
    "firebolt-sdk",
    [
        "url",
        "client_id",
        "client_secret",
        "account_name",
        "compute_resource",
        "api_endpoint",
        "database",
        "region",
        "cloud_region",
        "cloud_provider",
        "engine_type",
        "node_family",
        "edition",
        "compute_size",
        "s3_staging_url",
        "s3_region",
        "core_native_load",
        "disable_result_cache",
        "strict_validation",
    ],
)
