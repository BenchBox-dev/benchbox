# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import json
import logging
import os
import re
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from benchbox.core.exceptions import ConfigurationError
from benchbox.platforms.base.data_loading import is_table_format_dir
from benchbox.platforms.base.dataset_upload import refuse_ignored_sources, upload_dataset
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, get_table_files
from benchbox.utils.dependencies import get_package_install_message
from benchbox.utils.file_format import strip_compression_suffix
from benchbox.utils.hive_paths import require_hive_parquet_support

logger = logging.getLogger(__name__)


def _is_table_file_name(name: str, table: str) -> bool:
    if not name.startswith(table):
        return False
    rest = name[len(table) :]
    if not rest or rest[0] == ".":
        return True
    return rest[0] in "_-" and rest[1:2].isdigit()


def _recorded_table_files(source_dir: Path, table: str, file_format: str) -> list[Path]:
    manifest_path = source_dir / MANIFEST_FILENAME
    if not manifest_path.is_file():
        return []
    entries = get_table_files(json.loads(manifest_path.read_bytes()), table, file_format)
    paths = [source_dir / entry["path"] for entry in entries]
    missing = [str(path) for path in paths if not path.exists()]
    if missing:
        raise ConfigurationError(
            f"The dataset manifest lists files for table '{table}' that are missing: {missing[:5]}"
        )
    return paths


def resolve_table_source_files(source_dir: Path, table: str, file_format: str | None = None) -> list[Path]:
    if file_format and (recorded := _recorded_table_files(source_dir, table, file_format)):
        return recorded
    matches = sorted(path for path in source_dir.iterdir() if _is_table_file_name(path.name, table))
    if file_format:
        suffix = f".{file_format}"
        preferred = [path for path in matches if path.name.endswith(suffix)]
        if preferred:
            shard = re.compile(rf"{re.escape(suffix)}(\.\d+)?$")
            left_out = [
                path
                for path in matches
                if not path.name.endswith(suffix) and shard.search(strip_compression_suffix(path).name)
            ]
            refuse_ignored_sources(table, file_format, left_out)
        return preferred or matches
    return matches


class CloudProvider(Enum):
    AWS_S3 = "s3"
    GCS = "gs"
    AZURE_BLOB = "azure"
    AZURE_ADLS = "abfss"
    DBFS = "dbfs"
    LOCAL = "file"


@dataclass
class StagingConfig:
    uri: str
    provider: CloudProvider
    bucket: str
    prefix: str
    region: str | None = None
    credentials: dict[str, Any] | None = None
    compression: str | None = None
    parallel_uploads: int = 4
    chunk_size: int = 8 * 1024 * 1024


