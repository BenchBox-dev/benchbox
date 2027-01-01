# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import logging
import os
import posixpath
import re
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from benchbox.core.dataframe.schema_utils import get_benchmark_schema_columns
from benchbox.core.deployment import DEPLOYMENT_SELECTOR_OPTION
from benchbox.core.exceptions import ConfigurationError
from benchbox.platforms.base.adapter import DriverIsolationCapability
from benchbox.platforms.base.config_utils import make_registered_platform_config_builder
from benchbox.platforms.base.data_loading import (
    ClickHouseNativeHandler,
    FileFormatRegistry,
    resolve_adapter_data_source,
)
from benchbox.platforms.base.dataset_upload import (
    dataset_identity,
    refuse_ignored_sources,
    require_source_files,
    upload_benchmark_tables,
)
from benchbox.platforms.base.external_objects import (
    CREATE,
    KEEP,
    TABLE,
    VIEW,
    ExternalDefinition,
    UploadManifests,
)
from benchbox.platforms.base.runtime_metadata import build_default_normalized_result_metadata, with_canonical_compute
from benchbox.platforms.clickhouse import ClickHouseAdapter
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.iceberg_layout import is_iceberg_directory
from benchbox.utils.open_table_files import live_table_files

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from benchbox.core.tuning.interface import TuningColumn


def _compact_metadata(payload: Mapping[str, Any]) -> dict[str, Any]:
    return {str(key): value for key, value in payload.items() if value not in (None, "", {}, [], ())}


def _names_contain_glob_syntax(names: list[str]) -> bool:
    return any(char in name for name in names for char in ("*", "?", "{", "["))


_FILE_VIEW_QUERY = re.compile(
    r"SELECT\s+\*\s+FROM\s+(s3|gcs|iceberg)\('((?:\\.|[^'\\])*)'((?:'(?:\\.|[^'\\])*'|[^()'])*)\)", re.IGNORECASE
)
_VIEW_ARGUMENT = re.compile(r"'(?:\\.|[^'\\])*'|[^,\s]+")


def _staged_parquet_columns(table: str, files: list[Path]) -> list[str] | None:
    parquet = [FileFormatRegistry.get_base_data_extension(path) == ".parquet" for path in files]
    if not any(parquet):
        return None
    if not all(parquet):
        raise ConfigurationError(
            f"Table '{table}' mixes Parquet and text files, which ClickHouse Cloud staging cannot load "
            "with one format. Regenerate the table as Parquet only or text only."
        )
    ClickHouseNativeHandler._expected_parquet_rows(table, files)
    return ClickHouseNativeHandler._insert_columns(files[0], "Parquet", None)


def _plan_staged_tables(data_files: Mapping[str, list[Path]]) -> dict[str, tuple[list[Path], list[str] | None]]:
    planned = {}
    for table, paths in data_files.items():
        files = [path for path in paths if path.exists() and path.stat().st_size > 0]
        planned[table] = files, _staged_parquet_columns(table, files) if files else None
    return planned


def _staged_insert_sql(table: str, columns: list[str] | None, sql_fn: str, url: str, key: str, secret: str) -> str:
    source = f"{sql_fn}('{url}', '{key}', '{secret}', '{'Parquet' if columns else 'CSVWithNames'}')"
    if not columns:
        return f"INSERT INTO {table} SELECT * FROM {source}"
    names = ", ".join(columns)
    return f"INSERT INTO {table} ({names}) SELECT {names} FROM {source}"


