from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from benchbox.core.results.platform_timing import StatementTiming, history_lookup_minutes
from benchbox.core.results.timer_scope import (
    REQUEST_KIND_BEGIN,
    REQUEST_KIND_COMMIT,
    REQUEST_KIND_QUERY,
    TIMING_METHOD_QUERY_ONLY,
    RequestLedger,
    outside_query_timer,
)
from benchbox.platforms.base.dataset_upload import dataset_identity
from benchbox.platforms.base.external_objects import (
    EXTERNAL_TABLE,
    KEEP,
    REPLACE,
    TABLE,
    VIEW,
    ExternalDefinition,
    comparable_type,
)
from benchbox.platforms.base.external_table_mixin import external_columns, map_external_column_type
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.dialect_utils import translate_ddl
from benchbox.utils.iceberg_layout import resolve_iceberg_metadata_file

if TYPE_CHECKING:
    from benchbox.core.tuning.interface import (
        PlatformOptimizationConfiguration,
        TuningColumn,
        UnifiedTuningConfiguration,
    )

from benchbox.core.manifest.file_headers import partition_files_by_header

from ..core.exceptions import ConfigurationError
from ..core.execution_engine import DEFAULT_EXECUTION_ENGINE, platform_default_receipt
from ..core.gateway import (
    UNKNOWN_GATEWAY_ENGINE,
    GatewayEndpoint,
    enforce_greybeam_lifecycle,
    is_loopback_host,
    resolve_gateway_endpoint,
)
from ..utils.cloud_storage import get_cloud_path_info, snowflake_stage_mode_error
from ..utils.dependencies import check_platform_dependencies, get_dependency_error_message
from ..utils.sql_identifier import is_valid_sql_identifier
from .base import DriverIsolationCapability, PlatformAdapter
from .base.config_utils import make_registered_platform_config_builder
from .base.data_loading import (
    NO_BENCHMARK,
    DataSource,
    resolve_adapter_data_source,
    resolve_csv_dialect,
    run_staged_table_loads,
)
from .base.runtime_metadata import build_default_normalized_result_metadata, with_canonical_compute
from .base.tuning import make_informational_constraint_applier
from .cloud_shared import gateway_cache_control_receipt
from .presto_trino_utils import normalize_existing_files

try:
    import snowflake.connector
    from snowflake.connector import DictCursor
except ImportError:
    snowflake = None
    DictCursor = None


def _compact_metadata(payload: Mapping[str, Any]) -> dict[str, Any]:
    return {str(key): value for key, value in payload.items() if value not in (None, "", {}, [], ())}


def _numeric(value: Any) -> float | int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return value
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


_STATEMENT_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]+")
SNOWFLAKE_HISTORY_WINDOW_MINUTES = 5
SNOWFLAKE_HISTORY_ATTEMPTS = 3
SNOWFLAKE_HISTORY_RETRY_DELAY_SECONDS = 0.5
SNOWFLAKE_QUEUE_COLUMNS = ("QUEUED_PROVISIONING_TIME", "QUEUED_REPAIR_TIME", "QUEUED_OVERLOAD_TIME")
SNOWFLAKE_TIMING_COLUMNS = (
    "QUERY_ID",
    "TOTAL_ELAPSED_TIME",
    "COMPILATION_TIME",
    "EXECUTION_TIME",
    *SNOWFLAKE_QUEUE_COLUMNS,
    "TRANSACTION_BLOCKED_TIME",
    "BYTES_SCANNED",
    "ROWS_PRODUCED",
)
SNOWFLAKE_STATISTICS_COLUMNS = (
    "QUERY_ID",
    "TOTAL_ELAPSED_TIME",
    "EXECUTION_TIME",
    "COMPILATION_TIME",
    "BYTES_SCANNED",
    "ROWS_PRODUCED",
    "CREDITS_USED_CLOUD_SERVICES",
    "WAREHOUSE_SIZE",
    "CLUSTER_NUMBER",
)

SNOWFLAKE_CRL_CONNECTOR_MAJOR = 5


def _connector_major_version() -> int:
    return int(snowflake.connector.__version__.split(".", 1)[0])


def _ocsp_disable_parameter() -> str:
    configuration = snowflake.connector.connection.DEFAULT_CONFIGURATION
    return "disable_ocsp_checks" if "disable_ocsp_checks" in configuration else "insecure_mode"


def _gateway_connector_params(endpoint: GatewayEndpoint, connector_major: int) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if connector_major >= SNOWFLAKE_CRL_CONNECTOR_MAJOR:
        if endpoint.ca_bundle is not None:
            params["extra_root_store_path"] = endpoint.ca_bundle
        if endpoint.insecure:
            params["crl_check_mode"] = "DISABLED"
        elif endpoint.ocsp_fail_open is not None:
            params["crl_check_mode"] = "ADVISORY" if endpoint.ocsp_fail_open else "ENABLED"
        return params
    if endpoint.ocsp_fail_open is not None:
        params["ocsp_fail_open"] = endpoint.ocsp_fail_open
    if endpoint.insecure:
        params[_ocsp_disable_parameter()] = True
    return params


_EXTERNAL_TABLE_MARK = "BenchBox external table"
_EXTERNAL_MARK_RE = re.compile(rf"{_EXTERNAL_TABLE_MARK} benchmark=(.*?) definition=(.*)")


def _external_mark(benchmark: str, definition: str) -> str:
    return f"{_EXTERNAL_TABLE_MARK} benchmark={benchmark} definition={definition}".replace("'", "''")


def _definition_hash(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts).encode("utf-8")).hexdigest()[:16]


_EXTERNAL_STAGE_PREFIX = "BENCHBOX_EXTERNAL_STAGE_"
_INFER_FILE_FORMAT = "BENCHBOX_INFER_PARQUET"


def _variant_value(stored_name: str) -> str:
    return 'VALUE:"' + stored_name.replace('"', '""') + '"'


def _snowflake_column_type(column_type: str) -> str:
    text = comparable_type(column_type)
    base = text.partition("(")[0]
    if base == "char":
        return f"varchar({re.sub(r'[^0-9]', '', text) or 1})"
    if base in ("integer", "bigint", "smallint", "tinyint"):
        return "integer"
    if base == "number" or base == "decimal":
        parameters = re.sub(r"[^0-9,]", "", column_type)
        return "integer" if parameters in ("", "38,0", "38") else f"decimal({parameters})"
    if base in ("double", "real"):
        return "double"
    return "varchar" if text == "varchar(16777216)" else text


def _stage_location(location: str) -> str:
    text = location.replace('"', "").rstrip("/")
    start = text.upper().find(_EXTERNAL_STAGE_PREFIX)
    if start < 0:
        return text
    stage, _, path = text[start:].partition("/")
    return f"@{stage.upper()}/{path}"