class CloudSparkStaging(ABC):
    def __init__(self, config: StagingConfig) -> None:
        self.config = config
        self._logger = logging.getLogger(f"{__name__}.{self.__class__.__name__}")

    @classmethod
    def from_uri(
        cls,
        uri: str,
        credentials: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> CloudSparkStaging:
        scheme = urlparse(uri).scheme
        if len(scheme) == 1:
            scheme = ""

        provider_map = {
            "s3": CloudProvider.AWS_S3,
            "s3a": CloudProvider.AWS_S3,
            "gs": CloudProvider.GCS,
            "gcs": CloudProvider.GCS,
            "abfss": CloudProvider.AZURE_ADLS,
            "wasbs": CloudProvider.AZURE_BLOB,
            "az": CloudProvider.AZURE_BLOB,
            "dbfs": CloudProvider.DBFS,
            "file": CloudProvider.LOCAL,
            "": CloudProvider.LOCAL,
        }

        if scheme not in provider_map:
            raise ValueError(f"Unsupported URI scheme: {scheme}. Supported: {', '.join(provider_map.keys())}")

        provider = provider_map[scheme]

        bucket, prefix = cls._parse_uri(uri, provider)

        config = StagingConfig(
            uri=uri,
            provider=provider,
            bucket=bucket,
            prefix=prefix,
            credentials=credentials,
            **kwargs,
        )

        return cls._create_for_provider(config)

    @staticmethod
    def _parse_uri(uri: str, provider: CloudProvider) -> tuple[str, str]:
        parsed = urlparse(uri)

        if provider == CloudProvider.LOCAL:
            return "", parsed.path if parsed.scheme == "file" else uri

        if provider == CloudProvider.AZURE_ADLS:
            bucket = parsed.netloc
            prefix = parsed.path.lstrip("/")
        elif provider == CloudProvider.DBFS:
            bucket = ""
            prefix = parsed.path.lstrip("/")
        else:
            bucket = parsed.netloc
            prefix = parsed.path.lstrip("/")

        return bucket, prefix

    @classmethod
    def _create_for_provider(cls, config: StagingConfig) -> CloudSparkStaging:
        provider_classes: dict[CloudProvider, type[CloudSparkStaging]] = {
            CloudProvider.AWS_S3: S3Staging,
            CloudProvider.GCS: GCSStaging,
            CloudProvider.AZURE_ADLS: AzureADLSStaging,
            CloudProvider.AZURE_BLOB: AzureBlobStaging,
            CloudProvider.DBFS: DBFSStaging,
            CloudProvider.LOCAL: LocalStaging,
        }

        staging_class = provider_classes.get(config.provider)
        if staging_class is None:
            raise ValueError(f"No staging implementation for provider: {config.provider}")

        return staging_class(config)

    @abstractmethod
    def upload_file(self, local_path: Path, remote_path: str) -> str:
        pass

    @abstractmethod
    def file_exists(self, remote_path: str) -> bool:
        pass

    @abstractmethod
    def list_sizes(self, prefix: str = "") -> dict[str, int]:
        pass

    @abstractmethod
    def read_file(self, remote_path: str) -> bytes:
        pass

    @abstractmethod
    def list_files(self, remote_prefix: str) -> list[str]:
        pass

    @abstractmethod
    def delete_path(self, remote_path: str, recursive: bool = False) -> None:
        pass

    @staticmethod
    def _normalize_data_files(
        data_files: Mapping[str, str | Path | Sequence[str | Path] | None],
    ) -> dict[str, list[Path]]:
        normalized: dict[str, list[Path]] = {}
        for table_name, table_files in data_files.items():
            if table_files is None:
                raise TypeError(f"Explicit data files for table '{table_name}' cannot be None")
            if isinstance(table_files, (str, Path)):
                candidates = [table_files]
            else:
                candidates = list(table_files)

            paths = [Path(path) for path in candidates]
            if paths:
                normalized[table_name] = paths
        return normalized

    @staticmethod
    def _expand_explicit_table_files(table_name: str, table_files: list[Path]) -> list[tuple[Path, str]]:
        standalone_files: list[Path] = []
        expanded: list[tuple[Path, str]] = []

        for candidate in table_files:
            if candidate.is_dir():
                for nested_file in sorted(path for path in candidate.rglob("*") if path.is_file()):
                    expanded.append((nested_file, nested_file.relative_to(candidate).as_posix()))
            else:
                standalone_files.append(candidate)

        if standalone_files:
            if len(standalone_files) == 1:
                expanded.append((standalone_files[0], standalone_files[0].name))
            else:
                try:
                    common_root = Path(os.path.commonpath([str(path.parent) for path in standalone_files]))
                except ValueError as exc:
                    raise ValueError(f"Cannot determine common root for table '{table_name}' files: {exc}") from exc
                for file_path in standalone_files:
                    expanded.append((file_path, file_path.relative_to(common_root).as_posix()))

        seen_targets: set[str] = set()
        for _file_path, relative_target in expanded:
            if relative_target in seen_targets:
                raise ValueError(
                    f"Explicit data files for table '{table_name}' would overwrite staged path '{relative_target}'"
                )
            seen_targets.add(relative_target)

        return expanded

    def stage_dataset(
        self,
        tables: list[str],
        source_dir: Path,
        *,
        benchmark: str,
        scale: float | None,
        file_format: str,
        platform_name: str,
        data_files: Mapping[str, str | Path | Sequence[str | Path]] | None = None,
        force: bool = False,
    ) -> dict[str, str]:
        explicit = None if data_files is None else self._normalize_data_files(data_files)
        sources = {
            table: resolve_table_source_files(source_dir, table, file_format)
            if explicit is None
            else explicit.get(table, [])
            for table in tables
        }
        table_files = {table: self._expand_explicit_table_files(table, paths) for table, paths in sources.items()}
        if explicit is None:
            require_hive_parquet_support(
                "Spark cloud staging",
                {
                    table: [path for path, _ in table_files[table]]
                    for table, paths in sources.items()
                    if not any(is_table_format_dir(path) for path in paths)
                },
            )
        locations, _ = upload_dataset(
            self,
            root_uri=self.config.uri,
            benchmark=benchmark,
            scale=scale,
            file_format=file_format,
            platform_name=platform_name,
            tables=table_files,
            manifest_dir=source_dir,
            force=force,
        )
        return locations


class S3Staging(CloudSparkStaging):
    def __init__(self, config: StagingConfig) -> None:
        super().__init__(config)
        self._client: Any = None

    def _get_client(self) -> Any:
        if self._client is None:
            try:
                import boto3
            except ImportError as e:
                raise ImportError(get_package_install_message("boto3", "boto3 required for S3 staging.")) from e

            session_kwargs = {}
            if self.config.credentials:
                session_kwargs.update(self.config.credentials)
            if self.config.region:
                session_kwargs["region_name"] = self.config.region

            session = boto3.Session(**session_kwargs)
            self._client = session.client("s3")

        return self._client

    def _full_key(self, remote_path: str) -> str:
        if self.config.prefix:
            return f"{self.config.prefix.rstrip('/')}/{remote_path}"
        return remote_path

    def upload_file(self, local_path: Path, remote_path: str) -> str:
        client = self._get_client()
        key = self._full_key(remote_path)

        extra_args = {}
        if self.config.compression == "gzip":
            extra_args["ContentEncoding"] = "gzip"

        client.upload_file(str(local_path), self.config.bucket, key, ExtraArgs=extra_args or None)

        return f"s3://{self.config.bucket}/{key}"

    def list_sizes(self, prefix: str = "") -> dict[str, int]:
        root = self._full_key("")
        folder = f"{prefix}/" if prefix else ""
        paginator = self._get_client().get_paginator("list_objects_v2")
        return {
            obj["Key"][len(root) :]: obj["Size"]
            for page in paginator.paginate(Bucket=self.config.bucket, Prefix=self._full_key(folder))
            for obj in page.get("Contents", [])
        }

    def read_file(self, remote_path: str) -> bytes:
        response = self._get_client().get_object(Bucket=self.config.bucket, Key=self._full_key(remote_path))
        return response["Body"].read()

    def file_exists(self, remote_path: str) -> bool:
        client = self._get_client()
        key = self._full_key(remote_path)

        try:
            client.head_object(Bucket=self.config.bucket, Key=key)
            return True
        except client.exceptions.ClientError:
            return False

    def list_files(self, remote_prefix: str) -> list[str]:
        client = self._get_client()
        prefix = self._full_key(remote_prefix)

        files = []
        paginator = client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self.config.bucket, Prefix=prefix):
            for obj in page.get("Contents", []):
                files.append(obj["Key"])

        return files

    def delete_path(self, remote_path: str, recursive: bool = False) -> None:
        client = self._get_client()

        if recursive:
            files = self.list_files(remote_path)
            if files:
                objects = [{"Key": key} for key in files]
                client.delete_objects(
                    Bucket=self.config.bucket,
                    Delete={"Objects": objects},
                )
        else:
            key = self._full_key(remote_path)
            client.delete_object(Bucket=self.config.bucket, Key=key)


