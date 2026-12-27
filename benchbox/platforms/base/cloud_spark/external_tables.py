# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import logging
import re
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from benchbox.core.exceptions import ConfigurationError
from benchbox.platforms.base.cloud_spark.mixins import SparkTableFormat
from benchbox.platforms.base.cloud_spark.staging import resolve_table_source_files
from benchbox.platforms.base.external_objects import (
    KEEP,
    REPLACE,
    ExternalDefinition,
    ExternalObjectGuardMixin,
    UploadManifests,
)
from benchbox.platforms.base.phase_tracking import _resolve_benchmark_table_names
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.iceberg_layout import is_iceberg_directory

logger = logging.getLogger(__name__)

_IDENTIFIER_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_-]*$")

_ALLOWED_STAGING_SCHEMES = ("s3://", "s3a://", "gs://", "abfss://", "file://")

_ICEBERG_REFUSAL = (
    "Iceberg tables are not supported on managed Spark platforms: BenchBox cannot register an existing "
    "Iceberg folder there without changing it. Use Parquet or Delta sources instead."
)

_SOURCE_FORMAT_BY_EXTENSION = {
    ".parquet": "parquet",
    ".csv": "csv",
    ".tbl": "tbl",
    ".json": "json",
}


def _text_lines(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield from re.split(r"\r?\n|\\n", value)
    elif isinstance(value, (Mapping, list, tuple)):
        for item in value.values() if isinstance(value, Mapping) else value:
            yield from _text_lines(item)


def _parse_table_details(rows: Any) -> dict[str, dict[str, str]]:
    details: dict[str, dict[str, str]] = {}
    current: dict[str, str] | None = None
    for line in _text_lines(rows):
        key, _, value = line.partition(": ")
        if key == "Table":
            current = details.setdefault(value.strip().lower(), {})
        elif current is not None and key in ("Type", "Location", "Provider"):
            current.setdefault(key, value.strip())
    return details


def _location_key(location: str) -> tuple[str, str, str]:
    parsed = urlparse(location)
    return parsed.scheme or "file", parsed.netloc, parsed.path.rstrip("/")


def _in_scheme_of(location: str, uri: str) -> str:
    _, bucket, path = _location_key(location)
    scheme, upload_bucket, _ = _location_key(uri)
    return f"{scheme}://{bucket}{path}" if location and bucket == upload_bucket else location


class SparkTableRegistrationMixin(ExternalObjectGuardMixin):
    external_refusal_error = ConfigurationError
    _external_plan: tuple[dict[str, str], dict[str, str]] | None = None

    def _load_staged_tables(
        self, benchmark: Any, connection: Any, data_dir: Path, file_format: str, table_format: str
    ) -> tuple[dict[str, int], float, dict[str, Any] | None]:
        start_time = mono_time()
        source_path = Path(data_dir)
        tables = _resolve_benchmark_table_names(benchmark)
        if not source_path.exists():
            raise ConfigurationError(f"Source directory not found: {data_dir}")

        table_uris, _ = self.stage_and_register_tables(
            benchmark, connection, source_path, tables, file_format, table_format
        )
        return dict.fromkeys(tables, 0), elapsed_seconds(start_time), {"table_uris": table_uris}

    def stage_and_register_tables(
        self,
        benchmark: Any,
        connection: Any,
        source_dir: Path,
        tables: list[str],
        file_format: str,
        table_format: str,
        data_files: Mapping[str, str | Path | Sequence[str | Path]] | None = None,
    ) -> tuple[dict[str, str], dict[str, Any]]:
        if not tables:
            return {}, {}
        self._refuse_iceberg_sources(source_dir, tables, file_format, data_files)
        benchmark_name = getattr(benchmark, "name", None) or type(benchmark).__name__
        self._external_plan = None

        def plan_before_upload(uris: dict[str, str], _: dict[str, str]) -> None:
            self._external_plan = (dict(uris), self._plan_spark_tables(connection, uris, table_format, benchmark_name))

        table_uris = self._require_staging().stage_dataset(
            tables,
            source_dir,
            benchmark=benchmark_name,
            scale=getattr(benchmark, "scale_factor", getattr(benchmark, "scale", None)),
            file_format=file_format,
            platform_name=self.platform_name,
            data_files=data_files,
            force=self.force_upload,
            before_upload=plan_before_upload,
        )
        return table_uris, self.register_spark_tables(connection, table_uris, table_format)

    @staticmethod
    def _refuse_iceberg_sources(
        source_dir: Path,
        tables: list[str],
        file_format: str,
        data_files: Mapping[str, str | Path | Sequence[str | Path]] | None,
    ) -> None:
        for table in tables:
            entry = (
                resolve_table_source_files(source_dir, table, file_format)
                if data_files is None
                else data_files.get(table) or []
            )
            if any(is_iceberg_directory(path) for path in ([entry] if isinstance(entry, (str, Path)) else entry)):
                raise ConfigurationError(_ICEBERG_REFUSAL)

    def _require_staging(self) -> Any:
        staging = getattr(self, "_staging", None)
        if staging is None:
            raise ConfigurationError(
                f"{self.platform_name} requires an initialized staging client to upload data; "
                "check the staging directory configuration and credentials."
            )
        return staging

    def register_spark_tables(self, connection: Any, table_uris: dict[str, str], file_format: str) -> dict[str, Any]:
        actions = self._planned_actions(connection, table_uris, file_format)
        database = self._registration_database()
        timings: dict[str, Any] = {}
        for table, uri in table_uris.items():
            start_time = mono_time()
            name = f"{database}.{table}" if database else table
            if actions[table] != KEEP:
                if actions[table] == REPLACE:
                    self._run_spark_ddl(f"DROP TABLE {name}")
                location = self._escape_external_location(uri)
                self._run_spark_ddl(self._create_table_statement(name, table, location, file_format))
                logger.info(f"Registered table {name}")
            timings[table] = {"total_ms": elapsed_seconds(start_time) * 1000}
        return timings

    def _planned_actions(self, connection: Any, table_uris: dict[str, str], file_format: str) -> dict[str, str]:
        planned, self._external_plan = self._external_plan, None
        if planned is not None and planned[0] == table_uris:
            return planned[1]
        return self._plan_spark_tables(connection, table_uris, file_format)

    def _upload_manifests(self) -> UploadManifests:
        staging = getattr(self, "_staging", None)
        return UploadManifests(self._require_staging, str(staging.config.uri) if staging else "")

    def _requested_benchmark(self, manifests: UploadManifests, table_uris: dict[str, str]) -> str:
        for table, uri in table_uris.items():
            manifest = manifests.read(table, uri)
            if manifest is not None:
                return str(manifest.get("benchmark"))
        return ""

    def _plan_spark_tables(
        self, connection: Any, table_uris: dict[str, str], file_format: str, benchmark: str | None = None
    ) -> dict[str, str]:
        database = self._registration_database()
        if database:
            self._validate_external_identifier(database, "database name")
        for table in table_uris:
            self._validate_external_identifier(table, "table name")

        existing = self._lookup_spark_tables(connection, database, list(table_uris))
        current = {table: existing[table.lower()] for table in table_uris if table.lower() in existing}
        refused = [
            f"{database}.{table}" if database else table
            for table, details in current.items()
            if details.get("Type") != "EXTERNAL"
        ]
        if refused:
            raise ConfigurationError(
                f"Refusing to replace table(s) that are not external: {', '.join(refused)}. "
                "Dropping them could delete their data; drop or rename them, or use another database."
            )
        requested = {table: ExternalDefinition(uri, file_format) for table, uri in table_uris.items()}
        found = {
            table: ExternalDefinition(
                _in_scheme_of(details.get("Location", ""), table_uris[table]), details.get("Provider", "")
            )
            for table, details in current.items()
        }
        manifests = self._upload_manifests()
        if any(not found[table].matches(requested[table]) for table in found):
            benchmark = benchmark or self._requested_benchmark(manifests, table_uris)
        return self.plan_external_tables(requested, found, benchmark=benchmark or "", manifests=manifests)

    def _registration_database(self) -> str:
        return getattr(self, "database", "") or ""

    def _lookup_spark_tables(self, connection: Any, database: str, tables: list[str]) -> dict[str, dict[str, str]]:
        scope = f" IN {database}" if database else ""
        statement = f"SHOW TABLE EXTENDED{scope} LIKE '{'|'.join(tables)}'"
        try:
            return _parse_table_details(self._query_table_details(connection, statement))
        except Exception as e:
            logger.warning(f"Could not inspect existing tables, creating all of them: {e}")
            return {}

    def _query_table_details(self, connection: Any, statement: str) -> Any:
        result = self.execute_query(connection, statement, query_id="spark-table-lookup")
        if result.get("status") != "SUCCESS":
            raise RuntimeError(result.get("error") or result.get("status"))
        return result.get("results") or []

    def _create_table_statement(self, qualified_name: str, table: str, location: str, file_format: str) -> str:
        return f"CREATE TABLE {qualified_name} USING {file_format.upper()} LOCATION '{location}'"

    def _run_spark_ddl(self, statement: str) -> None:
        raise NotImplementedError(f"{type(self).__name__} must implement _run_spark_ddl() to register tables.")

    @staticmethod
    def _validate_external_identifier(value: str, label: str) -> str:
        if not isinstance(value, str) or not _IDENTIFIER_RE.match(value):
            raise ValueError(f"Invalid external table {label} {value!r}: must match {_IDENTIFIER_RE.pattern}.")
        return value

    @staticmethod
    def _escape_external_location(location: str) -> str:
        return str(location).replace("'", "''")


class SparkExternalTableMixin(SparkTableRegistrationMixin):
    supports_external_tables: bool = True
    external_staging_instruction: str = "Set the adapter's s3_staging_dir (AWS) or gcs_staging_dir (Dataproc)."

    def _external_staging_root(self) -> str | None:
        return getattr(self, "s3_staging_dir", None) or getattr(self, "gcs_staging_dir", None)

    def validate_external_table_requirements(self) -> None:
        root = self._external_staging_root()
        platform = getattr(self, "platform_name", type(self).__name__)
        if not root:
            raise ValueError(
                f"{platform} external mode requires a staging location. {self.external_staging_instruction}"
            )
        normalized = str(root).strip()
        lowered = normalized.lower()
        if not lowered.startswith(_ALLOWED_STAGING_SCHEMES):
            raise ValueError(
                f"{platform} external mode staging location must use a supported staging URI "
                f"({', '.join(_ALLOWED_STAGING_SCHEMES)}), got {root!r}."
            )
        remainder = normalized.split("://", 1)[1] if "://" in normalized else ""
        if not remainder or remainder.strip("/") == "":
            raise ValueError(
                f"{platform} external mode staging location must include a bucket or container path, got {root!r}."
            )

    def _external_table_format(self) -> str:
        requested = getattr(self, "requested_table_format", None)
        configured = getattr(self, "table_format", None)
        file_format = str(requested or configured or "parquet").lower()
        allowed = {member.value for member in SparkTableFormat} | {"csv"}
        if file_format not in allowed:
            raise ConfigurationError(
                f"Unsupported external table format {file_format!r}: expected one of {sorted(allowed)}."
            )
        return file_format

    @staticmethod
    def _detect_table_source_format(source_dir: Path, table: str) -> str | None:
        candidates = [c for c in resolve_table_source_files(source_dir, table) if c.is_file() or c.is_dir()]
        if not candidates:
            return None
        for candidate in candidates:
            if candidate.is_dir():
                if (candidate / "_delta_log").is_dir():
                    return "delta"
                metadata_dir = candidate / "metadata"
                if metadata_dir.is_dir() and (
                    (metadata_dir / "version-hint.text").exists() or list(metadata_dir.glob("*.metadata.json"))
                ):
                    return "iceberg"
        recognized = {
            _SOURCE_FORMAT_BY_EXTENSION[candidate.suffix.lower()]
            for candidate in candidates
            if candidate.is_file() and candidate.suffix.lower() in _SOURCE_FORMAT_BY_EXTENSION
        }
        if len(recognized) == 1:
            return next(iter(recognized))
        return None

    def _resolve_external_source_format(self, source_dir: Path, tables: list[str]) -> str:
        requested = getattr(self, "requested_table_format", None)
        detected = {table: self._detect_table_source_format(source_dir, table) for table in tables}
        known = {table: fmt for table, fmt in detected.items() if fmt is not None}
        if requested is not None:
            mismatched = {table: fmt for table, fmt in known.items() if fmt != str(requested).lower()}
            if mismatched:
                detail = ", ".join(f"{table} ({fmt})" for table, fmt in sorted(mismatched.items()))
                raise ConfigurationError(
                    f"External table format {str(requested).lower()!r} does not match staged sources: "
                    f"{detail}. Provide sources in the requested format or drop --table-format."
                )
            return self._external_table_format()
        distinct = set(known.values())
        if not distinct:
            return self._external_table_format()
        if len(distinct) > 1:
            detail = ", ".join(f"{table} ({fmt})" for table, fmt in sorted(known.items()))
            raise ConfigurationError(
                f"External table sources have mixed formats: {detail}. "
                "Stage a single format or pass --table-format explicitly."
            )
        only = next(iter(distinct))
        if only in {"parquet", "delta", "iceberg"}:
            return only
        if only == "csv":
            raise ConfigurationError(
                "External table sources are CSV; pass --table-format csv explicitly to register "
                "them (headers required), or stage Parquet sources instead."
            )
        raise ConfigurationError(
            f"External table sources are {only.upper()} files, which Spark cannot register; "
            "stage Parquet/CSV/Delta sources instead."
        )

    def _external_count_sql(self, table_name: str) -> str:
        database = getattr(self, "database", "") or ""
        self._validate_external_identifier(table_name, "table name")
        if database:
            self._validate_external_identifier(database, "database name")
            qualified = f"{database}.{table_name}"
        else:
            qualified = table_name
        return f"SELECT COUNT(*) AS row_count FROM {qualified}"

    def _count_external_table_rows(self, connection: Any, table_name: str) -> int:
        result = self.execute_query(
            connection,
            self._external_count_sql(table_name),
            query_id=f"external-count-{table_name}",
        )
        if result.get("status") != "SUCCESS":
            raise RuntimeError(
                f"External table row count failed for '{table_name}': {result.get('error') or result.get('status')}"
            )
        rows = result.get("results") or []
        if not rows:
            raise RuntimeError(f"External table row count returned no rows for '{table_name}'")
        for row in rows:
            values = list(row.values()) if isinstance(row, dict) else [row]
            if not values:
                raise RuntimeError(f"External table row count returned an empty row for '{table_name}'")
            for value in values:
                if value is None:
                    continue
                if isinstance(value, bool):
                    continue
                if isinstance(value, int):
                    return value
                if isinstance(value, float):
                    if value.is_integer():
                        return int(value)
                    continue
                text = str(value).strip().replace(",", "")
                if not text:
                    continue
                candidates = [text] if "|" not in text else [part.strip() for part in text.split("|")]
                for candidate in candidates:
                    if not candidate:
                        continue
                    try:
                        return int(candidate)
                    except (ValueError, TypeError):
                        continue
        raise RuntimeError(f"External table row count returned no parseable integer for '{table_name}': {rows!r}")

    def create_external_tables(
        self, benchmark: Any, connection: Any, data_dir: Path
    ) -> tuple[dict[str, int], float, dict[str, Any] | None]:
        self.validate_external_table_requirements()
        start_time = mono_time()
        source_path = Path(data_dir)
        tables = _resolve_benchmark_table_names(benchmark)
        if not tables:
            raise ConfigurationError("No benchmark tables resolved for external table mode.")
        if not source_path.exists():
            raise ConfigurationError(f"Source directory not found: {data_dir}")
        file_format = self._resolve_external_source_format(source_path, tables)
        if file_format == "iceberg":
            raise ConfigurationError(_ICEBERG_REFUSAL)
        self.external_format = file_format

        self._require_staging()
        self.create_schema(benchmark, connection)
        table_uris, _ = self.stage_and_register_tables(
            benchmark, connection, source_path, tables, file_format, file_format
        )

        table_stats: dict[str, int] = {}
        for table in tables:
            table_stats[table] = self._count_external_table_rows(connection, table)
            logger.info(f"Registered external table '{table}' ({table_stats[table]:,} rows)")

        return table_stats, elapsed_seconds(start_time), {"table_uris": table_uris}