class ClickHouseCloudAdapter(ClickHouseAdapter):
    plan_capture_phase_eligible = True

    driver_isolation_capability = DriverIsolationCapability.FEASIBLE_CLIENT_ONLY
    supports_external_tables = True

    def __init__(self, **config):
        config[DEPLOYMENT_SELECTOR_OPTION] = "cloud"
        config["_is_cloud_subclass"] = True

        self._apply_cloud_defaults(config)

        super().__init__(**config)
        self.deployment_selected = "managed"
        self.deployment_selected_class = "managed"
        config.pop("_is_cloud_subclass", None)

        logger.info(f"ClickHouse Cloud adapter initialized for host: {self.host}")

    def _apply_cloud_defaults(self, config: dict[str, Any]) -> None:
        if "host" not in config or not config["host"]:
            config["host"] = os.environ.get("CLICKHOUSE_CLOUD_HOST")

        if "password" not in config or not config["password"]:
            config["password"] = os.environ.get("CLICKHOUSE_CLOUD_PASSWORD")

        if "oauth_token" not in config or not config["oauth_token"]:
            config["oauth_token"] = os.environ.get("CLICKHOUSE_CLOUD_OAUTH_TOKEN")

        if "username" not in config or not config["username"]:
            config["username"] = os.environ.get("CLICKHOUSE_CLOUD_USER", "default")

        if "s3_staging_url" not in config or not config["s3_staging_url"]:
            config["s3_staging_url"] = os.environ.get("CLICKHOUSE_CLOUD_S3_STAGING_URL")

        if "s3_region" not in config or not config["s3_region"]:
            config["s3_region"] = os.environ.get("CLICKHOUSE_CLOUD_S3_REGION")

        if "gcs_staging_url" not in config or not config["gcs_staging_url"]:
            config["gcs_staging_url"] = os.environ.get("CLICKHOUSE_CLOUD_GCS_STAGING_URL")

    @property
    def platform_name(self) -> str:
        return "ClickHouse Cloud"

    def _build_ctas_sort_sql(self, table_name: str, sort_columns: list[TuningColumn]) -> str | None:
        try:
            mode, _method = self.resolve_sorted_ingestion_strategy()
        except ValueError as exc:
            raise ValueError(
                "ClickHouse Cloud does not support post-load sorted ingestion. "
                "Define table ORDER BY keys at CREATE TABLE time instead."
            ) from exc

        if mode == "off":
            return None
        raise ValueError(
            "ClickHouse Cloud does not support post-load sorted ingestion. "
            "Define table ORDER BY keys at CREATE TABLE time instead."
        )

    @staticmethod
    def add_cli_arguments(parser) -> None:
        cloud_group = parser.add_argument_group("ClickHouse Cloud Arguments")
        cloud_group.add_argument(
            "--host",
            type=str,
            help="ClickHouse Cloud hostname (e.g., abc123.us-east-2.aws.clickhouse.cloud)",
        )
        cloud_group.add_argument(
            "--password",
            type=str,
            help="ClickHouse Cloud password (or use CLICKHOUSE_CLOUD_PASSWORD env)",
        )
        cloud_group.add_argument(
            "--clickhouse-cloud-oauth-token",
            type=str,
            help="OAuth/bearer token for authentication (or use CLICKHOUSE_CLOUD_OAUTH_TOKEN env). "
            "When provided, this is used instead of username/password.",
        )
        cloud_group.add_argument(
            "--username",
            type=str,
            default="default",
            help="Username (default: 'default')",
        )
        cloud_group.add_argument(
            "--database",
            type=str,
            default="default",
            help="Database name (default: 'default')",
        )

        staging_group = parser.add_argument_group("ClickHouse Cloud Storage Staging")
        staging_group.add_argument(
            "--clickhouse-cloud-s3-staging-url",
            type=str,
            help="S3 URL for staging data files during loading (e.g., s3://bucket/benchbox-staging/). "
            "Or use CLICKHOUSE_CLOUD_S3_STAGING_URL env var.",
        )
        staging_group.add_argument(
            "--clickhouse-cloud-s3-region",
            type=str,
            help="AWS region for the S3 staging bucket (e.g., us-east-1). Or use CLICKHOUSE_CLOUD_S3_REGION env var.",
        )
        staging_group.add_argument(
            "--clickhouse-cloud-gcs-staging-url",
            type=str,
            help="GCS URL for staging data files during loading (e.g., gs://bucket/benchbox-staging/). "
            "Or use CLICKHOUSE_CLOUD_GCS_STAGING_URL env var.",
        )

    @classmethod
    def from_config(cls, config: dict[str, Any]):
        adapter_config: dict[str, Any] = {}

        for key in [
            "compute_resource",
            "host",
            "password",
            "username",
            "database",
            "oauth_token",
            "region",
            "cloud_region",
            "cloud_provider",
            "service_name",
            "service_tier",
            "compute_size",
        ]:
            if key in config and config[key] is not None:
                adapter_config[key] = config[key]

        for key in [
            "max_memory_usage",
            "max_execution_time",
            "max_threads",
            "disable_result_cache",
            "compression",
            "optimize_after_load",
        ]:
            if key in config and config[key] is not None:
                adapter_config[key] = config[key]

        for key in ["s3_staging_url", "s3_region", "gcs_staging_url"]:
            if key in config and config[key] is not None:
                adapter_config[key] = config[key]

        if "benchmark" in config:
            adapter_config["benchmark"] = config["benchmark"]

        for key in [
            "tuning_config",
            "tuning_enabled",
            "unified_tuning_configuration",
            "tuning_source",
            "tuning_source_file",
        ]:
            if key in config:
                adapter_config[key] = config[key]

        return cls(**adapter_config)

    def get_platform_info(self, connection: Any = None) -> dict[str, Any]:
        info = super().get_platform_info(connection)
        info.setdefault("configuration", {})
        info["platform_type"] = "clickhouse-cloud"
        info["platform_name"] = "ClickHouse Cloud"
        info["connection_mode"] = "cloud"
        info["configuration"]["deployment"] = "managed"
        info["configuration"]["host"] = getattr(self, "host", None)
        info["configuration"]["port"] = getattr(self, "port", None)
        info["configuration"]["database"] = getattr(self, "database", None)
        info["configuration"]["secure"] = getattr(self, "secure", None)
        info["configuration"]["region"] = self.platform_config.get("region") or self.platform_config.get("cloud_region")
        info["configuration"]["cloud_provider"] = self.platform_config.get("cloud_provider")
        info["configuration"]["service_id"] = self.platform_config.get("compute_resource")
        info["configuration"]["service_name"] = self.platform_config.get("service_name")
        info["configuration"]["service_tier"] = self.platform_config.get("service_tier")
        info["configuration"]["compute_size"] = self.platform_config.get("compute_size")

        if getattr(self, "oauth_token", None):
            info["configuration"]["auth_method"] = "oauth"
        else:
            info["configuration"]["auth_method"] = "password"

        if getattr(self, "s3_staging_url", None):
            info["configuration"]["s3_staging_url"] = self.s3_staging_url
        if getattr(self, "s3_region", None):
            info["configuration"]["s3_region"] = self.s3_region
        if getattr(self, "gcs_staging_url", None):
            info["configuration"]["gcs_staging_url"] = self.gcs_staging_url

        return info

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
        host_metadata = self._clickhouse_cloud_host_metadata(config.get("host"))

        metadata["platform_deployment"] = self._clickhouse_cloud_deployment_metadata(config)
        metadata["platform_cloud"] = self._clickhouse_cloud_cloud_metadata(config, host_metadata)
        metadata["platform_compute"] = with_canonical_compute(
            metadata.get("platform_compute"),
            self._clickhouse_cloud_compute_metadata(config, compute, host_metadata),
        )
        metadata["platform_storage"] = self._clickhouse_cloud_storage_metadata(config)
        return metadata

    @staticmethod
    def _clickhouse_cloud_host_metadata(host: Any) -> dict[str, Any]:
        host_value = str(host or "").strip().lower()
        if not host_value:
            return {}
        parsed = urlparse(host_value if "://" in host_value else f"//{host_value}")
        hostname = parsed.hostname or host_value.split("/", 1)[0].split(":", 1)[0]
        labels = hostname.split(".")
        metadata: dict[str, Any] = {"service_endpoint": hostname}
        if len(labels) >= 5 and labels[-2:] == ["clickhouse", "cloud"]:
            provider = labels[-3]
            if provider in {"aws", "gcp", "azure"}:
                metadata["provider"] = provider
                metadata["region"] = labels[-4]
                metadata["service_id"] = ".".join(labels[:-4]) or None
        return _compact_metadata(metadata)

    def _clickhouse_cloud_deployment_metadata(self, config: Mapping[str, Any]) -> dict[str, Any]:
        return _compact_metadata(
            {
                "deployment_type": "managed_cloud",
                "connection_mode": "cloud",
                "endpoint_class": "cloud_endpoint",
                "metadata_source": "requested",
                "collection_status": "partial",
                "selected": self.deployment_selected,
                "selected_class": self.deployment_selected_class,
                "service_endpoint": config.get("host"),
                "port": config.get("port"),
                "secure": config.get("secure"),
                "auth_method": config.get("auth_method"),
                "database": config.get("database"),
            }
        )

    @staticmethod
    def _clickhouse_cloud_cloud_metadata(
        config: Mapping[str, Any],
        host_metadata: Mapping[str, Any],
    ) -> dict[str, Any]:
        provider = config.get("cloud_provider") or host_metadata.get("provider")
        provider = str(provider).lower() if provider else None
        region = config.get("region") or config.get("cloud_region") or host_metadata.get("region")
        explicit_location = bool(config.get("cloud_provider") or config.get("region") or config.get("cloud_region"))
        inferred_location = bool(host_metadata.get("provider") or host_metadata.get("region"))
        source = "requested" if explicit_location else "inferred" if inferred_location else "requested"
        has_cloud_metadata = bool(provider or region or config.get("host"))
        return _compact_metadata(
            {
                "provider": provider,
                "region": region,
                "workspace": config.get("service_id") or host_metadata.get("service_id"),
                "service_endpoint": config.get("host"),
                "region_collection_status": "available" if region else "unavailable",
                "source": source if has_cloud_metadata else "unavailable",
                "collection_status": "partial" if has_cloud_metadata else "unavailable",
            }
        )

    @staticmethod
    def _clickhouse_cloud_compute_metadata(
        config: Mapping[str, Any],
        compute: Mapping[str, Any],
        host_metadata: Mapping[str, Any],
    ) -> dict[str, Any]:
        observed = bool(compute.get("system_settings") or compute.get("build_options"))
        service_id = config.get("compute_resource") or config.get("service_id") or host_metadata.get("service_id")
        has_compute_metadata = bool(
            observed
            or service_id
            or config.get("service_name")
            or config.get("service_tier")
            or config.get("compute_size")
            or config.get("result_cache_enabled") is not None
        )
        return _compact_metadata(
            {
                "service_model": "managed",
                "service_id": service_id,
                "service_name": config.get("service_name"),
                "service_tier": config.get("service_tier"),
                "compute_size": config.get("compute_size"),
                "result_cache_enabled": config.get("result_cache_enabled"),
                "system_settings": compute.get("system_settings"),
                "build_options": compute.get("build_options"),
                "source": "observed" if observed else "requested" if has_compute_metadata else "unavailable",
                "collection_status": "available" if observed else "partial" if has_compute_metadata else "unavailable",
            }
        )

    @classmethod
    def _clickhouse_cloud_storage_metadata(cls, config: Mapping[str, Any]) -> dict[str, Any]:
        staging_url = config.get("s3_staging_url") or config.get("gcs_staging_url")
        staging = cls._clickhouse_cloud_staging_metadata(staging_url)
        if config.get("s3_region"):
            staging["region"] = config.get("s3_region")
        has_staging = bool(staging_url)
        return _compact_metadata(
            {
                "table_format": "MergeTree",
                "staging_location": staging_url,
                "staging_url_type": staging.get("type"),
                "staging_url_type_status": "available" if has_staging else "unavailable",
                "bucket": staging.get("bucket"),
                "prefix": staging.get("prefix"),
                "region": staging.get("region"),
                "source": "requested" if has_staging else "inferred",
                "collection_status": "partial",
            }
        )

    @staticmethod
    def _clickhouse_cloud_staging_metadata(staging_url: Any) -> dict[str, Any]:
        url = str(staging_url or "")
        if url.startswith("s3://"):
            bucket, prefix = ClickHouseCloudAdapter._parse_s3_url(url)
            return {"type": "s3", "bucket": bucket, "prefix": prefix}
        if url.startswith("gs://"):
            bucket, prefix = ClickHouseCloudAdapter._parse_gcs_url(url)
            return {"type": "gcs", "bucket": bucket, "prefix": prefix}
        return {}

    def load_data(
        self, benchmark, connection: Any, data_dir: Path
    ) -> tuple[dict[str, int], float, dict[str, Any] | None]:
        if getattr(self, "s3_staging_url", None):
            return self._load_data_via_s3(benchmark, connection, data_dir)
        elif getattr(self, "gcs_staging_url", None):
            return self._load_data_via_gcs(benchmark, connection, data_dir)
        else:
            return super().load_data(benchmark, connection, data_dir)

    def validate_external_table_requirements(self) -> None:
        if not getattr(self, "s3_staging_url", None) and not getattr(self, "gcs_staging_url", None):
            raise ValueError(
                "ClickHouse Cloud external mode requires cloud staging URL. "
                "Set --platform-option s3_staging_url=s3://bucket/prefix/ or "
                "--platform-option gcs_staging_url=gs://bucket/prefix/."
            )

    def create_external_tables(
        self, benchmark: Any, connection: Any, data_dir: Path
    ) -> tuple[dict[str, int], float, dict[str, Any] | None]:
        self.validate_external_table_requirements()
        return self._create_external_views(benchmark, connection, data_dir)

    @staticmethod
    def _normalize_external_file_inputs(file_paths: Any) -> tuple[list[Path], list[str]]:
        normalized_paths = file_paths if isinstance(file_paths, list) else [file_paths]
        local_paths: list[Path] = []
        cloud_uris: list[str] = []

        for file_path in normalized_paths:
            file_str = str(file_path)
            if file_str.startswith(("s3://", "gs://", "https://")):
                cloud_uris.append(file_str)
                continue

            local_paths.append(Path(file_path))

        return local_paths, cloud_uris

    @staticmethod
    def _exact_uri_pattern(table: str, uris: list[str]) -> str:
        uris = list(dict.fromkeys(uris))
        if len(uris) == 1:
            return uris[0]
        unlistable = [uri for uri in uris if set("{},") & set(uri)]
        if unlistable:
            raise ValueError(
                f"ClickHouse cannot read several files for table '{table}' when a URI contains a brace or "
                f"comma: {', '.join(unlistable)}. Rename the files or supply one URI."
            )
        common = os.path.commonprefix(uris)
        common = common[: common.rfind("/") + 1]
        if common.count("/") < 3:
            raise ValueError(f"ClickHouse external files for table '{table}' must be in one bucket.")
        return f"{common}{{{','.join(uri[len(common) :] for uri in uris)}}}"

    def _external_view_source(
        self, table: str, file_paths: Any, scheme: str
    ) -> tuple[str, list[tuple[Path, str]], str]:
        local_paths, listed_uris = self._normalize_external_file_inputs(file_paths)
        require_source_files(table, local_paths)
        cloud_uris = [uri for uri in listed_uris if uri.startswith(f"{scheme}://")]
        iceberg_local = next((path for path in local_paths if is_iceberg_directory(path)), None)
        parquet_locals = [(path, path.name) for path in local_paths if path.suffix.lower() == ".parquet"]
        iceberg_uris = [uri for uri in cloud_uris if "/metadata" in uri]
        parquet_uris = [uri for uri in cloud_uris if uri.lower().endswith(".parquet")]
        read: set[Path | str]
        if iceberg_local is not None:
            source = "iceberg", [], str(iceberg_local)
            read = {path for path in local_paths if path.is_relative_to(iceberg_local)}
        elif iceberg_uris:
            root = iceberg_uris[0].split("/metadata", 1)[0] + "/"
            source = "iceberg", [], root
            read = {uri for uri in cloud_uris if f"{uri.rstrip('/')}/".startswith(root)}
        elif parquet_locals:
            source = "parquet", parquet_locals, ""
            read = {path for path, _ in parquet_locals}
        elif parquet_uris:
            source = "parquet", [], self._exact_uri_pattern(table, parquet_uris)
            read = set(parquet_uris)
        else:
            raise ValueError(
                f"ClickHouse external mode requires Iceberg directories or Parquet files for table "
                f"'{table}'. No supported sources were found."
            )
        refuse_ignored_sources(table, source[0], [path for path in (*local_paths, *listed_uris) if path not in read])
        if iceberg_local is not None:
            return "iceberg", live_table_files(iceberg_local, "iceberg"), str(iceberg_local)
        return source

    def _select_external_sources(self, benchmark: Any, tables: Mapping[str, Any]) -> dict[str, Any]:
        scheme = "s3" if self.s3_staging_url else "gs"
        return {name.lower(): self._external_view_source(name.lower(), paths, scheme) for name, paths in tables.items()}

    def _external_view_keys(self, use_s3: bool) -> tuple[str, str]:
        key_variable, secret_variable = (
            ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY") if use_s3 else ("GCS_HMAC_ACCESS_KEY", "GCS_HMAC_SECRET")
        )
        key = os.environ.get(key_variable, "").replace("'", "''")
        secret = os.environ.get(secret_variable, "").replace("'", "''")
        if key or secret:
            self.logger.warning(
                f"{'AWS' if use_s3 else 'GCS HMAC'} credentials will be embedded in ClickHouse VIEW definitions and may "
                f"appear in server query logs. Consider using a named {'S3' if use_s3 else 'GCS'} connection instead."
            )
        return key, secret

    def _create_external_views(
        self, benchmark: Any, connection: Any, data_dir: Path
    ) -> tuple[dict[str, int], float, dict[str, Any] | None]:
        from benchbox.platforms.base.cloud_spark.staging import CloudSparkStaging
        from benchbox.platforms.base.data_loading import resolve_adapter_data_source

        use_s3 = bool(getattr(self, "s3_staging_url", None))
        scheme, staging_url = ("s3", self.s3_staging_url) if use_s3 else ("gs", self.gcs_staging_url)
        try:
            if use_s3:
                import boto3
            else:
                from google.cloud import storage as gcs_storage
        except ImportError:
            package = "boto3" if use_s3 else "google-cloud-storage"
            raise ImportError(
                f"{package} is required for ClickHouse Cloud external mode with {'S3' if use_s3 else 'GCS'} staging.\n"
                f"Install with: uv add {package}"
            ) from None

        start_time = mono_time()
        table_stats: dict[str, int] = {}
        data_files = resolve_adapter_data_source(self, benchmark, data_dir).tables
        bucket, prefix = (self._parse_s3_url if use_s3 else self._parse_gcs_url)(staging_url)
        root = posixpath.join(f"{scheme}://{bucket}", prefix.strip("/"), "datasets")
        sources = self._select_external_sources(benchmark, data_files)
        self.record_external_formats({table: source[0] for table, source in sources.items()})
        existing = self._existing_file_views(connection, set(sources))
        key, secret = self._external_view_keys(use_s3)

        def staging_client() -> Any:
            staging = CloudSparkStaging.from_uri(root)
            if use_s3:
                region = getattr(self, "s3_region", None)
                staging._client = boto3.client("s3", **({"region_name": region} if region else {}))
            else:
                staging._client = gcs_storage.Client()
            return staging

        def view_url(table: str, uploaded: Mapping[str, str]) -> str:
            file_format, _, url = sources[table]
            if table in uploaded:
                url = uploaded[table] if file_format == "iceberg" else f"{uploaded[table]}*.parquet"
            return url

        def upload(file_format: str, before_upload: Any = None) -> dict[str, str]:
            return upload_benchmark_tables(
                staging,
                benchmark,
                root_uri=root,
                file_format=file_format,
                platform_name=self.platform_name,
                tables={table: source[1] for table, source in local.items() if source[0] == file_format},
                manifest_dir=data_dir,
                force=self.force_upload,
                iceberg_directories={
                    table: Path(source[2]) for table, source in local.items() if source[0] == "iceberg"
                },
                before_upload=before_upload,
            )[0]

        local = {table: source for table, source in sources.items() if source[1]}
        staging = staging_client() if local else None
        formats = sorted({source[0] for source in local.values()})
        planned = {table: view_url(table, {}) for table in sources.keys() - local.keys()}

        def record(uris: Mapping[str, str], _: Mapping[str, str]) -> bool:
            planned.update({table: view_url(table, uris) for table in uris})
            return False

        for file_format in formats:
            upload(file_format, record)
        manifests = UploadManifests(staging_client, root)
        declared = get_benchmark_schema_columns(benchmark)
        actions = self.plan_external_tables(
            {
                table: ExternalDefinition(
                    url,
                    sources[table][0],
                    tuple((column["name"], "") for column in declared.get(table.lower(), [])),
                    "keys of this run" if key and secret and table in local else "",
                )
                for table, url in planned.items()
            },
            existing,
            benchmark=dataset_identity(benchmark)[0],
            manifests=manifests,
        )
        locations: dict[str, str] = {}
        for file_format in formats:
            locations.update(upload(file_format))

        kept = {
            table
            for table in sources
            if actions[table] == KEEP
            and not (
                (key and secret)
                and (manifests.read(table, existing[table].location) or {}).get("benchmark")
                == dataset_identity(benchmark)[0]
            )
        }
        table_stats.update(self._count_kept_views(connection, [table for table in sources if table in kept]))
        for table, (file_format, _, _) in sources.items():
            if table in kept:
                continue
            url = view_url(table, locations)
            if not use_s3:
                url = url.replace("gs://", "https://storage.googleapis.com/")
            escaped_url = url.replace("'", "''")
            if file_format == "iceberg":
                source_expr = f"iceberg('{escaped_url}', '{key}', '{secret}')"
            else:
                source_expr = f"{'s3' if use_s3 else 'gcs'}('{escaped_url}', '{key}', '{secret}', 'Parquet')"
            create = "CREATE" if actions[table] == CREATE else "CREATE OR REPLACE"
            connection.execute(f"{create} VIEW {table} AS SELECT * FROM {source_expr}")
            table_stats[table] = self._count_view_rows(connection, table)

        kind = "s3" if use_s3 else "gcs"
        metadata = {"loading_method": f"{kind}_external_views", f"{kind}_staging_url": staging_url}
        return table_stats, elapsed_seconds(start_time), metadata

    def _count_kept_views(self, connection: Any, tables: list[str]) -> dict[str, int]:
        counts = {}
        for table in tables:
            try:
                counts[table] = self._count_view_rows(connection, table)
            except Exception as error:
                raise RuntimeError(
                    f"ClickHouse cannot read the existing view {table} ({type(error).__name__}). BenchBox did "
                    "not change it. Its credentials may be out of date: drop the view and run again."
                ) from None
        return counts

    @staticmethod
    def _count_view_rows(connection: Any, table: str) -> int:
        rows = connection.execute(f"SELECT COUNT(*) FROM {table}")
        return rows[0][0] if rows and rows[0] else 0

    def _existing_file_views(self, connection: Any, names: set[str]) -> dict[str, ExternalDefinition]:
        kinds = self.relation_kinds(connection, names)
        self.refuse_real_tables(name for name, kind in kinds.items() if kind == TABLE)
        views = {name for name, kind in kinds.items() if kind == VIEW}
        found: dict[str, ExternalDefinition] = {}
        if not views:
            return found
        with self.catalog_lookup(views):
            rows = connection.execute(
                "SELECT name, as_select FROM system.tables WHERE database = currentDatabase() AND engine = 'View'"
            )
            columns: dict[str, list[tuple[str, str]]] = {}
            for table, column in connection.execute(
                "SELECT table, name FROM system.columns WHERE database = currentDatabase()"
            ):
                columns.setdefault(table, []).append((column, ""))
        for name, query in rows:
            if name not in views:
                continue
            match = _FILE_VIEW_QUERY.fullmatch(query.strip())
            url = match[2].replace("https://storage.googleapis.com/", "gs://") if match else ""
            arguments = _VIEW_ARGUMENT.findall(match[3]) if match else []
            function = match[1].lower() if match else ""
            credentials = arguments[:2]
            written = (
                len(credentials) == 2
                and all(item.startswith("'") for item in credentials)
                and arguments[2:] == ([] if function == "iceberg" else ["'Parquet'"])
            )
            file_format = ("iceberg" if function == "iceberg" else "parquet") if written else ""
            found[name] = ExternalDefinition(url, file_format, tuple(columns.get(name, ())))
        return found

    def relation_kinds(self, connection: Any, names: set[str]) -> dict[str, str]:
        return {name: kind for name, kind in self.relation_objects(connection, names) if name in names}

    def relation_objects(self, connection: Any, names: set[str]) -> list[tuple[str, str]]:
        with self.catalog_lookup(names):
            rows = connection.execute("SELECT name, engine FROM system.tables WHERE database = currentDatabase()")
        objects = ((name, VIEW if engine == "View" else TABLE) for name, engine in rows)
        if self.table_mode == "external":
            return [(name, kind) for name, kind in objects if name in names]
        return self.requested_objects(objects, names)

    def _resolve_cloud_data_files(self, benchmark, data_dir: Path) -> dict[str, list[Path]]:
        data_source = resolve_adapter_data_source(self, benchmark, data_dir)
        return {table: [Path(p) for p in paths] for table, paths in data_source.tables.items()}

    def _ingest_staged_glob(
        self,
        connection: Any,
        kind: str,
        sql_fn: str,
        safe_key: str,
        safe_secret: str,
        table_name_lower: str,
        valid_files: list[Path],
        upload_fn: Any,
        glob_url_fn: Any,
        columns: list[str] | None,
    ) -> int:
        for file_path in valid_files:
            upload_start = mono_time()
            self.log_verbose(f"Uploading {file_path.name} to {kind.upper()} staging")
            upload_fn(file_path, table_name_lower, file_path.name)
            upload_time = elapsed_seconds(upload_start)
            self.log_verbose(f"Uploaded {file_path.name} in {upload_time:.2f}s")

        glob_url = glob_url_fn(table_name_lower)
        ingest_sql = _staged_insert_sql(table_name_lower, columns, sql_fn, glob_url, safe_key, safe_secret)

        ingest_start = mono_time()
        connection.execute(ingest_sql)
        ingest_time = elapsed_seconds(ingest_start)

        count_result = connection.execute(f"SELECT COUNT(*) FROM {table_name_lower}")
        total_rows_loaded = count_result[0][0] if count_result and count_result[0] else 0
        self.log_verbose(
            f"Ingested {len(valid_files)} file(s) via {kind.upper()} glob in {ingest_time:.2f}s",
        )
        return total_rows_loaded

    def _load_data_via_object_storage(
        self,
        benchmark,
        connection: Any,
        data_dir: Path,
        *,
        kind: str,
        staging_url: str,
        sql_fn: str,
        creds: tuple[str, str],
        upload_fn: Any,
        glob_url_fn: Any | None = None,
        extra_metadata: dict[str, Any] | None = None,
    ) -> tuple[dict[str, int], float, dict[str, Any] | None]:
        start_time = mono_time()
        table_stats: dict[str, int] = {}
        safe_key, safe_secret = creds

        try:
            data_files = self._resolve_cloud_data_files(benchmark, data_dir)
            self.require_ownership_to_load(benchmark, connection, data_files)
            staged = _plan_staged_tables(data_files)

            for table_name, (valid_files, columns) in staged.items():
                if not valid_files:
                    self.logger.warning(f"Skipping {table_name} - no valid data files")
                    table_stats[table_name.lower()] = 0
                    continue

                chunk_info = f" from {len(valid_files)} file(s)" if len(valid_files) > 1 else ""
                self.log_verbose(f"Loading data for table ({kind.upper()} staging): {table_name}{chunk_info}")

                try:
                    load_start = mono_time()
                    table_name_lower = table_name.lower()
                    total_rows_loaded = 0

                    if glob_url_fn is not None and not _names_contain_glob_syntax(
                        [table_name_lower, *(file_path.name for file_path in valid_files)]
                    ):
                        total_rows_loaded = self._ingest_staged_glob(
                            connection,
                            kind,
                            sql_fn,
                            safe_key,
                            safe_secret,
                            table_name_lower,
                            valid_files,
                            upload_fn,
                            glob_url_fn,
                            columns,
                        )
                    else:
                        for file_path in valid_files:
                            upload_start = mono_time()
                            self.log_verbose(f"Uploading {file_path.name} to {kind.upper()} staging")
                            sql_url = upload_fn(file_path, table_name_lower, file_path.name)
                            upload_time = elapsed_seconds(upload_start)
                            self.log_verbose(f"Uploaded {file_path.name} in {upload_time:.2f}s")

                            ingest_sql = _staged_insert_sql(
                                table_name_lower, columns, sql_fn, sql_url, safe_key, safe_secret
                            )

                            ingest_start = mono_time()
                            connection.execute(ingest_sql)
                            ingest_time = elapsed_seconds(ingest_start)

                            count_result = connection.execute(f"SELECT COUNT(*) FROM {table_name_lower}")
                            total_rows_loaded = count_result[0][0] if count_result and count_result[0] else 0
                            self.log_verbose(f"Ingested from {file_path.name} via {kind.upper()} in {ingest_time:.2f}s")

                    table_stats[table_name_lower] = total_rows_loaded

                    effective_tuning = self.get_effective_tuning_configuration()
                    if effective_tuning is not None:
                        self.apply_ctas_sort(table_name_lower, effective_tuning, connection)
                        self.run_post_load_tunings(table_name_lower, effective_tuning, connection)

                    load_time = elapsed_seconds(load_start)
                    self.logger.info(
                        f"Loaded {total_rows_loaded:,} rows into {table_name_lower}{chunk_info} "
                        f"via {kind.upper()} staging in {load_time:.2f}s"
                    )

                except Exception as e:
                    self.logger.error(f"Failed to load {table_name} via {kind.upper()}: {str(e)[:200]}...")
                    table_stats[table_name.lower()] = 0

            total_time = elapsed_seconds(start_time)
            total_rows = sum(table_stats.values())
            self.logger.info(f"Loaded {total_rows:,} total rows via {kind.upper()} staging in {total_time:.2f}s")

        except Exception as e:
            self.logger.error(f"{kind.upper()} staging data loading failed: {e}")
            raise

        loading_metadata: dict[str, Any] = {
            "loading_method": f"{kind}_staging",
            f"{kind}_staging_url": staging_url,
        }
        if extra_metadata:
            loading_metadata.update(extra_metadata)

        return table_stats, total_time, loading_metadata

    def _create_s3_client(self) -> Any:
        try:
            import boto3
        except ImportError:
            raise ImportError(
                "boto3 is required for S3 staging data loading.\n"
                "Install with: uv add boto3\n"
                "Alternatively, remove --platform-option s3_staging_url to use INSERT batching."
            ) from None

        region = getattr(self, "s3_region", None)
        return boto3.client("s3", **({"region_name": region} if region else {}))

    def _create_gcs_client(self) -> Any:
        try:
            from google.cloud import storage as gcs_storage
        except ImportError:
            raise ImportError(
                "google-cloud-storage is required for GCS staging data loading.\n"
                "Install with: uv add google-cloud-storage\n"
                "Alternatively, remove --platform-option gcs_staging_url to use INSERT batching."
            ) from None

        return gcs_storage.Client()

    def _load_data_via_s3(
        self, benchmark, connection: Any, data_dir: Path
    ) -> tuple[dict[str, int], float, dict[str, Any] | None]:
        s3_client = self._create_s3_client()
        aws_key_id = os.environ.get("AWS_ACCESS_KEY_ID", "")
        aws_secret_key = os.environ.get("AWS_SECRET_ACCESS_KEY", "")

        s3_bucket, s3_prefix = self._parse_s3_url(self.s3_staging_url)
        s3_load_token = uuid.uuid4().hex[:12]

        def upload_to_s3(file_path: Path, table_name_lower: str, file_name: str) -> str:
            s3_key = f"{s3_prefix}{table_name_lower}/{s3_load_token}/{file_name}"
            s3_url = f"s3://{s3_bucket}/{s3_key}"
            s3_client.upload_file(str(file_path), s3_bucket, s3_key)
            return s3_url

        def s3_glob_url(table_name_lower: str) -> str:
            return f"s3://{s3_bucket}/{s3_prefix}{table_name_lower}/{s3_load_token}/*"

        return self._load_data_via_object_storage(
            benchmark,
            connection,
            data_dir,
            kind="s3",
            staging_url=self.s3_staging_url,
            sql_fn="s3",
            creds=(aws_key_id.replace("'", "''"), aws_secret_key.replace("'", "''")),
            upload_fn=upload_to_s3,
            glob_url_fn=s3_glob_url,
            extra_metadata={"s3_region": getattr(self, "s3_region", None)},
        )

    def _load_data_via_gcs(
        self, benchmark, connection: Any, data_dir: Path
    ) -> tuple[dict[str, int], float, dict[str, Any] | None]:
        gcs_client = self._create_gcs_client()
        gcs_hmac_key = os.environ.get("GCS_HMAC_ACCESS_KEY", "")
        gcs_hmac_secret = os.environ.get("GCS_HMAC_SECRET", "")

        gcs_bucket_name, gcs_prefix = self._parse_gcs_url(self.gcs_staging_url)
        gcs_bucket_obj = gcs_client.bucket(gcs_bucket_name)
        gcs_load_token = uuid.uuid4().hex[:12]

        def upload_to_gcs(file_path: Path, table_name_lower: str, file_name: str) -> str:
            blob_name = f"{gcs_prefix}{table_name_lower}/{gcs_load_token}/{file_name}"
            blob = gcs_bucket_obj.blob(blob_name)
            blob.upload_from_filename(str(file_path))
            return f"https://storage.googleapis.com/{gcs_bucket_name}/{blob_name}"

        def gcs_glob_url(table_name_lower: str) -> str:
            return f"https://storage.googleapis.com/{gcs_bucket_name}/{gcs_prefix}{table_name_lower}/{gcs_load_token}/*"

        return self._load_data_via_object_storage(
            benchmark,
            connection,
            data_dir,
            kind="gcs",
            staging_url=self.gcs_staging_url,
            sql_fn="gcs",
            creds=(gcs_hmac_key.replace("'", "''"), gcs_hmac_secret.replace("'", "''")),
            upload_fn=upload_to_gcs,
            glob_url_fn=gcs_glob_url,
        )

    @staticmethod
    def _parse_s3_url(s3_url: str) -> tuple[str, str]:
        from benchbox.utils.cloud_urls import parse_s3_url

        return parse_s3_url(s3_url)

    @staticmethod
    def _parse_gcs_url(gcs_url: str) -> tuple[str, str]:
        from benchbox.utils.cloud_urls import parse_gcs_url

        return parse_gcs_url(gcs_url)


_build_clickhouse_cloud_config = make_registered_platform_config_builder(
    "clickhouse-cloud",
    __name__,
    "ClickHouse Cloud",
    "clickhouse-connect",
    [
        "host",
        "password",
        "username",
        "database",
        "oauth_token",
        "region",
        "cloud_region",
        "cloud_provider",
        "service_name",
        "service_tier",
        "compute_size",
        "compute_resource",
        "s3_staging_url",
        "s3_region",
        "gcs_staging_url",
        "max_memory_usage",
        "max_execution_time",
        "disable_result_cache",
        "compression",
        "optimize_after_load",
    ],
)


__all__ = ["ClickHouseCloudAdapter"]