class GCSStaging(CloudSparkStaging):
    def __init__(self, config: StagingConfig) -> None:
        super().__init__(config)
        self._client: Any = None

    def _get_client(self) -> Any:
        if self._client is None:
            try:
                from google.cloud import storage
            except ImportError as e:
                raise ImportError(
                    get_package_install_message(
                        "google-cloud-storage", "google-cloud-storage required for GCS staging."
                    )
                ) from e

            self._client = storage.Client()

        return self._client

    def _full_path(self, remote_path: str) -> str:
        if self.config.prefix:
            return f"{self.config.prefix.rstrip('/')}/{remote_path}"
        return remote_path

    def upload_file(self, local_path: Path, remote_path: str) -> str:
        client = self._get_client()
        bucket = client.bucket(self.config.bucket)
        blob_path = self._full_path(remote_path)
        blob = bucket.blob(blob_path)

        blob.upload_from_filename(str(local_path))

        return f"gs://{self.config.bucket}/{blob_path}"

    def list_sizes(self, prefix: str = "") -> dict[str, int]:
        root = self._full_path("")
        folder = f"{prefix}/" if prefix else ""
        bucket = self._get_client().bucket(self.config.bucket)
        return {blob.name[len(root) :]: blob.size for blob in bucket.list_blobs(prefix=self._full_path(folder))}

    def read_file(self, remote_path: str) -> bytes:
        bucket = self._get_client().bucket(self.config.bucket)
        return bucket.blob(self._full_path(remote_path)).download_as_bytes()

    def file_exists(self, remote_path: str) -> bool:
        client = self._get_client()
        bucket = client.bucket(self.config.bucket)
        blob_path = self._full_path(remote_path)
        blob = bucket.blob(blob_path)

        return blob.exists()

    def list_files(self, remote_prefix: str) -> list[str]:
        client = self._get_client()
        bucket = client.bucket(self.config.bucket)
        prefix = self._full_path(remote_prefix)

        blobs = bucket.list_blobs(prefix=prefix)
        return [blob.name for blob in blobs]

    def delete_path(self, remote_path: str, recursive: bool = False) -> None:
        client = self._get_client()
        bucket = client.bucket(self.config.bucket)

        if recursive:
            blobs = bucket.list_blobs(prefix=self._full_path(remote_path))
            for blob in blobs:
                blob.delete()
        else:
            blob_path = self._full_path(remote_path)
            blob = bucket.blob(blob_path)
            blob.delete()