class SnowflakeAdapter(PlatformAdapter):
    connection_target_keys = ("account", "database", "schema")
    column_types_sql = "DESCRIBE TABLE {table}"
    marks_server_database = True
    resets_tables_in_place = True
    gateway_endpoint: GatewayEndpoint | None = None
    plan_capture_phase_eligible = True
    supports_refresh_functions = True
    timing_method = TIMING_METHOD_QUERY_ONLY
    platform_timing_source = "snowflake.query_history"
    platform_timing_definition = "server_complete"

    driver_isolation_capability = DriverIsolationCapability.FEASIBLE_CLIENT_ONLY
    supports_external_tables = True
    physical_identifier_case = "upper"

    def __init__(self, **config):
        super().__init__(**config)

        available, missing = check_platform_dependencies("snowflake")
        if not available:
            error_msg = get_dependency_error_message("snowflake", missing)
            raise ImportError(error_msg)

        self._dialect = "snowflake"

        self.account = config.get("account")
        self.warehouse = config.get("compute_resource") or "COMPUTE_WH"
        self.database = config.get("database") or "BENCHBOX"
        self.schema = config.get("schema") or "PUBLIC"
        self.username = config.get("username")
        self.password = config.get("password")
        self.role = config.get("role")
        self.edition = config.get("edition")

        self.authenticator = config.get("authenticator") or "snowflake"
        self.private_key_path = config.get("private_key_path")
        self.private_key_passphrase = config.get("private_key_passphrase")

        self.warehouse_size = config.get("compute_size") or "MEDIUM"
        self.auto_suspend = config.get("auto_suspend") if config.get("auto_suspend") is not None else 300
        self.auto_resume = config.get("auto_resume") if config.get("auto_resume") is not None else True
        self.multi_cluster_warehouse = (
            config.get("multi_cluster_warehouse") if config.get("multi_cluster_warehouse") is not None else False
        )

        self.query_tag = config.get("query_tag") or "BenchBox"
        self.timezone = config.get("timezone") or "UTC"

        self.disable_result_cache = config.get("disable_result_cache", True)

        self._cache_control_receipt: dict[str, Any] | None = None

        self.strict_validation = config.get("strict_validation", True)

        self.suppress_nondeterministic_errors = config.get("suppress_nondeterministic_errors", False)

        self.modify_warehouse_settings = config.get("modify_warehouse_settings", False)
        self._warehouse_size_applied = False

        self.file_format = config.get("file_format") or "CSV"
        self.compression = config.get("compression") or "AUTO"

        self.staging_root = config.get("staging_root")
        self.table_mode = str(config.get("table_mode") or "native").lower()
        self.iceberg_external_volume = config.get("iceberg_external_volume")
        self.iceberg_catalog = config.get("iceberg_catalog") or "SNOWFLAKE"
        self.delta_table_format = config.get("delta_table_format") or "DELTA"
        if self.staging_root:
            stage_error = snowflake_stage_mode_error(self.staging_root, table_mode=self.table_mode)
            if stage_error:
                raise ValueError(stage_error)
            path_info = get_cloud_path_info(self.staging_root)
            self.logger.info(
                f"staging_root configured for Snowflake external mode ({path_info['provider']}://{path_info['bucket']})"
            )

        if not all([self.account, self.username, self.password, self.warehouse, self.database]):
            missing = []
            if not self.account:
                missing.append("account")
            if not self.username:
                missing.append("username")
            if not self.password:
                missing.append("password")
            if not self.warehouse:
                missing.append("warehouse")
            if not self.database:
                missing.append("database")

            raise ConfigurationError(
                f"Snowflake configuration is incomplete. Missing: {', '.join(missing)}\n"
                "benchbox run uses the saved Snowflake credentials and does not read SNOWFLAKE_* environment variables.\n"
                "Save them with: benchbox setup --platform snowflake\n"
                "Setup can read SNOWFLAKE_ACCOUNT, SNOWFLAKE_USERNAME, SNOWFLAKE_PASSWORD, "
                "SNOWFLAKE_WAREHOUSE and SNOWFLAKE_DATABASE from your environment."
            )

        self.gateway_endpoint = resolve_gateway_endpoint(
            "snowflake",
            config.get("gateway"),
            host=config.get("gateway_host"),
            port=config.get("gateway_port"),
            protocol=config.get("gateway_protocol"),
            ca_bundle=config.get("gateway_ca_bundle"),
            ocsp_fail_open=config.get("gateway_ocsp_fail_open"),
            allow_insecure=bool(config.get("allow_insecure_gateway")),
        )
        self.allow_greybeam_inline_load = bool(config.get("allow_greybeam_inline_load", False))
        self.gateway_run_suffix = ""
        if self.gateway_endpoint is not None:
            self.gateway_run_suffix = uuid.uuid4().hex[:8]
        self._require_environment_ca_bundle()

    def _format_query_tag(self, query_id: str) -> str:
        tag = f"{self.query_tag}_{query_id}"
        if self.gateway_run_suffix:
            tag = f"{tag}_gw-{self.gateway_run_suffix}"
        return tag

    def _require_environment_ca_bundle(self) -> None:
        endpoint = self.gateway_endpoint
        if (
            endpoint is None
            or endpoint.ca_bundle is None
            or _connector_major_version() >= SNOWFLAKE_CRL_CONNECTOR_MAJOR
        ):
            return
        active = os.environ.get("REQUESTS_CA_BUNDLE")
        if not active or Path(active).expanduser().resolve() != Path(endpoint.ca_bundle).resolve():
            raise ConfigurationError(
                "gateway_ca_bundle is only honoured by the Snowflake connector through the process environment: "
                f"set REQUESTS_CA_BUNDLE to the same file before starting BenchBox ({endpoint.ca_bundle})"
            )

    @property
    def platform_name(self) -> str:
        return "Snowflake"

    def _build_ctas_sort_sql(self, table_name: str, sort_columns: list[TuningColumn]) -> str | None:
        mode, method = self.resolve_sorted_ingestion_strategy()
        if mode == "off":
            return None

        if method != "ctas":
            raise ValueError(
                f"Sorted ingestion method '{method}' is not supported for Snowflake; use method='ctas' or 'auto'."
            )

        order_by = ", ".join(column.name for column in sort_columns)
        return f"CREATE OR REPLACE TABLE {table_name} AS SELECT * FROM {table_name} ORDER BY {order_by}"

    @staticmethod
    def add_cli_arguments(parser) -> None:

        sf_group = parser.add_argument_group("Snowflake Arguments")
        sf_group.add_argument("--account", type=str, help="Snowflake account identifier")
        sf_group.add_argument("--compute-resource", type=str, default="COMPUTE_WH", help="Warehouse name")
        sf_group.add_argument(
            "--platform", type=str, default=None, help="Database name (auto-generated if not specified)"
        )
        sf_group.add_argument("--schema", type=str, default="PUBLIC", help="Schema name")
        sf_group.add_argument("--username", type=str, help="User name")
        sf_group.add_argument("--password", type=str, help="User password")
        sf_group.add_argument("--role", type=str, help="Role to assume for the session")
        sf_group.add_argument("--authenticator", type=str, default="snowflake", help="Authentication method")
        sf_group.add_argument("--private-key-path", type=str, help="Path to private key for key pair auth")

        sf_group.add_argument(
            "--modify-warehouse-settings",
            action="store_true",
            default=False,
            help="Modify warehouse settings (size, auto-suspend, scaling). PERSISTENT changes - use with caution.",
        )
        sf_group.add_argument(
            "--suppress-nondeterministic-errors",
            action="store_true",
            default=False,
            help="Suppress errors on nondeterministic MERGE/UPDATE operations",
        )
        sf_group.add_argument(
            "--no-disable-result-cache",
            action="store_false",
            dest="disable_result_cache",
            help="Enable result cache (disabled by default for accurate benchmarking)",
        )

    @classmethod
    def from_config(cls, config: dict[str, Any]):
        from benchbox.platforms.base.config_utils import build_adapter_config

        adapter_config = build_adapter_config(
            config,
            platform="snowflake",
            fields=[
                "account",
                "compute_resource",
                "schema",
                "username",
                "password",
                "role",
                "edition",
                "authenticator",
                "private_key_path",
                "private_key_passphrase",
                "auto_suspend",
                "compute_size",
                "auto_resume",
                "multi_cluster_warehouse",
                "query_tag",
                "timezone",
                "file_format",
                "compression",
                "staging_root",
                "iceberg_external_volume",
                "iceberg_catalog",
                "delta_table_format",
                "disable_result_cache",
                "strict_validation",
                "suppress_nondeterministic_errors",
                "modify_warehouse_settings",
                "gateway",
                "gateway_host",
                "gateway_port",
                "gateway_protocol",
                "gateway_ca_bundle",
                "gateway_ocsp_fail_open",
                "allow_insecure_gateway",
                "allow_greybeam_inline_load",
                "force_recreate",
            ],
        )
        if "force_recreate" not in adapter_config and config.get("force", False):
            adapter_config["force_recreate"] = True
        return cls(**adapter_config)

    def get_platform_info(self, connection: Any = None) -> dict[str, Any]:
        platform_info = {
            "platform_type": "snowflake",
            "platform_name": "Snowflake",
            "connection_mode": "remote",
            "configuration": {
                "account": self.account,
                "warehouse": self.warehouse,
                "database": self.database,
                "schema": self.schema,
                "role": self.role,
                "edition": getattr(self, "edition", None),
                "warehouse_size": self._applied_warehouse_size(),
                "auto_suspend": self.auto_suspend,
                "auto_resume": self.auto_resume,
                "multi_cluster_warehouse": self.multi_cluster_warehouse,
                "result_cache_enabled": not self.disable_result_cache,
                "file_format": self.file_format,
                "compression": self.compression,
                "staging_root": self.staging_root,
            },
        }
        if self.gateway_endpoint is not None:
            platform_info["gateway"] = {"name": self.gateway_endpoint.name, "routed": True}
            platform_info["configuration"].update(self._gateway_configuration())
            platform_info["execution_engine"] = asdict(platform_default_receipt("snowflake", DEFAULT_EXECUTION_ENGINE))

        try:
            import snowflake.connector

            platform_info["client_library_version"] = snowflake.connector.__version__
        except (ImportError, AttributeError):
            platform_info["client_library_version"] = None

        if connection:
            cursor = None
            degraded = False
            try:
                cursor = connection.cursor()

                result = cursor.execute("SELECT current_version()").fetchone()
                platform_info["platform_version"] = self._row_value(result, 0)
                degraded = degraded or platform_info["platform_version"] is None
                platform_info["engine_version"] = platform_info["platform_version"]
                platform_info["engine_version_source"] = "sql_query"

                try:
                    result = cursor.execute("SELECT CURRENT_REGION()").fetchone()
                    region_value = self._row_value(result, 0)
                    if region_value:
                        region = str(region_value)
                        platform_info["cloud_region"] = region
                        provider = region.split("_", 1)[0].upper()
                        if provider in ("AWS", "AZURE", "GCP"):
                            platform_info["cloud_provider"] = provider
                    else:
                        degraded = True
                except Exception as e:
                    degraded = True
                    self.logger.debug(f"Could not query Snowflake region: {e}")

                if self.warehouse:
                    try:
                        warehouse_escaped = self.warehouse.replace("'", "''")
                        cursor.execute(f"SHOW WAREHOUSES LIKE '{warehouse_escaped}'")
                        result = cursor.fetchone()

                        if result:
                            columns = self._row_by_column_name(cursor, result)
                            compute_configuration = {
                                "warehouse_name": columns.get("name"),
                                "warehouse_state": columns.get("state"),
                                "warehouse_type": columns.get("type"),
                                "warehouse_size": columns.get("size"),
                                "min_cluster_count": columns.get("min_cluster_count"),
                                "max_cluster_count": columns.get("max_cluster_count"),
                                "auto_suspend": columns.get("auto_suspend"),
                                "auto_resume": columns.get("auto_resume"),
                                "enable_query_acceleration": columns.get("enable_query_acceleration"),
                                "query_acceleration_max_scale_factor": columns.get(
                                    "query_acceleration_max_scale_factor"
                                ),
                                "scaling_policy": columns.get("scaling_policy"),
                            }
                            platform_info["compute_configuration"] = compute_configuration
                            observed_size = compute_configuration["warehouse_size"]
                            if observed_size:
                                platform_info["configuration"]["warehouse_size"] = observed_size
                            if not columns.keys() >= self._WAREHOUSE_COLUMNS:
                                degraded = True

                            self.logger.debug(
                                f"Successfully captured Snowflake warehouse metadata for {self.warehouse}"
                            )
                        else:
                            degraded = True
                    except Exception as e:
                        degraded = True
                        platform_info["compute_configuration"] = self._unavailable_warehouse_metadata(e)
                        self.logger.debug(
                            f"Could not fetch Snowflake warehouse metadata (insufficient permissions or warehouse not found): {e}"
                        )

                try:
                    result = cursor.execute("SELECT current_account_name(), current_organization_name()").fetchone()
                    if result and len(result) >= 2:
                        platform_info["configuration"]["account_name"] = result[0]
                        platform_info["configuration"]["organization_name"] = result[1]
                    else:
                        degraded = True
                except Exception as e:
                    degraded = True
                    self.logger.debug(f"Could not query Snowflake account metadata: {e}")

            except Exception as e:
                degraded = True
                self.logger.debug(f"Error collecting Snowflake platform info: {e}")
                if platform_info.get("platform_version") is None:
                    platform_info["platform_version"] = None
            finally:
                if cursor:
                    cursor.close()
            if degraded:
                platform_info["metadata_degraded"] = True
        else:
            platform_info["platform_version"] = None

        return platform_info

    def _applied_warehouse_size(self) -> str | None:
        if self._warehouse_size_applied:
            return getattr(self, "warehouse_size", None)
        return None

    @staticmethod
    def _row_value(row: Any, index: int) -> Any:
        try:
            return row[index]
        except (IndexError, KeyError, TypeError):
            return None

    _WAREHOUSE_INFO_COLUMNS = (
        "name",
        "state",
        "type",
        "size",
        "min_cluster_count",
        "max_cluster_count",
        "started_clusters",
        "running",
        "queued",
        "auto_suspend",
        "auto_resume",
        "available",
        "provisioning",
        "quiescing",
        "other",
        "created_on",
        "resumed_on",
        "updated_on",
        "owner",
        "comment",
        "scaling_policy",
    )

    _WAREHOUSE_COLUMNS = frozenset(
        {
            "name",
            "state",
            "type",
            "size",
            "min_cluster_count",
            "max_cluster_count",
            "auto_suspend",
            "auto_resume",
            "enable_query_acceleration",
            "query_acceleration_max_scale_factor",
            "scaling_policy",
        }
    )

    @staticmethod
    def _row_by_column_name(cursor: Any, row: Any) -> dict[str, Any]:
        description = getattr(cursor, "description", None)
        if not isinstance(description, (list, tuple)):
            return {}
        return {str(column[0]).lower(): value for column, value in zip(description, row, strict=False)}

    @staticmethod
    def _iso_timestamp(value: Any) -> str | None:
        if not value:
            return None
        isoformat = getattr(value, "isoformat", None)
        return isoformat() if callable(isoformat) else str(value)

    @classmethod
    def _table_metadata_row(cls, row: Any) -> dict[str, Any]:
        created = cls._row_value(row, 4)
        last_altered = cls._row_value(row, 5)
        return {
            "table_name": cls._row_value(row, 0),
            "row_count": cls._row_value(row, 1),
            "bytes": cls._row_value(row, 2),
            "retention_time": cls._row_value(row, 3),
            "created": cls._iso_timestamp(created),
            "last_altered": cls._iso_timestamp(last_altered),
            "clustering_key": cls._row_value(row, 6),
        }

    def _gateway_configuration(self) -> dict[str, Any]:
        endpoint = self.gateway_endpoint
        if endpoint is None:
            return {}
        connection: dict[str, Any] = {"protocol": endpoint.protocol}
        if endpoint.port is not None:
            connection["port"] = endpoint.port
        if is_loopback_host(endpoint.host):
            connection["host"] = endpoint.host
        return {
            "gateway_connection": connection,
            "cache_control": gateway_cache_control_receipt(
                self._cache_control_receipt, result_cache_key="snowflake_result_cache"
            ),
        }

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
        cache_control = (
            self._gateway_configuration()["cache_control"]
            if self.gateway_endpoint is not None
            else getattr(self, "_cache_control_receipt", None)
        )

        metadata["platform_deployment"] = self._snowflake_deployment_metadata(config)
        metadata["platform_cloud"] = self._snowflake_cloud_metadata(info, config)
        metadata["platform_compute"] = with_canonical_compute(
            metadata.get("platform_compute"),
            self._snowflake_compute_metadata(config, compute, cache_control=cache_control),
        )
        metadata["platform_storage"] = self._snowflake_storage_metadata(config)
        return metadata

    @staticmethod
    def _unavailable_warehouse_metadata(exc: Exception) -> dict[str, Any]:
        return {
            "metadata_collection_status": "unavailable",
            "collection_error_class": type(exc).__name__,
            "collection_error_message": f"{type(exc).__name__}: warehouse metadata collection failed",
        }

    @staticmethod
    def _snowflake_deployment_metadata(config: Mapping[str, Any]) -> dict[str, Any]:
        return _compact_metadata(
            {
                "deployment_type": "managed_cloud",
                "connection_mode": "remote",
                "endpoint_class": "cloud_endpoint",
                "metadata_source": "observed" if config.get("account_name") else "requested",
                "collection_status": "partial",
                "role": config.get("role"),
                "database": config.get("database"),
                "schema": config.get("schema"),
            }
        )

    @staticmethod
    def _snowflake_cloud_metadata(info: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, Any]:
        provider = info.get("cloud_provider")
        region = info.get("cloud_region")
        account = config.get("account_name") or config.get("account")
        payload = {
            "provider": str(provider).lower() if provider else None,
            "region": region,
            "account": account,
            "organization": config.get("organization_name"),
            "source": "observed" if provider or region or config.get("account_name") else "requested",
            "collection_status": "partial" if account or provider or region else "unavailable",
        }
        return _compact_metadata(payload)

    @staticmethod
    def _snowflake_compute_metadata(
        config: Mapping[str, Any],
        compute: Mapping[str, Any],
        cache_control: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        observed = any(
            compute.get(key) is not None
            for key in (
                "warehouse_state",
                "warehouse_type",
                "min_cluster_count",
                "max_cluster_count",
                "scaling_policy",
            )
        )
        collection_error = compute.get("collection_error_class")
        collection_status = "available" if observed else "partial"
        if collection_error and not (config.get("warehouse") or config.get("warehouse_size")):
            collection_status = "unavailable"

        payload = {
            "warehouse": compute.get("warehouse_name") or config.get("warehouse"),
            "warehouse_size": compute.get("warehouse_size") or config.get("warehouse_size"),
            "warehouse_size_source": "observed"
            if compute.get("warehouse_size")
            else "requested"
            if config.get("warehouse_size")
            else None,
            "warehouse_type": compute.get("warehouse_type"),
            "warehouse_state": compute.get("warehouse_state"),
            "min_cluster_count": compute.get("min_cluster_count"),
            "max_cluster_count": compute.get("max_cluster_count"),
            "auto_suspend": compute.get("auto_suspend")
            if compute.get("auto_suspend") is not None
            else config.get("auto_suspend"),
            "auto_resume": compute.get("auto_resume")
            if compute.get("auto_resume") is not None
            else config.get("auto_resume"),
            "multi_cluster_warehouse": config.get("multi_cluster_warehouse"),
            "query_acceleration_enabled": compute.get("enable_query_acceleration"),
            "query_acceleration_max_scale_factor": compute.get("query_acceleration_max_scale_factor"),
            "scaling_policy": compute.get("scaling_policy"),
            "result_cache_enabled": config.get("result_cache_enabled"),
            "cache_control": dict(cache_control) if isinstance(cache_control, Mapping) else None,
            "source": "observed" if observed else "requested",
            "collection_status": collection_status,
            "collection_error_class": collection_error,
            "collection_error_message": compute.get("collection_error_message"),
        }
        return _compact_metadata(payload)

    @staticmethod
    def _snowflake_storage_metadata(config: Mapping[str, Any]) -> dict[str, Any]:
        payload = {
            "table_format": config.get("file_format"),
            "staging_location": config.get("staging_root"),
            "compression": config.get("compression"),
            "source": "requested",
            "collection_status": "partial"
            if config.get("file_format") or config.get("staging_root") or config.get("compression")
            else "unavailable",
        }
        return _compact_metadata(payload)

    def get_target_dialect(self) -> str:
        return "snowflake"

    def _connect_params(self, connection_config: dict[str, Any], *, include_database: bool) -> dict[str, Any]:
        conn_params: dict[str, Any] = {
            "account": connection_config.get("account", self.account),
            "user": connection_config.get("username", self.username),
            "password": connection_config.get("password", self.password),
            "warehouse": connection_config.get("warehouse", self.warehouse),
            "application": "BenchBox",
            "timezone": self.timezone,
            "autocommit": True,
        }
        if connection_config.get("role", self.role):
            conn_params["role"] = connection_config.get("role", self.role)
        if self.authenticator != "snowflake":
            conn_params["authenticator"] = self.authenticator
        if self.private_key_path:
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.serialization import (
                load_pem_private_key,
            )

            with open(self.private_key_path, "rb") as key_file:
                private_key = load_pem_private_key(
                    key_file.read(),
                    password=self.private_key_passphrase.encode() if self.private_key_passphrase else None,
                )
            pkb = private_key.private_bytes(
                encoding=serialization.Encoding.DER,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
            conn_params["private_key"] = pkb
            del conn_params["password"]
        if include_database:
            conn_params["database"] = connection_config.get("database", self.database)
            conn_params["schema"] = connection_config.get("schema", self.schema)
        endpoint = self.gateway_endpoint
        if endpoint is not None:
            conn_params["host"] = endpoint.host
            conn_params["protocol"] = endpoint.protocol
            if endpoint.port is not None:
                conn_params["port"] = endpoint.port
            conn_params.update(_gateway_connector_params(endpoint, _connector_major_version()))
        return conn_params

    def _create_admin_connection(self, **connection_config) -> Any:
        return snowflake.connector.connect(
            **self._connect_params(connection_config, include_database=False),
            client_session_keep_alive=True,
            login_timeout=30,
            network_timeout=60,
        )

    def check_server_database_exists(self, **connection_config) -> bool:
        try:
            connection = self._create_admin_connection(**connection_config)
            cursor = connection.cursor()

            database = connection_config.get("database", self.database)
            schema = connection_config.get("schema", self.schema)

            cursor.execute("SHOW DATABASES")
            databases = [row[1] for row in cursor.fetchall()]

            if database.upper() in [db.upper() for db in databases]:
                return True

            try:
                cursor.execute(f"USE DATABASE {self._database_object_name(database, 'database')}")
                schema_escaped = schema.replace("'", "''")
                cursor.execute(f"SHOW SCHEMAS LIKE '{schema_escaped}'")
                schemas = cursor.fetchall()

                if schemas:
                    cursor.execute(f"USE SCHEMA {self._database_object_name(schema, 'schema')}")
                    cursor.execute("SHOW TABLES")
                    tables = cursor.fetchall()

                    if tables:
                        return True
            except Exception:
                pass

            return False

        except Exception as exc:
            self.log_verbose(f"Snowflake database existence check failed: {type(exc).__name__}")
            return self._existence_check_failed(exc)
        finally:
            if "connection" in locals() and connection:
                connection.close()

    def _database_object_name(self, value: str, kind: str) -> str:
        if not is_valid_sql_identifier(str(value), max_length=255):
            raise ValueError(f"Invalid Snowflake {kind} identifier: {value!r}")
        return str(value)

    def _tables_owned_by_this_benchmark(self) -> list[str]:
        return sorted({self._database_object_name(name, "table").upper() for name in self._tables_to_reset()})

    def _drop_table_of_any_kind(self, cursor: Any, qualified_name: str) -> None:
        try:
            cursor.execute(f"DROP TABLE IF EXISTS {qualified_name}")
        except Exception as e:
            if "external" not in str(e).lower():
                raise
            cursor.execute(f"DROP EXTERNAL TABLE IF EXISTS {qualified_name}")

    def reset_database_in_place(self, **connection_config) -> bool:
        self._guard_greybeam_database_write()
        from benchbox.core.tuning.metadata import TuningMetadataManager

        database = self._database_object_name(connection_config.get("database", self.database), "database")
        schema = self._database_object_name(connection_config.get("schema", self.schema), "schema")
        tables = self._tables_owned_by_this_benchmark()
        metadata_table = TuningMetadataManager(self)._metadata_table_name.upper()
        connection = None
        try:
            connection = self._create_admin_connection(**connection_config)
            cursor = connection.cursor()
            cursor.execute(self._schema_tables_sql(f"{database}.information_schema", f"'{schema.upper()}'"))
            existing = {row[0].lower() for row in cursor.fetchall()}
            names = {table.lower() for table in tables}
            if existing & names:
                if self.table_mode == "external":
                    self.unambiguous_relation_kinds(
                        self.relation_objects(
                            connection, names, f"{database}.information_schema", f"'{schema.upper()}'"
                        )
                    )
                self._require_staged_tables(cursor, f"{database}.{schema}")
            for table in tables:
                self._drop_table_of_any_kind(cursor, f"{database}.{schema}.{table}")
            if metadata_table.lower() in existing:
                records = f"{database}.{schema}.{metadata_table}"
                for statement in self._clear_tuning_records_statements(records, existing):
                    cursor.execute(statement)
        except Exception as e:
            raise RuntimeError(f"Failed to reset Snowflake database {database}: {e}") from e
        finally:
            if connection is not None:
                connection.close()
        self.log_verbose(
            f"Dropped {len(tables)} table(s) of this benchmark and its tuning records in {database}.{schema}; "
            "kept the database"
        )
        return True

    def drop_database(self, **connection_config) -> None:
        self._guard_greybeam_database_write()
        database = self._database_object_name(connection_config.get("database", self.database), "database")
        try:
            connection = self._create_admin_connection(**connection_config)
            cursor = connection.cursor()

            cursor.execute(f"DROP DATABASE IF EXISTS {database}")

        except Exception as e:
            raise RuntimeError(f"Failed to drop Snowflake database {database}: {e}") from e
        finally:
            if "connection" in locals() and connection:
                connection.close()

    def _guard_greybeam_database_write(self) -> None:
        enforce_greybeam_lifecycle(
            getattr(self.gateway_endpoint, "name", None),
            generate=False,
            load=True,
            allow_inline_load=self.allow_greybeam_inline_load,
        )

    def handle_existing_database(self, **connection_config) -> None:
        if self.dry_run or getattr(self, "dry_run_mode", False) or getattr(self, "_validating_database", False):
            super().handle_existing_database(**connection_config)
            return
        if self.force_recreate:
            self._guard_greybeam_database_write()
        super().handle_existing_database(**connection_config)
        if not self.database_was_reused:
            self._guard_greybeam_database_write()

    def _check_pending_load(self) -> None:
        self._guard_greybeam_database_write()
        super()._check_pending_load()

    def _remove_database(self, is_file_based: bool, db_path: str, **connection_config) -> None:
        self._guard_greybeam_database_write()
        super()._remove_database(is_file_based, db_path, **connection_config)

    def _setup_fresh_database_phases(self, benchmark, connection: Any, effective_tuning_config) -> tuple:
        self._guard_greybeam_database_write()
        return super()._setup_fresh_database_phases(benchmark, connection, effective_tuning_config)

    def create_connection(self, **connection_config) -> Any:
        self.log_operation_start("Snowflake connection")

        self.log_verbose("Creating Snowflake connection")

        self.handle_existing_database(**connection_config)

        self.log_very_verbose(
            f"Snowflake connection params: account={connection_config.get('account', self.account)}, database={connection_config.get('database', self.database)}"
        )

        try:
            self.log_verbose(f"Connecting to Snowflake account: {connection_config.get('account', self.account)}")
            conn_params = self._connect_params(connection_config, include_database=True)

            if conn_params.get("role"):
                self.log_very_verbose(f"Using role: {conn_params['role']}")

            if self.authenticator != "snowflake":
                self.log_very_verbose(f"Using authenticator: {self.authenticator}")

            if self.private_key_path:
                self.log_verbose("Using key pair authentication")

            connection = snowflake.connector.connect(**conn_params)

            self.log_verbose("Testing Snowflake connection")
            cursor = connection.cursor()
            cursor.execute("SELECT CURRENT_VERSION()")
            cursor.fetchall()
            cursor.close()

            self.log_verbose(f"Connected to Snowflake account: {self.account}")
            self.log_verbose(f"Using warehouse: {self.warehouse}, database: {self.database}, schema: {self.schema}")

            self.log_operation_complete(
                "Snowflake connection", details=f"Connected to account {self.account}, database: {self.database}"
            )

            return connection

        except Exception as e:
            self.logger.error(f"Failed to connect to Snowflake: {e}")
            raise

    def _should_skip_schema_creation(self, benchmark, connection: Any) -> bool:
        if self.force_recreate:
            self.log_verbose("Force recreate enabled - schema creation required")
            return False
        try:
            cursor = connection.cursor()

            expected_tables = self._get_expected_tables(benchmark)
            if not expected_tables:
                return False

            for table_name in expected_tables:
                table_upper = table_name.upper()

                cursor.execute(f"SHOW TABLES LIKE '{table_upper}'")
                row = cursor.fetchone()
                if not row:
                    self.log_verbose(f"Table {table_upper} missing - schema creation required")
                    return False

                catalog_name = row[1] if len(row) > 1 and row[1] else table_upper

                try:
                    cursor.execute(f"SELECT COUNT(*) FROM {table_upper}")
                except Exception:
                    cursor.execute(f'SELECT COUNT(*) FROM "{catalog_name}"')
                row_count = cursor.fetchone()[0]
                if row_count == 0:
                    self.log_verbose(f"Table {table_upper} empty - schema creation required")
                    return False

            self.log_verbose(f"All {len(expected_tables)} tables exist with data - skipping schema creation")
            return True

        except Exception as e:
            self.log_very_verbose(f"Schema check failed: {e} - proceeding with creation")
            return False

    def _create_database_container(self, connection: Any) -> None:
        self._guard_greybeam_database_write()
        cursor = connection.cursor()
        try:
            self.log_verbose(f"Creating/using database: {self.database}")
            cursor.execute(f"CREATE DATABASE IF NOT EXISTS {self.database}")
            cursor.execute(f"USE DATABASE {self.database}")

            self.log_verbose(f"Creating/using schema: {self.schema}")
            cursor.execute(f"CREATE SCHEMA IF NOT EXISTS {self.schema}")
            cursor.execute(f"USE SCHEMA {self.schema}")
        finally:
            cursor.close()

    def _creation_target(self, connection: Any) -> tuple[str, ...]:
        return self._query_creation_target(connection, "SELECT CURRENT_DATABASE(), CURRENT_SCHEMA()")

    def _staging_ownership_claim(self, benchmark: Any, connection: Any) -> None:
        self._guard_greybeam_database_write()
        super()._staging_ownership_claim(benchmark, connection)

    def create_schema(self, benchmark, connection: Any) -> float:
        self._guard_greybeam_database_write()
        self.log_operation_start("Snowflake schema creation")
        start_time = mono_time()

        self.log_verbose(f"Creating schema for benchmark: {benchmark.__class__.__name__}")
        self.log_very_verbose(f"Target database: {self.database}, schema: {self.schema}")

        cursor = connection.cursor()

        try:
            self._create_database_container(connection)

            if not self._marker_is_pending(connection) and self._should_skip_schema_creation(benchmark, connection):
                elapsed_time = elapsed_seconds(start_time)
                self.log_operation_complete(
                    "Snowflake schema creation", details=f"Skipped (existing data is valid) in {elapsed_time:.2f}s"
                )
                return elapsed_time

            self.claim_database_for_schema(benchmark, connection)
            self._scope_created_tables(connection)
            self.log_very_verbose(f"Setting query tag: {self.query_tag}_schema_creation")
            cursor.execute(f"ALTER SESSION SET QUERY_TAG = '{self.query_tag}_schema_creation'")

            self.log_very_verbose("Retrieving schema SQL from benchmark")
            schema_sql = self._create_schema_with_tuning(benchmark, source_dialect=self.get_target_dialect())

            replace = self.may_replace_schema_tables(connection)
            statements = self.schema_statements(
                translate_ddl(schema_sql, self.get_target_dialect(), or_replace=replace), replace=replace
            )

            self.log_verbose(f"Executing {len(statements)} schema statements")

            def created_table() -> bool:
                row = cursor.fetchone()
                return bool(row and str(row[0]).endswith(" successfully created."))

            for i, statement in enumerate(statements, 1):
                self.log_very_verbose(f"Executing statement {i}/{len(statements)}: {statement[:100]}...")
                cursor.execute(statement)
                name = self.remember_created_table(statement, created=created_table)
                if name is not None:
                    self._record_primitive_table_created(benchmark, connection, name)

            self.log_verbose("Schema created successfully")

        except Exception as e:
            self.logger.error(f"Schema creation failed: {e}")
            raise
        finally:
            cursor.close()

        elapsed_time = elapsed_seconds(start_time)
        self.log_operation_complete("Snowflake schema creation", details=f"Completed in {elapsed_time:.2f}s")
        return elapsed_time

    def load_data(
        self, benchmark, connection: Any, data_dir: Path
    ) -> tuple[dict[str, int], float, dict[str, Any] | None]:
        self._guard_greybeam_database_write()
        self.log_operation_start("Snowflake data loading")

        self.log_verbose(f"Starting data loading for benchmark: {benchmark.__class__.__name__}")
        self.log_very_verbose(f"Data directory: {data_dir}")

        phase_start = mono_time()

        cursor = connection.cursor()

        try:
            self.log_very_verbose(f"Setting query tag: {self.query_tag}_data_loading")
            cursor.execute(f"ALTER SESSION SET QUERY_TAG = '{self.query_tag}_data_loading'")

            data_source = self._resolve_data_files(benchmark, data_dir)

            self.require_ownership_to_overwrite(connection, data_source.tables)
            self._create_load_file_formats(cursor)

            def load_one(table_name: str, valid_files: list[Path]) -> int:
                return self._load_table_from_stage(
                    cursor, table_name, table_name.upper(), valid_files, data_source, benchmark, connection=connection
                )

            def on_table_loaded(table_name: str, table_name_upper: str, row_count: int) -> None:
                del row_count
                effective_tuning = self.get_effective_tuning_configuration()
                if effective_tuning is not None:
                    self.apply_ctas_sort(table_name_upper, effective_tuning, connection)
                    self.run_post_load_tunings(table_name_upper, effective_tuning, connection)

            table_stats, total_time, per_table_timings = run_staged_table_loads(
                self,
                tables=data_source.tables,
                stat_key=str.upper,
                filter_files=self._normalize_existing_files,
                load_one=load_one,
                on_table_loaded=on_table_loaded,
                record_timings=True,
                fail_fast=True,
                success_log=self.log_verbose,
                summary_log=self.log_verbose,
                phase_start=phase_start,
            )
            assert per_table_timings is not None
            self.log_operation_complete(
                "Snowflake data loading", details=f"Loaded {sum(table_stats.values()):,} rows in {total_time:.2f}s"
            )

        except Exception as e:
            self.logger.error(f"Data loading failed: {e}")
            raise
        finally:
            cursor.close()

        return table_stats, total_time, per_table_timings

    def validate_external_table_requirements(self) -> None:
        if not self.staging_root:
            raise ValueError(
                "Snowflake external mode requires --platform-option staging_root=<cloud-uri> "
                "(for example s3://bucket/path, gs://bucket/path, or azure://container/path)."
            )
        stage_error = snowflake_stage_mode_error(self.staging_root, table_mode="external")
        if stage_error:
            raise ValueError(stage_error)

    def create_external_tables(
        self, benchmark: Any, connection: Any, data_dir: Path
    ) -> tuple[dict[str, int], float, dict[str, Any] | None]:
        self.validate_external_table_requirements()
        assert self.staging_root is not None

        self.log_operation_start("Snowflake external table registration")
        start_time = mono_time()
        table_stats: dict[str, int] = {}
        cursor = connection.cursor()

        try:
            data_source = self._resolve_data_files(benchmark, data_dir)
            formats = {
                table_name: self._detect_external_table_format(file_paths)
                for table_name, file_paths in data_source.tables.items()
            }
            self.record_external_formats(formats)
            existing, marks = self._existing_external_definitions(connection, data_source.tables)
            stage_root, stage_name = self._external_stage(self.schema)
            actions, comments, value_columns = self._plan_snowflake_tables(
                benchmark, existing, marks, data_source.tables, stage_name, stage_root
            )

            if any(formats[table] == "iceberg" and actions[table.lower()] != KEEP for table in formats):
                self._require_iceberg_options()

            self._create_external_stage(cursor, self.schema)
            for table_name, file_paths in data_source.tables.items():
                if formats[table_name] == "parquet":
                    table_path = f"{self.database.lower()}/{table_name.lower()}/"
                    location = f"@{stage_name}/{table_path}"
                    columns = value_columns[table_name.lower()]
                    self._refuse_mismatched_staged_columns(cursor, table_name, location, columns)
                    self._refuse_unreadable_staged_rows(
                        cursor, table_name.upper(), location, f"{stage_root}/{table_path}", file_paths, columns
                    )

            for table_name, file_paths in data_source.tables.items():
                table_name_upper = table_name.upper()
                table_path = f"{self.database.lower()}/{table_name.lower()}/"
                source_format = formats[table_name]
                action = actions[table_name.lower()]
                if source_format == "iceberg":
                    if action != KEEP:
                        self._create_iceberg_table_from_metadata(
                            cursor,
                            table_name_upper,
                            file_paths,
                            f"{stage_root}/{table_path}",
                            comments[table_name.lower()],
                            replace=action == REPLACE,
                        )
                else:
                    columns = value_columns[table_name.lower()]
                    definitions = ", ".join(
                        f"{name} {column_type} AS ({value}::{column_type})" for name, column_type, value in columns
                    )
                    table_format = f"TABLE_FORMAT={self.delta_table_format}" if source_format == "delta" else ""
                    if action != KEEP:
                        create = "CREATE OR REPLACE" if action == REPLACE else "CREATE"
                        cursor.execute(f"""
                            {create} EXTERNAL TABLE {table_name_upper} ({definitions})
                            WITH LOCATION=@{stage_name}/{table_path}
                            REFRESH_ON_CREATE=FALSE
                            AUTO_REFRESH=FALSE
                            FILE_FORMAT=(TYPE=PARQUET)
                            {table_format}
                            COMMENT='{comments[table_name.lower()]}'
                        """)
                    cursor.execute(f"ALTER EXTERNAL TABLE {table_name_upper} REFRESH")
                    self._refuse_numeric_dates(cursor, table_name_upper, columns)
                cursor.execute(f"SELECT COUNT(*) FROM {table_name_upper}")
                result = cursor.fetchone()
                table_stats[table_name_upper] = int(result[0]) if result else 0
                if not table_stats[table_name_upper]:
                    self._refuse_empty_external_table(table_name_upper, f"{stage_root}/{table_path}", file_paths)

        finally:
            cursor.close()

        total_time = elapsed_seconds(start_time)
        self.log_operation_complete("Snowflake external table registration", details=f"{len(table_stats)} tables")
        return table_stats, total_time, None

    def _external_stage(self, namespace: str) -> tuple[str, str]:
        assert self.staging_root is not None
        stage_root = self.staging_root.rstrip("/")
        location_hash = hashlib.sha256(stage_root.encode("utf-8")).hexdigest()[:8].upper()
        return stage_root, f"{namespace}.{_EXTERNAL_STAGE_PREFIX}{location_hash}"

    def _create_external_stage(self, cursor: Any, namespace: str) -> tuple[str, str]:
        stage_root, stage_name = self._external_stage(namespace)
        escaped_root = stage_root.replace("'", "''")
        cursor.execute(f"CREATE STAGE IF NOT EXISTS {stage_name} URL='{escaped_root}'")
        return stage_root, stage_name

    def _require_staged_tables(self, cursor: Any, namespace: str) -> None:
        benchmark = self._current_benchmark()
        if self.table_mode != "external" or benchmark is None:
            return
        source = (
            self._load_source[2]
            if self._load_source
            else self._resolve_data_files(benchmark, self._load_directory(benchmark))
        )
        tables = {
            name: paths
            for name, paths in source.tables.items()
            if self._detect_external_table_format(paths) != "iceberg"
        }
        if not tables:
            return
        database = self.database.lower()
        try:
            stage_root, stage_name = self._create_external_stage(cursor, namespace)
            cursor.execute(f"LIST @{stage_name}/{database}/")
            prefix = f"{stage_root.partition('://')[2]}/{database}/"
            files = [row[0].partition(prefix)[2] for row in cursor.fetchall() if not row[0].endswith("/")]
        except Exception as e:
            first_needed = next(
                (name for name, paths in tables.items() if not self._is_empty_locally(paths)), next(iter(tables))
            )
            raise RuntimeError(
                f"Snowflake cannot read the staging folder {self.staging_root.rstrip('/')}/{database}/, so table "
                f"{first_needed} is missing. No table was dropped: {e}"
            ) from e
        staged = {folder for folder, separator, _ in (file.partition("/") for file in files) if separator}
        for name, paths in tables.items():
            if name.lower() in staged or self._is_empty_locally(paths):
                continue
            raise RuntimeError(
                f"Snowflake finds no files for table {name} in the staging folder "
                f"{stage_root}/{database}/{name.lower()}/. "
                "BenchBox does not upload them. Stage the files there and re-run. No table was dropped."
            )

    def _is_empty_locally(self, file_paths: Any) -> bool:
        has_parquet = any(path.suffix == ".parquet" for path in self._local_parquet_files(file_paths))
        return has_parquet and not self._local_parquet_rows(file_paths)

    def _existing_external_definitions(
        self, connection: Any, table_names: Any
    ) -> tuple[dict[str, ExternalDefinition], dict[str, tuple[str, str]]]:
        kinds = self.relation_kinds(connection, {name.lower() for name in table_names})
        self.refuse_real_tables(name for name, kind in kinds.items() if kind == TABLE)
        self.refuse_views(name for name, kind in kinds.items() if kind == VIEW)
        external = {name for name, kind in kinds.items() if kind == EXTERNAL_TABLE}
        found: dict[str, ExternalDefinition] = {}
        marks: dict[str, tuple[str, str]] = {}
        if not external:
            return found, marks
        cursor = connection.cursor()
        try:
            with self.catalog_lookup(external):
                cursor.execute(
                    "SELECT table_name, location, file_format_type, comment FROM information_schema.external_tables "
                    "WHERE table_schema = CURRENT_SCHEMA()"
                )
                staged = {name.lower(): rest for name, *rest in cursor.fetchall() if name.lower() in external}
                for name, (_, _, comment) in staged.items():
                    if marked := _EXTERNAL_MARK_RE.fullmatch(comment or ""):
                        marks[name] = (marked[1], marked[2])
                unmarked = staged.keys() - marks.keys()
                if unmarked:
                    found.update(self._unmarked_definitions(cursor, {name: staged[name] for name in unmarked}))
                if external - staged.keys():
                    cursor.execute(
                        "SELECT table_name, comment FROM information_schema.tables "
                        "WHERE table_schema = CURRENT_SCHEMA() AND is_iceberg = 'YES'"
                    )
                    for name, comment in cursor.fetchall():
                        if name.lower() in external - staged.keys():
                            found[name.lower()] = ExternalDefinition("", "iceberg")
                            if marked := _EXTERNAL_MARK_RE.fullmatch(comment or ""):
                                marks[name.lower()] = (marked[1], marked[2])
            self.refuse_unreadable(kinds, found.keys() | marks.keys())
            return found, marks
        finally:
            cursor.close()

    def _unmarked_definitions(self, cursor: Any, staged: dict[str, list[Any]]) -> dict[str, ExternalDefinition]:
        cursor.execute(
            "SELECT table_name, column_name, data_type, character_maximum_length, numeric_precision, "
            "numeric_scale FROM information_schema.columns "
            "WHERE table_schema = CURRENT_SCHEMA() ORDER BY table_name, ordinal_position"
        )
        columns: dict[str, list[tuple[str, str]]] = {}
        for table, column, kind, length, precision, scale in cursor.fetchall():
            if table.lower() in staged and column.upper() != "VALUE":
                if kind.upper() == "NUMBER":
                    kind = f"NUMBER({precision},{scale})"
                elif length:
                    kind = f"{kind}({length})"
                columns.setdefault(table.lower(), []).append((column, _snowflake_column_type(kind)))
        cursor.execute(f"SHOW EXTERNAL TABLES IN SCHEMA {self.database}.{self.schema}")
        headings = [column[0].lower() for column in cursor.description]
        delta = {
            row[headings.index("name")].lower()
            for row in cursor.fetchall()
            if str(row[headings.index("table_format")]).upper() == "DELTA"
        }
        return {
            name: ExternalDefinition(
                _stage_location(location or ""),
                "delta" if name in delta else str(file_format).lower(),
                tuple(columns.get(name, ())),
            )
            for name, (location, file_format, _) in staged.items()
        }

    def _plan_snowflake_tables(
        self,
        benchmark: Any,
        existing: dict[str, ExternalDefinition],
        marks: dict[str, tuple[str, str]],
        tables: Any,
        stage_name: str,
        stage_root: str,
    ) -> tuple[dict[str, str], dict[str, str], dict[str, list[tuple[str, str, str]]]]:
        name = dataset_identity(benchmark)[0]
        requested = {}
        comments = {}
        value_columns: dict[str, list[tuple[str, str, str]]] = {}
        for table_name, file_paths in tables.items():
            table = table_name.lower()
            table_path = f"{self.database.lower()}/{table}/"
            source = f"{stage_root}/{table_path}"
            source_format = self._detect_external_table_format(file_paths)
            if source_format == "iceberg":
                volume_path, content_hash = self._iceberg_metadata(table.upper(), file_paths, source)
                digest = _definition_hash(
                    source_format,
                    source,
                    self.iceberg_external_volume,
                    self.iceberg_catalog,
                    volume_path,
                    content_hash,
                )
                facts = ExternalDefinition(volume_path, source_format)
            else:
                columns = value_columns[table] = self._external_value_columns(benchmark, table_name, file_paths)
                digest = _definition_hash(source_format, source, columns, self.delta_table_format)
                facts = ExternalDefinition(
                    _stage_location(f"@{stage_name}/{table_path}"),
                    source_format,
                    tuple((column, _snowflake_column_type(column_type)) for column, column_type, _ in columns),
                )
            comments[table] = _external_mark(name, digest)
            if table in marks:
                existing[table] = ExternalDefinition(marks[table][1])
                facts = ExternalDefinition(digest)
            requested[table] = facts
        actions = self.plan_external_tables(
            requested,
            existing,
            benchmark=name,
            marks={table: owner for table, (owner, _) in marks.items()},
            advice=". Drop them once; BenchBox marks the external tables it creates",
        )
        return actions, comments, value_columns

    def _external_value_columns(self, benchmark: Any, table_name: str, file_paths: Any) -> list[tuple[str, str, str]]:
        stored = {name.lower(): name for name in self._local_parquet_columns(file_paths)}
        columns = [
            (name, map_external_column_type(column_type))
            for name, column_type in external_columns(benchmark, table_name, self.platform_name)
        ]
        if any(name == "value" for name, _ in columns):
            raise ValueError(
                f"Snowflake external mode is not supported for table '{table_name}': its column 'value' collides "
                "with the VALUE column of every Snowflake external table. Use native mode."
            )
        missing = [name for name, _ in columns if stored and name not in stored]
        partitioned = [name for name in missing if self._is_partition_column(file_paths, name)]
        if partitioned:
            raise ValueError(
                f"Snowflake external mode does not support partitioned Delta tables: table '{table_name}' "
                f"is partitioned by {', '.join(partitioned)}."
            )
        if missing:
            raise ValueError(f"Parquet files for table '{table_name}' lack column(s): {', '.join(missing)}")
        return [(name, column_type, _variant_value(stored.get(name, name))) for name, column_type in columns]

    def _refuse_mismatched_staged_columns(
        self, cursor: Any, table_name: str, location: str, columns: list[tuple[str, str, str]]
    ) -> None:
        file_format = f"{self.schema}.{_INFER_FILE_FORMAT}"
        cursor.execute(f"CREATE TEMPORARY FILE FORMAT IF NOT EXISTS {file_format} TYPE = PARQUET")
        cursor.execute(
            "SELECT column_name, filenames FROM TABLE(INFER_SCHEMA("
            f"LOCATION => '{location}', FILE_FORMAT => '{file_format}'))"
        )
        holders: dict[str, set[str]] = {}
        for name, filenames in cursor.fetchall():
            files = {entry.strip() for entry in re.split(r"[,\n]", filenames) if entry.strip()}
            holders.setdefault(_variant_value(name), set()).update(files)
        staged_files = set().union(*holders.values())
        mismatches = [
            f"column {name} is missing from {', '.join(sorted(lacking))}"
            for name, _, value in columns
            if (lacking := staged_files - holders.get(value, set()))
        ]
        if mismatches:
            raise ValueError(
                f"Staged Parquet files for table '{table_name}' do not all have its columns: {'; '.join(mismatches)}. "
                "Column names are case-sensitive."
            )

    @staticmethod
    def _local_parquet_files(file_paths: Any) -> Iterator[Path]:
        for raw_path in file_paths if isinstance(file_paths, list) else [file_paths]:
            path = Path(raw_path)
            candidates = sorted(path.rglob("*.parquet")) if path.is_dir() else [path]
            for candidate in candidates:
                if candidate.is_file() and "_delta_log" not in candidate.parts:
                    yield candidate

    def _local_parquet_columns(self, file_paths: Any) -> list[str]:
        import pyarrow.parquet as pq

        for candidate in self._local_parquet_files(file_paths):
            return pq.read_schema(candidate).names
        return []

    def _local_parquet_rows(self, file_paths: Any) -> bool:
        import pyarrow.parquet as pq

        return any(
            candidate.suffix == ".parquet" and pq.read_metadata(candidate).num_rows
            for candidate in self._local_parquet_files(file_paths)
        )

    def _is_partition_column(self, file_paths: Any, column: str) -> bool:
        prefix = f"{column}="
        return any(
            part.lower().startswith(prefix)
            for candidate in self._local_parquet_files(file_paths)
            for part in candidate.parts[:-1]
        )

    def _refuse_empty_external_table(self, table_name: str, staged_location: str, file_paths: Any) -> None:
        if self._local_parquet_rows(file_paths):
            raise RuntimeError(
                f"External table {table_name} has no rows. Snowflake reads its files from "
                f"{staged_location}, and BenchBox does not upload them. Stage the files there."
            )

    def _refuse_unreadable_staged_rows(
        self,
        cursor: Any,
        table_name: str,
        location: str,
        staged_location: str,
        file_paths: Any,
        columns: list[tuple[str, str, str]],
    ) -> None:
        source = f"{location} (FILE_FORMAT => '{self.schema}.{_INFER_FILE_FORMAT}')"
        cursor.execute(f"SELECT 1 FROM {source} LIMIT 1")
        if not cursor.fetchone():
            self._refuse_empty_external_table(table_name, staged_location, file_paths)
        staged = [(name, column_type, f"$1:{value.partition(':')[2]}") for name, column_type, value in columns]
        self._refuse_numeric_dates(cursor, table_name, staged, source)

    def _refuse_numeric_dates(
        self, cursor: Any, table_name: str, columns: list[tuple[str, str, str]], source: str | None = None
    ) -> None:
        temporal = [
            (name, value) for name, column_type, value in columns if column_type.startswith(("DATE", "TIMESTAMP"))
        ]
        if not temporal:
            return
        probes = ", ".join(
            f"(SELECT TYPEOF({value}) FROM {source or table_name} "
            f"WHERE {value} IS NOT NULL AND NOT IS_NULL_VALUE({value}) LIMIT 1)"
            for _, value in temporal
        )
        cursor.execute(f"SELECT {probes}")
        row = cursor.fetchone() or ()
        numeric = [name for (name, _), kind in zip(temporal, row) if kind in {"INTEGER", "DECIMAL", "DOUBLE"}]
        if numeric:
            raise RuntimeError(
                f"Snowflake read {', '.join(numeric)} in external table {table_name} as numbers, so dates would be "
                "wrong. Write these columns as Parquet DATE or TIMESTAMP values Snowflake can read, or use native mode."
            )

    def _iceberg_metadata(self, table_name: str, file_paths: Any, staged_location: str) -> tuple[str, str]:
        table_dir = Path(file_paths[0] if isinstance(file_paths, list) else file_paths)
        metadata_file = resolve_iceberg_metadata_file(table_dir)
        if metadata_file is None:
            raise ValueError(f"No Iceberg metadata file found for table '{table_name}' in {table_dir}")
        content = metadata_file.read_bytes()
        recorded = str(json.loads(content).get("location", "")).rstrip("/")
        expected = staged_location.rstrip("/")
        if recorded != expected:
            raise ValueError(
                f"Iceberg metadata for table '{table_name}' points to '{recorded}', but the staged copy is read from "
                f"'{expected}'. Write the Iceberg table at the staging location."
            )
        volume_path = get_cloud_path_info(f"{expected}/metadata/{metadata_file.name}")["path"].strip("/")
        return volume_path, hashlib.sha256(content).hexdigest()

    def _require_iceberg_options(self) -> None:
        if not self.iceberg_external_volume:
            raise ValueError(
                "Snowflake Iceberg external mode requires --platform-option iceberg_external_volume=<name>."
            )
        if self.iceberg_catalog.upper() == "SNOWFLAKE":
            raise ValueError(
                "Snowflake reads Iceberg files it does not manage only through a catalog integration for object "
                "storage. Create one, then pass --platform-option iceberg_catalog=<integration name>."
            )

    def _create_iceberg_table_from_metadata(
        self,
        cursor: Any,
        table_name: str,
        file_paths: Any,
        staged_location: str,
        comment: str = "",
        *,
        replace: bool = False,
    ) -> None:
        self._require_iceberg_options()
        volume_path, _ = self._iceberg_metadata(table_name, file_paths, staged_location)
        create = "CREATE OR REPLACE" if replace else "CREATE"
        try:
            cursor.execute(f"""
                {create} ICEBERG TABLE {table_name}
                EXTERNAL_VOLUME = '{self.iceberg_external_volume.replace("'", "''")}'
                CATALOG = '{self.iceberg_catalog.replace("'", "''")}'
                METADATA_FILE_PATH = '{volume_path.replace("'", "''")}'
                COMMENT = '{comment}'
            """)
        except Exception as e:
            raise RuntimeError(
                f"Snowflake could not create Iceberg table {table_name}. BenchBox passes METADATA_FILE_PATH "
                f"'{volume_path}' relative to the bucket or container root, so the STORAGE_BASE_URL of external "
                f"volume {self.iceberg_external_volume} must be that root: {e}"
            ) from e

    @staticmethod
    def _detect_external_table_format(file_paths: Any) -> str:
        paths = file_paths if isinstance(file_paths, list) else [file_paths]
        for raw_path in paths:
            path = Path(raw_path)
            if not path.is_dir():
                continue
            if (path / "_delta_log").is_dir():
                return "delta"
            if (path / "metadata").is_dir():
                return "iceberg"
        return "parquet"

    def _create_load_file_formats(self, cursor: Any) -> None:
        self.log_verbose("Creating file formats for data loading")
        cursor.execute(f"""
            CREATE OR REPLACE FILE FORMAT {self.schema}.BENCHBOX_CSV_FORMAT
            TYPE = 'CSV'
            FIELD_DELIMITER = ','
            RECORD_DELIMITER = '\\n'
            SKIP_HEADER = 0
            ERROR_ON_COLUMN_COUNT_MISMATCH = FALSE
            REPLACE_INVALID_CHARACTERS = TRUE
            EMPTY_FIELD_AS_NULL = TRUE
            FIELD_OPTIONALLY_ENCLOSED_BY = '"'
            COMPRESSION = '{self.compression}'
        """)
        cursor.execute(f"""
            CREATE OR REPLACE FILE FORMAT {self.schema}.BENCHBOX_TBL_FORMAT
            TYPE = 'CSV'
            FIELD_DELIMITER = '|'
            RECORD_DELIMITER = '\\n'
            SKIP_HEADER = 0
            ERROR_ON_COLUMN_COUNT_MISMATCH = FALSE
            REPLACE_INVALID_CHARACTERS = TRUE
            EMPTY_FIELD_AS_NULL = TRUE
            FIELD_OPTIONALLY_ENCLOSED_BY = '"'
            COMPRESSION = '{self.compression}'
        """)

    def _resolve_data_files(self, benchmark: Any, data_dir: Path) -> DataSource:
        return resolve_adapter_data_source(self, benchmark, data_dir)

    _normalize_existing_files = staticmethod(normalize_existing_files)

    def _get_file_format_for_table(
        self,
        table_name: str,
        first_file: Path,
        data_source: DataSource,
        benchmark: Any,
    ) -> str:
        dialect = resolve_csv_dialect(data_source, table_name, first_file, benchmark)
        if dialect.delimiter == "|":
            self.log_very_verbose(f"Using TBL file format for {table_name}")
            return f"{self.schema}.BENCHBOX_TBL_FORMAT"
        self.log_very_verbose(f"Using CSV file format for {table_name}")
        return f"{self.schema}.BENCHBOX_CSV_FORMAT"

    def _ensure_preserve_file_format(
        self,
        cursor: Any,
        table_name: str,
        first_file: Path,
        data_source: DataSource,
        benchmark: Any,
    ) -> str | None:
        dialect = resolve_csv_dialect(data_source, table_name, first_file, benchmark)
        if not dialect.null_marker and not dialect.has_header and dialect.delimiter in ("|", ","):
            return None
        marker = (dialect.null_marker or "").replace("'", "''")
        key = f"{dialect.delimiter}\x1f{marker}\x1f{int(dialect.has_header)}\x1f{self.compression}"
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12].upper()
        format_name = f"{self.schema}.BENCHBOX_DYN_{digest}"
        delimiter = dialect.delimiter.replace("'", "''")
        skip_header = 1 if dialect.has_header else 0
        empty_field_as_null = "FALSE" if marker else "TRUE"
        null_if = f"NULL_IF = ('{marker}')" if marker else ""
        self.log_very_verbose(f"Ensuring per-dialect file format {format_name} for {table_name}")
        cursor.execute(f"""
            CREATE FILE FORMAT IF NOT EXISTS {format_name}
            TYPE = 'CSV'
            FIELD_DELIMITER = '{delimiter}'
            RECORD_DELIMITER = '\\n'
            SKIP_HEADER = {skip_header}
            ERROR_ON_COLUMN_COUNT_MISMATCH = FALSE
            REPLACE_INVALID_CHARACTERS = TRUE
            EMPTY_FIELD_AS_NULL = {empty_field_as_null}
            {null_if}
            FIELD_OPTIONALLY_ENCLOSED_BY = '"'
            COMPRESSION = '{self.compression}'
        """)
        return format_name

    def _parse_copy_results(self, copy_results: list[Any]) -> None:
        for row in copy_results:
            if len(row) <= 3:
                continue

            status = str(row[1]) if len(row) > 1 else "UNKNOWN"
            try:
                loaded = int(row[3])
            except (ValueError, TypeError) as e:
                self.logger.warning(f"Could not parse rows_loaded from COPY result: {e}")
                continue

            if status == "LOADED":
                continue

            file_name = str(row[0]) if len(row) > 0 else "unknown"
            error_msg = str(row[5]) if len(row) > 5 and row[5] else "No error message provided"
            self.logger.warning(f"File {file_name} status: {status}, loaded {loaded} rows. Error: {error_msg}")

    def _load_table_from_stage(
        self,
        cursor: Any,
        table_name: str,
        table_name_upper: str,
        valid_files: list[Path],
        data_source: DataSource | None = None,
        benchmark: Any = None,
        *,
        connection: Any = None,
    ) -> int:
        def require_fallback_ownership() -> None:
            if connection is not None and not self.may_replace_schema_tables(connection):
                self._refuse_to_replace({table_name})

        stage_name = f"@%{table_name_upper}"
        target_table = table_name_upper
        self.log_very_verbose(f"Using stage: {stage_name}")

        try:
            cursor.execute(f"REMOVE {stage_name}")
        except Exception as e:
            if "does not exist or not authorized" not in str(e):
                raise

        ds = data_source or DataSource(source_type="snowflake_stage", tables={})
        bm = benchmark if benchmark is not None else NO_BENCHMARK
        groups = partition_files_by_header(valid_files, ds.table_metadata.get(table_name.lower()))
        group_suffixes = [f"/g{group_index}/" if len(groups) > 1 else "" for group_index in range(len(groups))]

        file_idx = 0
        for group, suffix in zip(groups, group_suffixes, strict=True):
            for file_path in group:
                chunk_msg = f" (chunk {file_idx + 1}/{len(valid_files)})" if len(valid_files) > 1 else ""
                self.log_very_verbose(f"Uploading file{chunk_msg} with PUT: {file_path.name}")
                file_idx += 1
                try:
                    cursor.execute(f"PUT file://{file_path.absolute()} {stage_name}{suffix} OVERWRITE = TRUE")
                except Exception as e:
                    if "does not exist or not authorized" in str(e):
                        require_fallback_ownership()
                        stage_name = f'@%"{table_name}"'
                        target_table = f'"{table_name}"'
                        cursor.execute(f"PUT file://{file_path.absolute()} {stage_name}{suffix} OVERWRITE = TRUE")
                    else:
                        raise

        file_format_clauses: list[str] = []
        for group in groups:
            if str(group[0]).lower().endswith(".parquet"):
                file_format_clauses.append("FILE_FORMAT = (TYPE = 'PARQUET') MATCH_BY_COLUMN_NAME = 'CASE_INSENSITIVE'")
                continue
            file_format = self._ensure_preserve_file_format(cursor, table_name, group[0], ds, bm)
            if file_format is None:
                file_format = self._get_file_format_for_table(table_name, group[0], ds, bm)
            file_format_clauses.append(f"FILE_FORMAT = (FORMAT_NAME = '{file_format}')")

        try:
            self.log_very_verbose(f"Truncating {target_table} before COPY INTO")
            cursor.execute(f"TRUNCATE TABLE {target_table}")
        except Exception as e:
            if "does not exist or not authorized" not in str(e):
                raise
        for suffix, file_format_clause in zip(group_suffixes, file_format_clauses, strict=True):
            copy_command = f"""
            COPY INTO {target_table}
            FROM {stage_name}{suffix}
            {file_format_clause}
            ON_ERROR = 'CONTINUE'
            PURGE = TRUE
            FORCE = TRUE
        """
            self.log_very_verbose(f"Executing COPY INTO for {target_table}")
            try:
                cursor.execute(copy_command)
            except Exception as e:
                if target_table != f'"{table_name}"' and "does not exist or not authorized" in str(e):
                    require_fallback_ownership()
                    target_table = f'"{table_name}"'
                    copy_command = f"""
                    COPY INTO {target_table}
                    FROM {stage_name}{suffix}
                    {file_format_clause}
                    ON_ERROR = 'CONTINUE'
                    PURGE = TRUE
                    FORCE = TRUE
                """
                    cursor.execute(copy_command)
                else:
                    raise
            self._parse_copy_results(cursor.fetchall())

        try:
            cursor.execute(f"SELECT COUNT(*) FROM {target_table}")
        except Exception:
            cursor.execute(f'SELECT COUNT(*) FROM "{table_name}"')
        return cursor.fetchone()[0]

    def configure_for_benchmark(self, connection: Any, benchmark_type: str) -> None:

        cursor = connection.cursor()

        try:
            cursor.execute(f"ALTER SESSION SET QUERY_TAG = '{self.query_tag}_optimization'")

            session_settings = [
                f"ALTER SESSION SET TIMEZONE = '{self.timezone}'",
                "ALTER SESSION SET AUTOCOMMIT = TRUE",
            ]

            if self.suppress_nondeterministic_errors:
                session_settings.extend(
                    [
                        "ALTER SESSION SET ERROR_ON_NONDETERMINISTIC_MERGE = FALSE",
                        "ALTER SESSION SET ERROR_ON_NONDETERMINISTIC_UPDATE = FALSE",
                    ]
                )

            if benchmark_type.lower() in ["olap", "analytics", "tpch", "tpcds"]:
                cache_setting = "FALSE" if self.disable_result_cache else "TRUE"
                session_settings.extend(
                    [
                        f"ALTER SESSION SET USE_CACHED_RESULT = {cache_setting}",
                        "ALTER SESSION SET STATEMENT_TIMEOUT_IN_SECONDS = 1800",
                    ]
                )

                if self.modify_warehouse_settings:
                    if self.multi_cluster_warehouse:
                        cursor.execute(f"""
                            ALTER WAREHOUSE {self.warehouse} SET
                            MIN_CLUSTER_COUNT = 1
                            MAX_CLUSTER_COUNT = 3
                            AUTO_SUSPEND = {self.auto_suspend}
                            AUTO_RESUME = {self.auto_resume}
                            SCALING_POLICY = 'STANDARD'
                        """)
                    else:
                        cursor.execute(f"""
                            ALTER WAREHOUSE {self.warehouse} SET
                            WAREHOUSE_SIZE = '{self.warehouse_size}'
                            AUTO_SUSPEND = {self.auto_suspend}
                            AUTO_RESUME = {self.auto_resume}
                        """)
                        self._warehouse_size_applied = True
                else:
                    self.logger.info("Warehouse modifications skipped (modify_warehouse_settings=False)")

            critical_failures = []
            for setting in session_settings:
                try:
                    cursor.execute(setting)
                    self.logger.debug(f"Applied setting: {setting}")
                except Exception as e:
                    if "USE_CACHED_RESULT" in setting:
                        critical_failures.append(setting)
                    self.logger.warning(f"Failed to apply setting {setting}: {e}")

            cursor.execute(f"USE WAREHOUSE {self.warehouse}")

            if self.disable_result_cache or critical_failures:
                self.logger.debug("Validating cache control settings...")
                validation_result = self.validate_session_cache_control(connection)
                from benchbox.platforms.cloud_shared import sanitize_cache_control_receipt

                self._cache_control_receipt = sanitize_cache_control_receipt(validation_result)

                if not validation_result["validated"]:
                    self.logger.warning(f"Cache control validation failed: {validation_result.get('errors', [])}")
                else:
                    self.logger.info(
                        f"Cache control validated successfully: cache_disabled={validation_result['cache_disabled']}"
                    )
            else:
                from benchbox.platforms.cloud_shared import (
                    explicit_cache_enabled_receipt,
                    sanitize_cache_control_receipt,
                )

                self._cache_control_receipt = sanitize_cache_control_receipt(
                    explicit_cache_enabled_receipt("USE_CACHED_RESULT", "TRUE")
                )

        finally:
            cursor.close()

    def validate_session_cache_control(self, connection: Any) -> dict[str, Any]:
        from benchbox.platforms.cloud_shared import validate_session_cache_control

        return validate_session_cache_control(
            connection=connection,
            query="SHOW PARAMETERS LIKE 'USE_CACHED_RESULT' IN SESSION",
            setting_key="USE_CACHED_RESULT",
            disabled_value="FALSE",
            enabled_value="TRUE",
            normalize="upper",
            platform_name="Snowflake",
            disable_result_cache=self.disable_result_cache,
            strict_validation=self.strict_validation,
            adapter_logger=self.logger,
            value_column_index=1,
        )

    @staticmethod
    def _first_statement_keyword(statement: str) -> str:
        import re

        cleaned = re.sub(r"^(?:\s*--(?:[^\n]*)\n|\s*/\*.*?\*/)+", "", statement, flags=re.DOTALL)
        m = re.match(r"^\s*([A-Za-z]+)", cleaned)
        return m.group(1).upper() if m else ""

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
        self.log_operation_start("Snowflake query execution", query_id)
        self.log_very_verbose(f"Executing query {query_id}: {query[:100]}...")

        start_time = mono_time()
        ledger = RequestLedger()

        own_cursor = False
        if hasattr(connection, "cursor"):
            cursor = connection.cursor()
            own_cursor = True
            stats_connection = connection
        else:
            cursor = connection
            stats_connection = getattr(connection, "connection", connection)

        try:
            with outside_query_timer():
                query_tag = self._format_query_tag(query_id)
                self.log_very_verbose(f"Setting query tag: {query_tag}")
                cursor.execute(f"ALTER SESSION SET QUERY_TAG = '{query_tag}'")

                query = self._apply_fork_safe_division(query)
                self.log_verbose(f"Executing query {query_id} on Snowflake")
                from benchbox.platforms.base.mysql_wire import split_sql_statements

                statements = split_sql_statements(query)
                statements_to_run = statements or [query]

                keywords = [self._first_statement_keyword(s) for s in statements_to_run]
                has_tx_control = any(kw in {"BEGIN", "START", "COMMIT", "ROLLBACK"} for kw in keywords)
                has_ddl = any(
                    kw in {"CREATE", "DROP", "ALTER", "TRUNCATE", "RENAME", "COMMENT", "GRANT", "REVOKE", "USE"}
                    for kw in keywords
                )
                use_explicit_tx = len(statements_to_run) > 1 and not has_tx_control and not has_ddl

            result = []
            start_time = mono_time()
            if use_explicit_tx:
                cursor.execute("BEGIN")
                ledger.add_request(REQUEST_KIND_BEGIN, self._statement_id_of(cursor))
                try:
                    for statement in statements_to_run:
                        cursor.execute(statement)
                        ledger.add_request(REQUEST_KIND_QUERY, self._statement_id_of(cursor))
                        result = cursor.fetchall()
                    cursor.execute("COMMIT")
                    ledger.add_request(REQUEST_KIND_COMMIT, self._statement_id_of(cursor))
                except Exception:
                    try:
                        cursor.execute("ROLLBACK")
                    except Exception as rollback_err:
                        self.log_very_verbose(f"Rollback failed: {rollback_err}")
                    raise
            else:
                for statement in statements_to_run:
                    cursor.execute(statement)
                    ledger.add_request(REQUEST_KIND_QUERY, self._statement_id_of(cursor))
                    result = cursor.fetchall()

            execution_time = elapsed_seconds(start_time)
            actual_row_count = len(result) if result else 0

            validation_result = None
            with outside_query_timer():
                final_statement_ids = ledger.statement_ids(REQUEST_KIND_QUERY)
                query_stats = self._get_query_statistics(
                    stats_connection, final_statement_ids[-1] if final_statement_ids else None
                )
                timing_fields = self.timing_fields_for(
                    stats_connection, ledger, rows=result, elapsed_seconds=execution_time
                )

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
                timing_fields=timing_fields,
            )

            result_dict["translated_query"] = None
            if self.gateway_endpoint is not None:
                result_dict["execution_engine"] = UNKNOWN_GATEWAY_ENGINE
            result_dict["query_statistics"] = query_stats
            if isinstance(query_stats, dict):
                query_stats = {**query_stats, "execution_time_seconds": execution_time}
            result_dict["resource_usage"] = query_stats

            if result_dict["status"] == "FAILED":
                self.log_operation_complete("Snowflake query execution", execution_time, "FAILED: validation error")
            else:
                self.log_verbose(f"Query {query_id} completed: {actual_row_count} rows in {execution_time:.3f}s")
                self.log_operation_complete(
                    "Snowflake query execution", execution_time, f"returned {actual_row_count} rows"
                )

        except Exception as e:
            execution_time = elapsed_seconds(start_time)
            self.log_verbose(f"Query {query_id} failed after {execution_time:.3f}s: {e}")
            self.log_operation_complete("Snowflake query execution", execution_time, f"FAILED: {e}")

            return {
                "query_id": query_id,
                "status": "FAILED",
                "execution_time_seconds": execution_time,
                "rows_returned": 0,
                "error": str(e),
                "error_type": type(e).__name__,
            }
        finally:
            if own_cursor:
                cursor.close()

        self._merge_plan_capture_into_result(result_dict, connection, query, query_id)

        return result_dict

    def get_query_plan(self, connection: Any, query: str) -> str | None:
        own_cursor = False
        if hasattr(connection, "cursor"):
            cursor = connection.cursor()
            own_cursor = True
        else:
            cursor = connection
        try:
            cursor.execute(f"EXPLAIN USING JSON {query}")
            row = cursor.fetchone()
            if not row or row[0] is None:
                return None
            return str(row[0])
        except Exception as e:
            from benchbox.platforms.base.result_capture import note_explain_error

            note_explain_error(e)
            self.logger.debug(f"Could not get query plan: {e}")
            return None
        finally:
            if own_cursor:
                cursor.close()

    def get_query_plan_parser(self):
        from benchbox.core.query_plans.parsers.snowflake import SnowflakeQueryPlanParser

        return SnowflakeQueryPlanParser()

    def _apply_fork_safe_division(self, query: str) -> str:
        from benchbox.utils.dialect_utils import apply_rewrite

        if "/" not in query:
            return query
        try:
            return apply_rewrite("safe_division", query, "snowflake")
        except Exception as e:
            self.log_very_verbose(f"Division safeguard skipped (unparseable Snowflake SQL): {e}")
            return query

    def relation_kinds(self, connection: Any, names: set[str]) -> dict[str, str]:
        return self.unambiguous_relation_kinds(self.relation_objects(connection, names))

    def relation_objects(
        self,
        connection: Any,
        names: set[str],
        information_schema: str = "information_schema",
        schema_sql: str = "CURRENT_SCHEMA()",
    ) -> list[tuple[str, str]]:
        cursor = connection.cursor()
        try:
            with self.catalog_lookup(names):
                cursor.execute(
                    f"SELECT table_name, table_type, is_iceberg, comment FROM {information_schema}.tables "
                    f"WHERE table_schema = {schema_sql}"
                )
                rows = cursor.fetchall()
        finally:
            cursor.close()
        objects = []
        for name, table_type, is_iceberg, comment in rows:
            if table_type in ("VIEW", "MATERIALIZED VIEW"):
                kind = VIEW
            elif table_type == "EXTERNAL TABLE" or (
                is_iceberg == "YES" and str(comment).startswith(_EXTERNAL_TABLE_MARK)
            ):
                kind = EXTERNAL_TABLE
            else:
                kind = TABLE
            objects.append((name, kind))
        return self.requested_objects(objects, names)

    @staticmethod
    def _schema_tables_sql(information_schema: str, schema: str) -> str:
        return (
            f"SELECT table_name FROM {information_schema}.tables "
            f"WHERE table_schema = {schema} AND table_type NOT LIKE '%VIEW'"
        )

    def _get_existing_tables(self, connection: Any) -> list[str]:
        cursor = connection.cursor()
        try:
            cursor.execute(self._schema_tables_sql("information_schema", "CURRENT_SCHEMA()"))
            return [row[0].lower() for row in cursor.fetchall()]
        finally:
            cursor.close()

    def _validate_data_integrity(
        self, benchmark, connection: Any, table_stats: dict[str, int]
    ) -> tuple[str, dict[str, Any]]:
        validation_details = {}

        try:
            accessible_tables = []
            inaccessible_tables = []

            actual_names: dict[str, str] = {}
            with suppress(Exception):
                actual_names = {name.lower(): name for name in self._get_existing_tables(connection)}

            cursor = connection.cursor()
            for table_name in table_stats:
                stored = actual_names.get(table_name.lower())
                candidates = [f'"{stored}"'] if stored else []
                candidates.append(table_name)
                probed = False
                for candidate in candidates:
                    try:
                        cursor.execute(f"SELECT 1 FROM {candidate} LIMIT 1")
                        cursor.fetchone()
                        accessible_tables.append(table_name)
                        probed = True
                        break
                    except Exception:
                        continue
                if not probed:
                    inaccessible_tables.append(table_name)

            if inaccessible_tables:
                validation_details["inaccessible_tables"] = inaccessible_tables
                validation_details["constraints_enabled"] = False
                return "FAILED", validation_details
            else:
                validation_details["accessible_tables"] = accessible_tables
                validation_details["constraints_enabled"] = True
                return "PASSED", validation_details

        except Exception as e:
            validation_details["constraints_enabled"] = False
            validation_details["integrity_error"] = str(e)
            return "FAILED", validation_details

    @staticmethod
    def _statement_id_of(cursor: Any) -> str | None:
        sfqid = getattr(cursor, "sfqid", None)
        return sfqid if isinstance(sfqid, str) and sfqid else None

    def probe_statement_id(self, cursor: Any) -> str | None:
        return self._statement_id_of(cursor)

    @staticmethod
    def _query_history_sql(columns: Sequence[str], statement_ids: Sequence[str]) -> str:
        id_list = ", ".join(f"'{statement_id}'" for statement_id in statement_ids)
        return f"""
                    SELECT
                        {", ".join(columns)}
                    FROM TABLE(INFORMATION_SCHEMA.QUERY_HISTORY(
                        END_TIME_RANGE_START => DATEADD('MINUTE', -{history_lookup_minutes(SNOWFLAKE_HISTORY_WINDOW_MINUTES)}, CURRENT_TIMESTAMP()),
                        END_TIME_RANGE_END => CURRENT_TIMESTAMP(),
                        RESULT_LIMIT => 10000
                    ))
                    WHERE QUERY_ID IN ({id_list})
                """

    @staticmethod
    def _valid_statement_ids(statement_ids: Sequence[str | None]) -> list[str]:
        return [sid for sid in statement_ids if sid and _STATEMENT_ID_PATTERN.fullmatch(sid)]

    def fetch_platform_timings(self, connection: Any, statement_ids: Sequence[str]) -> Mapping[str, StatementTiming]:
        wanted = list(dict.fromkeys(self._valid_statement_ids(statement_ids)))
        if not wanted:
            return {}
        found: dict[str, StatementTiming] = {}
        cursor = connection.cursor()
        try:
            for attempt in range(SNOWFLAKE_HISTORY_ATTEMPTS):
                pending = [sid for sid in wanted if sid not in found]
                cursor.execute(self._query_history_sql(SNOWFLAKE_TIMING_COLUMNS, pending))
                for row in cursor.fetchall():
                    values = dict(zip(SNOWFLAKE_TIMING_COLUMNS, row, strict=False))
                    statement_id = values["QUERY_ID"]
                    fields = {
                        name: number
                        for name in SNOWFLAKE_TIMING_COLUMNS[1:]
                        if (number := _numeric(values.get(name))) is not None
                    }
                    queue_parts = [fields[name] for name in SNOWFLAKE_QUEUE_COLUMNS if name in fields]
                    found[statement_id] = StatementTiming(
                        statement_id=statement_id,
                        fields=fields,
                        platform_ms=fields.get("TOTAL_ELAPSED_TIME"),
                        queue_ms=float(sum(queue_parts)) if queue_parts else None,
                        compile_ms=fields.get("COMPILATION_TIME"),
                        exec_ms=fields.get("EXECUTION_TIME"),
                    )
                if len(found) == len(wanted):
                    break
                if attempt + 1 < SNOWFLAKE_HISTORY_ATTEMPTS:
                    time.sleep(SNOWFLAKE_HISTORY_RETRY_DELAY_SECONDS * (2**attempt))
        finally:
            cursor.close()
        return found

    def _get_query_statistics(
        self, connection: Any, snowflake_query_id: str | None, max_retries: int = 0, initial_delay: float = 0.5
    ) -> dict[str, Any]:
        statement_ids = self._valid_statement_ids([snowflake_query_id])
        if not statement_ids:
            return {"note": "Snowflake query id unavailable; query statistics not retrieved", "retrieval_attempts": 0}

        cursor = connection.cursor()
        for attempt in range(max_retries + 1):
            try:
                cursor.execute(self._query_history_sql(SNOWFLAKE_STATISTICS_COLUMNS, statement_ids))

                result = cursor.fetchone()

                if result:
                    cursor.close()
                    return {
                        "snowflake_query_id": result[0],
                        "total_elapsed_time_ms": result[1],
                        "execution_time_ms": result[2],
                        "compilation_time_ms": result[3],
                        "bytes_scanned": result[4],
                        "rows_produced": result[5],
                        "credits_used_cloud_services": result[6],
                        "warehouse_size": result[7],
                        "cluster_number": result[8],
                        "retrieval_attempts": attempt + 1,
                    }
                else:
                    if attempt < max_retries:
                        delay = initial_delay * (2**attempt)
                        self.logger.debug(
                            f"Query statistics not yet available for {snowflake_query_id}, "
                            f"retrying in {delay:.1f}s (attempt {attempt + 1}/{max_retries})"
                        )
                        time.sleep(delay)
                    else:
                        cursor.close()
                        return {
                            "note": f"Query statistics not available after {max_retries + 1} attempts. "
                            "Statistics may appear in query history later.",
                            "retrieval_attempts": max_retries + 1,
                        }

            except Exception as exc:
                cursor.close()
                return {
                    "statistics_error": f"{type(exc).__name__}: query statistics retrieval failed",
                    "retrieval_attempts": attempt + 1,
                }

        cursor.close()
        return {"note": "Query statistics not yet available", "retrieval_attempts": max_retries + 1}

    def _get_platform_metadata(self, connection: Any) -> dict[str, Any]:
        metadata = {
            "platform": self.platform_name,
            "account": self.account,
            "warehouse": self.warehouse,
            "database": self.database,
            "schema": self.schema,
            "result_cache_enabled": not self.disable_result_cache,
        }

        cursor = connection.cursor()
        degraded = False

        try:
            cursor.execute("SELECT CURRENT_VERSION()")
            result = cursor.fetchone()
            version = self._row_value(result, 0)
            metadata["snowflake_version"] = version if version is not None else "unknown"
            degraded = degraded or version is None

            cursor.execute("""
                SELECT
                    CURRENT_USER(),
                    CURRENT_ROLE(),
                    CURRENT_WAREHOUSE(),
                    CURRENT_DATABASE(),
                    CURRENT_SCHEMA(),
                    CURRENT_REGION(),
                    CURRENT_ACCOUNT()
            """)
            result = cursor.fetchone()
            if result:
                session_keys = (
                    "current_user",
                    "current_role",
                    "current_warehouse",
                    "current_database",
                    "current_schema",
                    "current_region",
                    "current_account",
                )
                metadata["session_info"] = {key: self._row_value(result, i) for i, key in enumerate(session_keys)}
                degraded = degraded or len(result) < len(session_keys)
            else:
                degraded = True

            cursor.execute(f"""
                SHOW WAREHOUSES LIKE '{self.warehouse}'
            """)
            wh_result = cursor.fetchall()
            if wh_result:
                wh_info = wh_result[0]
                columns = self._row_by_column_name(cursor, wh_info)
                metadata["warehouse_info"] = {key: columns.get(key) for key in self._WAREHOUSE_INFO_COLUMNS}
                degraded = degraded or not columns.keys() >= set(self._WAREHOUSE_INFO_COLUMNS)
            else:
                degraded = True

            from benchbox.platforms.snowflake_introspection import normalize_snowflake_schema

            cursor.execute(
                """
                SELECT
                    TABLE_NAME,
                    ROW_COUNT,
                    BYTES,
                    RETENTION_TIME,
                    CREATED,
                    LAST_ALTERED,
                    CLUSTERING_KEY
                FROM INFORMATION_SCHEMA.TABLES
                WHERE TABLE_SCHEMA = %s
                AND TABLE_TYPE = 'BASE TABLE'
                """,
                (normalize_snowflake_schema(self.schema),),
            )
            tables = cursor.fetchall()
            metadata["tables"] = [self._table_metadata_row(row) for row in tables]
            degraded = degraded or any(len(row) < 7 for row in tables)

        except Exception as e:
            metadata["metadata_error"] = str(e)
            degraded = True
        finally:
            cursor.close()

        if degraded:
            metadata["metadata_degraded"] = True
        return metadata

    def analyze_table(self, connection: Any, table_name: str) -> None:
        cursor = connection.cursor()
        try:
            physical_table = self.resolve_physical_table(table_name, connection)
            cursor.execute(f"ALTER TABLE {physical_table} RECLUSTER")
            self.logger.info(f"Triggered reclustering for table {physical_table}")
        finally:
            cursor.close()

    def get_tuning_introspector(self):
        from benchbox.platforms.base import tuning_trust

        return tuning_trust.snowflake_tuning_introspector(self.schema)

    def close_connection(self, connection: Any) -> None:
        try:
            if connection and hasattr(connection, "close"):
                connection.close()
        except Exception as e:
            self.logger.warning(f"Error closing connection: {e}")

    _supported_tuning_type_names = ("CLUSTERING", "PARTITIONING")

    def generate_tuning_clause(self, table_tuning) -> str:
        if not table_tuning or not table_tuning.has_any_tuning():
            return ""

        clauses = []

        try:
            from benchbox.core.tuning.interface import TuningType

            cluster_columns = table_tuning.get_columns_by_type(TuningType.CLUSTERING)
            if cluster_columns:
                sorted_cols = sorted(cluster_columns, key=lambda col: col.order)
                column_names = [col.name for col in sorted_cols]

                cluster_clause = f"CLUSTER BY ({', '.join(column_names)})"
                clauses.append(cluster_clause)

            partition_columns = table_tuning.get_columns_by_type(TuningType.PARTITIONING)
            if partition_columns and not cluster_columns:
                sorted_cols = sorted(partition_columns, key=lambda col: col.order)
                column_names = [col.name for col in sorted_cols]

                cluster_clause = f"CLUSTER BY ({', '.join(column_names)})"
                clauses.append(cluster_clause)

        except ImportError:
            pass

        return " ".join(clauses)

    def _reset_run_scoped_state(self) -> None:
        super()._reset_run_scoped_state()
        self._resume_recluster_tables = set()

    def _pending_resume_recluster(self) -> set[str]:
        pending = getattr(self, "_resume_recluster_tables", None)
        if pending is None:
            pending = set()
            self._resume_recluster_tables = pending
        return pending

    def apply_post_load_tunings(self, table_name: str, effective_config: Any, connection: Any) -> bool:
        physical_table = self.resolve_physical_table(table_name, connection)
        pending = self._pending_resume_recluster()
        if physical_table not in pending:
            return False
        pending.discard(physical_table)
        cursor = connection.cursor()
        try:
            cursor.execute(f"ALTER TABLE {physical_table} RESUME RECLUSTER")
            self.logger.info(f"Enabled automatic clustering for {physical_table}")
        except Exception as e:
            self.logger.warning(f"Could not enable automatic clustering for {physical_table}: {e}")
            self.note_post_load_maintenance_failure()
        finally:
            cursor.close()
        return True

    def apply_table_tunings(self, table_tuning, connection: Any) -> None:
        if not table_tuning or not table_tuning.has_any_tuning():
            return

        table_name = self.resolve_physical_table(table_tuning.table_name, connection)
        self.logger.info(f"Applying Snowflake tunings for table: {table_name}")

        cursor = connection.cursor()
        try:
            from benchbox.core.tuning.interface import TuningType
            from benchbox.platforms.snowflake_introspection import normalize_snowflake_schema, parse_clustering_key

            cluster_columns = table_tuning.get_columns_by_type(TuningType.CLUSTERING)
            partition_columns = table_tuning.get_columns_by_type(TuningType.PARTITIONING)

            clustering_columns = []
            if cluster_columns:
                sorted_cols = sorted(cluster_columns, key=lambda col: col.order)
                clustering_columns = [col.name for col in sorted_cols]
            elif partition_columns:
                sorted_cols = sorted(partition_columns, key=lambda col: col.order)
                clustering_columns = [col.name for col in sorted_cols]

            if clustering_columns:
                cursor.execute(
                    """
                        SELECT CLUSTERING_KEY, AUTO_CLUSTERING_ON
                        FROM INFORMATION_SCHEMA.TABLES
                        WHERE TABLE_SCHEMA = %s
                        AND TABLE_NAME = %s
                    """,
                    (normalize_snowflake_schema(self.schema), table_name),
                )
                result = cursor.fetchone()
                current_clustering = result[0] if result and result[0] else None
                automatic_clustering_value = result[1] if result and len(result) > 1 else None
                automatic_clustering_on = automatic_clustering_value is True or str(
                    automatic_clustering_value
                ).strip().upper() in {
                    "ON",
                    "TRUE",
                    "1",
                }

                desired_clustering = f"({', '.join(clustering_columns)})"
                cluster_sql = f"ALTER TABLE {table_name} CLUSTER BY ({', '.join(clustering_columns)})"

                clustering_matches = parse_clustering_key(current_clustering) == parse_clustering_key(
                    desired_clustering
                )
                if not clustering_matches:
                    try:
                        cursor.execute(cluster_sql)
                        self.logger.info(f"Applied clustering key to {table_name}: {', '.join(clustering_columns)}")

                        if len(clustering_columns) <= 4:
                            self._pending_resume_recluster().add(table_name)

                    except Exception as e:
                        self.logger.warning(f"Failed to apply clustering key to {table_name}: {e}")
                else:
                    self.logger.info(f"Table {table_name} already has desired clustering key: {current_clustering}")
                    ledger = getattr(self, "_applied_tuning_ledger", None)
                    if ledger is not None:
                        from benchbox.core.tuning.applied_ledger import SATISFIED_BY_PREEXISTING_STATE

                        ledger.record_satisfied(
                            cluster_sql,
                            SATISFIED_BY_PREEXISTING_STATE,
                            "already present in Snowflake catalog; ALTER skipped",
                        )

                    if len(clustering_columns) <= 4 and not automatic_clustering_on:
                        self._pending_resume_recluster().add(table_name)

            sort_columns = table_tuning.get_columns_by_type(TuningType.SORTING)
            if sort_columns and not clustering_columns:
                sorted_cols = sorted(sort_columns, key=lambda col: col.order)
                column_names = [col.name for col in sorted_cols]
                self.logger.info(
                    f"Sorting in Snowflake achieved via clustering for table {table_name}: {', '.join(column_names)}"
                )

            distribution_columns = table_tuning.get_columns_by_type(TuningType.DISTRIBUTION)
            if distribution_columns:
                self.logger.warning(
                    f"Distribution tuning not applicable for Snowflake's shared-nothing architecture on table: {table_name}"
                )

        except ImportError:
            self.logger.warning("Tuning interface not available - skipping tuning application")
        except Exception as e:
            raise ValueError(f"Failed to apply tunings to Snowflake table {table_name}: {e}") from e
        finally:
            cursor.close()

    def apply_unified_tuning(self, unified_config: UnifiedTuningConfiguration, connection: Any) -> None:
        from benchbox.platforms.base.tuning_config import apply_standard_unified_tuning

        apply_standard_unified_tuning(self, unified_config, connection)

    def apply_platform_optimizations(self, platform_config: PlatformOptimizationConfiguration, connection: Any) -> None:
        if not platform_config:
            return

        self.logger.info("Snowflake platform optimizations stored for warehouse and session management")

    apply_constraint_configuration = make_informational_constraint_applier(
        "Primary key constraints enabled for Snowflake (informational only, applied during table creation)",
        "Foreign key constraints enabled for Snowflake (informational only, applied during table creation)",
    )


_build_snowflake_config = make_registered_platform_config_builder(
    "snowflake",
    __name__,
    "Snowflake",
    "snowflake-connector-python",
    [
        "account",
        "compute_resource",
        "compute_size",
        "schema",
        "username",
        "password",
        "role",
        "edition",
        "authenticator",
        "private_key_path",
        "private_key_passphrase",
    ],
)