class AzureADLSStaging(CloudSparkStaging):
    def __init__(self, config: StagingConfig) -> None:
        super().__init__(config)
        self._client: Any = None

    def _get_client(self) -> Any:
        if self._client is None:
            try:
                from azure.identity import DefaultAzureCredential
                from azure.storage.filedatalake import DataLakeServiceClient
            except ImportError as e:
                raise ImportError(
                    get_package_install_message(
                        "azure-storage-file-datalake azure-identity",
                        "azure-storage-file-datalake required for Azure ADLS staging.",
                    )
                ) from e

            netloc = self.config.bucket
            if "@" not in netloc:
                raise ValueError(f"Invalid ADLS URI format: {self.config.uri}")
            container, account_host = netloc.split("@", 1)

            account_url = f"https://{account_host}"
            credential = DefaultAzureCredential()

            service_client = DataLakeServiceClient(account_url, credential=credential)
            self._client = service_client.get_file_system_client(container)
            self._container = container

        return self._client

    def _full_path(self, remote_path: str) -> str:
        if self.config.prefix:
            return f"{self.config.prefix.rstrip('/')}/{remote_path}"
        return remote_path

    def upload_file(self, local_path: Path, remote_path: str) -> str:
        client = self._get_client()
        file_path = self._full_path(remote_path)

        file_client = client.get_file_client(file_path)
        with open(local_path, "rb") as f:
            file_client.upload_data(f, overwrite=True)

        return f"{self.config.uri.rstrip('/')}/{remote_path}"

    def list_sizes(self, prefix: str = "") -> dict[str, int]:
        root = self._full_path("")
        paths = self._get_client().get_paths(path=self._full_path(prefix).rstrip("/") or None)
        return {path.name[len(root) :]: path.content_length for path in paths if not path.is_directory}

    def read_file(self, remote_path: str) -> bytes:
        return self._get_client().get_file_client(self._full_path(remote_path)).download_file().readall()

    def file_exists(self, remote_path: str) -> bool:
        client = self._get_client()
        file_path = self._full_path(remote_path)
        file_client = client.get_file_client(file_path)

        try:
            file_client.get_file_properties()
            return True
        except Exception:
            return False

    def list_files(self, remote_prefix: str) -> list[str]:
        client = self._get_client()
        prefix = self._full_path(remote_prefix)

        paths = client.get_paths(path=prefix)
        return [path.name for path in paths if not path.is_directory]

    def delete_path(self, remote_path: str, recursive: bool = False) -> None:
        client = self._get_client()
        file_path = self._full_path(remote_path)

        if recursive:
            dir_client = client.get_directory_client(file_path)
            dir_client.delete_directory()
        else:
            file_client = client.get_file_client(file_path)
            file_client.delete_file()


class AzureBlobStaging(CloudSparkStaging):
    def __init__(self, config: StagingConfig) -> None:
        super().__init__(config)
        self._client: Any = None

    def _get_client(self) -> Any:
        if self._client is None:
            try:
                from azure.identity import DefaultAzureCredential
                from azure.storage.blob import ContainerClient
            except ImportError as e:
                raise ImportError(
                    get_package_install_message(
                        "azure-storage-blob azure-identity",
                        "azure-storage-blob required for Azure Blob staging.",
                    )
                ) from e

            credential = DefaultAzureCredential()
            self._client = ContainerClient(
                account_url=f"https://{self.config.bucket.split('@')[1] if '@' in self.config.bucket else self.config.bucket}",
                container_name=self.config.bucket.split("@")[0] if "@" in self.config.bucket else self.config.bucket,
                credential=credential,
            )

        return self._client

    def _full_path(self, remote_path: str) -> str:
        if self.config.prefix:
            return f"{self.config.prefix.rstrip('/')}/{remote_path}"
        return remote_path

    def upload_file(self, local_path: Path, remote_path: str) -> str:
        client = self._get_client()
        blob_path = self._full_path(remote_path)

        blob_client = client.get_blob_client(blob_path)
        with open(local_path, "rb") as f:
            blob_client.upload_blob(f, overwrite=True)

        return f"{self.config.uri.rstrip('/')}/{remote_path}"

    def list_sizes(self, prefix: str = "") -> dict[str, int]:
        root = self._full_path("")
        folder = f"{prefix}/" if prefix else ""
        blobs = self._get_client().list_blobs(name_starts_with=self._full_path(folder))
        return {blob.name[len(root) :]: blob.size for blob in blobs}

    def read_file(self, remote_path: str) -> bytes:
        return self._get_client().get_blob_client(self._full_path(remote_path)).download_blob().readall()

    def file_exists(self, remote_path: str) -> bool:
        client = self._get_client()
        blob_path = self._full_path(remote_path)
        blob_client = client.get_blob_client(blob_path)

        return blob_client.exists()

    def list_files(self, remote_prefix: str) -> list[str]:
        client = self._get_client()
        prefix = self._full_path(remote_prefix)

        blobs = client.list_blobs(name_starts_with=prefix)
        return [blob.name for blob in blobs]

    def delete_path(self, remote_path: str, recursive: bool = False) -> None:
        client = self._get_client()

        if recursive:
            blobs = client.list_blobs(name_starts_with=self._full_path(remote_path))
            for blob in blobs:
                client.delete_blob(blob.name)
        else:
            blob_path = self._full_path(remote_path)
            client.delete_blob(blob_path)


class DBFSStaging(CloudSparkStaging):
    def __init__(self, config: StagingConfig) -> None:
        super().__init__(config)
        self._client: Any = None

    def _get_client(self) -> Any:
        if self._client is None:
            try:
                from databricks.sdk import WorkspaceClient
            except ImportError as e:
                raise ImportError(
                    get_package_install_message("databricks-sdk", "databricks-sdk required for DBFS staging.")
                ) from e

            self._client = WorkspaceClient()

        return self._client

    def _full_path(self, remote_path: str) -> str:
        if self.config.prefix:
            return f"/{self.config.prefix.strip('/')}/{remote_path}"
        return f"/{remote_path}"

    def upload_file(self, local_path: Path, remote_path: str) -> str:
        client = self._get_client()
        dbfs_path = self._full_path(remote_path)

        with open(local_path, "rb") as f:
            client.dbfs.upload(dbfs_path, f, overwrite=True)

        return f"dbfs:{dbfs_path}"

    def list_sizes(self, prefix: str = "") -> dict[str, int]:
        root = self._full_path("")
        entries = self._get_client().dbfs.list(self._full_path(prefix), recursive=True)
        return {entry.path.removeprefix("dbfs:")[len(root) :]: entry.file_size for entry in entries if not entry.is_dir}

    def read_file(self, remote_path: str) -> bytes:
        with self._get_client().dbfs.download(self._full_path(remote_path)) as f:
            return f.read()

    def file_exists(self, remote_path: str) -> bool:
        client = self._get_client()
        dbfs_path = self._full_path(remote_path)

        try:
            client.dbfs.get_status(dbfs_path)
            return True
        except Exception:
            return False

    def list_files(self, remote_prefix: str) -> list[str]:
        client = self._get_client()
        dbfs_path = self._full_path(remote_prefix)

        try:
            files = client.dbfs.list(dbfs_path)
            return [f.path for f in files if not f.is_dir]
        except Exception:
            return []

    def delete_path(self, remote_path: str, recursive: bool = False) -> None:
        client = self._get_client()
        dbfs_path = self._full_path(remote_path)
        client.dbfs.delete(dbfs_path, recursive=recursive)


class LocalStaging(CloudSparkStaging):
    def __init__(self, config: StagingConfig) -> None:
        super().__init__(config)
        self._base_path = Path(config.prefix or config.uri.replace("file://", ""))

    def upload_file(self, local_path: Path, remote_path: str) -> str:
        import shutil

        dest = self._base_path / remote_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(local_path, dest)

        return f"file://{dest}"

    def list_sizes(self, prefix: str = "") -> dict[str, int]:
        return {
            path.relative_to(self._base_path).as_posix(): path.stat().st_size
            for path in (self._base_path / prefix).rglob("*")
            if path.is_file()
        }

    def read_file(self, remote_path: str) -> bytes:
        return (self._base_path / remote_path).read_bytes()

    def file_exists(self, remote_path: str) -> bool:
        return (self._base_path / remote_path).exists()

    def list_files(self, remote_prefix: str) -> list[str]:
        prefix_path = self._base_path / remote_prefix
        if not prefix_path.exists():
            return []
        return [p.relative_to(self._base_path).as_posix() for p in prefix_path.rglob("*") if p.is_file()]

    def delete_path(self, remote_path: str, recursive: bool = False) -> None:
        import shutil

        path = self._base_path / remote_path
        if path.is_dir() and recursive:
            shutil.rmtree(path)
        elif path.exists():
            path.unlink()
