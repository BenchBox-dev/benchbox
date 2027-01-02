# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from benchbox.core.exceptions import ConfigurationError
from benchbox.platforms.base.cloud_spark.mixins import SparkTableFormat
from benchbox.platforms.base.cloud_spark.staging import resolve_table_source_files
from benchbox.platforms.base.data_loading import CsvDialect, DataSource, DataSourceResolver, resolve_csv_dialect
from benchbox.platforms.base.external_objects import (
    KEEP,
    REPLACE,
    ExternalDefinition,
    ExternalObjectGuardMixin,
    UploadManifests,
)
from benchbox.platforms.base.external_table_mixin import external_columns, map_external_column_type
from benchbox.platforms.base.phase_tracking import _resolve_benchmark_table_names
from benchbox.platforms.base.sql_execution import require_count_result
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.file_format import (
    delimited_encoding,
    get_data_extension,
    has_trailing_delimiter,
)
from benchbox.utils.iceberg_layout import is_iceberg_directory

logger = logging.getLogger(__name__)

_IDENTIFIER_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_-]*$")

_ALLOWED_STAGING_SCHEMES = ("s3://", "s3a://", "gs://", "abfss://", "file://")

_ICEBERG_REFUSAL = (
    "Iceberg tables are not supported on managed Spark platforms: BenchBox cannot register an existing "
    "Iceberg folder there without changing it."
)

_REGISTRABLE_FORMATS = frozenset({member.value for member in SparkTableFormat} | {"csv"})


def _data_files(sources: Iterable[Path]) -> Iterator[Path]:
    for source in sources:
        for path in source.rglob("*") if source.is_dir() else [source]:
            if not path.is_dir() and not path.name.startswith((".", "_")):
                yield path


def _spark_column_type(column_type: str) -> str:
    normalized = column_type.strip().upper()
    if normalized.startswith(("TIMESTAMP", "DATETIME")):
        return "TIMESTAMP"
    if normalized.startswith(("VARCHAR", "CHAR")):
        return "STRING"
    mapped = map_external_column_type(normalized, text="STRING")
    return "DOUBLE" if mapped == "REAL" else mapped


def spark_quoting_options(quote: str | None, escape: str | None = None) -> dict[str, str]:
    return {"quote": quote or "", "escape": escape or quote or ""}


def _spark_literal(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _source_formats(sources: Iterable[Path]) -> set[str]:
    formats: set[str] = set()
    for source in sources:
        if (source / "_delta_log").is_dir():
            formats.add("delta")
        elif (source / ".hoodie").is_dir():
            formats.add("hudi")
        elif is_iceberg_directory(source):
            formats.add("iceberg")
        else:
            formats.update(
                (get_data_extension(path) or path.suffix.lower()).lstrip(".") or "unrecognized"
                for path in _data_files([source])
            )
    return formats


def _text_lines(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield from re.split(r"\r?\n|\\n", value)
    elif isinstance(value, (Mapping, list, tuple)):
        for item in value.values() if isinstance(value, Mapping) else value:
            yield from _text_lines(item)


_DETAIL_KEYS = ("Type", "Location", "Provider", "Storage Properties", "Partition Columns")
_SCHEMA_COLUMN = re.compile(r" \|-- (.+?): (\S+) \(nullable")
_READ_OPTION_DEFAULTS = {
    "charset": "utf-8",
    "comment": "",
    "delimiter": ",",
    "encoding": "utf-8",
    "escape": "\\",
    "header": "false",
    "multiline": "false",
    "modifiedafter": "",
    "modifiedbefore": "",
    "nullvalue": "",
    "pathglobfilter": "",
    "quote": '"',
    "recursivefilelookup": "false",
    "sep": ",",
}
_SPARK_TYPES = {
    "int8": "byte",
    "int16": "short",
    "int32": "integer",
    "int64": "long",
    "uint8": "short",
    "uint16": "integer",
    "uint32": "long",
    "uint64": "decimal(20,0)",
    "float": "real",
    "double": "double",
    "bool": "boolean",
    "string": "string",
    "large_string": "string",
    "binary": "binary",
    "large_binary": "binary",
}


def _parse_table_details(rows: Any) -> dict[str, dict[str, Any]]:
    details: dict[str, dict[str, Any]] = {}
    current: dict[str, Any] | None = None
    for line in _text_lines(rows):
        key, _, value = line.partition(": ")
        if key == "Table":
            current = details.setdefault(value.strip().lower(), {})
        elif current is None:
            continue
        elif key in _DETAIL_KEYS:
            current.setdefault(key, value.strip())
        elif column := _SCHEMA_COLUMN.match(line):
            current.setdefault("Columns", []).append((column[1], column[2]))
    return details


def _read_options(properties: str) -> str:
    options = (
        part.partition("=")[::2] for part in re.split(r", (?=[\w.]+=)", properties.removeprefix("[").removesuffix("]"))
    )
    return " ".join(
        sorted(
            f"{key.lower()}={value}"
            for key, value in options
            if key.lower() in _READ_OPTION_DEFAULTS and value.lower() != _READ_OPTION_DEFAULTS[key.lower()]
        )
    )


def _spark_settings(details: Mapping[str, Any]) -> str:
    options = _read_options(details.get("Storage Properties", ""))
    declared = details.get("Partition Columns", "") if details.get("Provider", "").lower() == "parquet" else ""
    return " ".join(filter(None, [options, declared and f"partitions={declared}"]))


def _spark_columns(details: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    partitions = set(re.findall(r"`([^`]*)`", details.get("Partition Columns", "")))
    return tuple(
        (name, "real" if kind == "float" else kind)
        for name, kind in details.get("Columns", [])
        if name not in partitions
    )


def _spark_type(arrow_type: Any) -> str:
    import pyarrow as pa

    if pa.types.is_dictionary(arrow_type):
        arrow_type = arrow_type.value_type
    if pa.types.is_decimal(arrow_type):
        return f"decimal({arrow_type.precision},{arrow_type.scale})"
    if pa.types.is_date(arrow_type):
        return "date"
    if pa.types.is_timestamp(arrow_type):
        return "timestamp"
    return _SPARK_TYPES.get(str(arrow_type), "")


def parquet_source_columns(sources: Iterable[Path]) -> tuple[tuple[str, str], ...]:
    for source in sources:
        for path in sorted(source.rglob("*.parquet")) if source.is_dir() else [source]:
            if path.suffix == ".parquet" and not path.name.startswith((".", "_")) and path.is_file():
                import pyarrow.parquet as pq

                return tuple((field.name, _spark_type(field.type)) for field in pq.read_schema(path))
    return ()


def _location_key(location: str) -> tuple[str, str, str]:
    parsed = urlparse(location)
    return parsed.scheme or "file", parsed.netloc, parsed.path.rstrip("/")


def _in_scheme_of(location: str, uri: str) -> str:
    _, bucket, path = _location_key(location)
    scheme, upload_bucket, _ = _location_key(uri)
    return f"{scheme}://{bucket}{path}" if location and bucket == upload_bucket else location


class SparkTableRegistrationMixin(ExternalObjectGuardMixin):
    schema_is_namespace_only = True
    stores_staging_ownership = False
    external_refusal_error = ConfigurationError
    external_name_mapped_formats = frozenset({"parquet", "iceberg", "delta"})
    _external_plan: tuple[dict[str, str], dict[str, str]] | None = None
    _source_paths: Callable[[str], list[Path]] | None = None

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
        table_stats = self._count_registered_tables(connection, tables)
        return table_stats, elapsed_seconds(start_time), {"table_uris": table_uris}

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
        self._refuse_unreadable_sources(source_dir, tables, file_format, table_format.lower(), data_files)
        self._csv_definitions = (
            self._prepare_csv_tables(benchmark, source_dir, tables, data_files) if table_format.lower() == "csv" else {}
        )
        benchmark_name = getattr(benchmark, "name", None) or type(benchmark).__name__
        self._external_plan = None
        self._source_paths = lambda table: self._table_sources(source_dir, table, file_format, data_files)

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
    def _table_sources(
        source_dir: Path,
        table: str,
        file_format: str,
        data_files: Mapping[str, str | Path | Sequence[str | Path]] | None,
    ) -> list[Path]:
        if data_files is None:
            return resolve_table_source_files(source_dir, table, file_format)
        entry = data_files.get(table) or []
        return [Path(path) for path in ([entry] if isinstance(entry, (str, Path)) else entry)]

    def _table_source_formats(
        self,
        source_dir: Path,
        table: str,
        file_format: str,
        data_files: Mapping[str, str | Path | Sequence[str | Path]] | None,
    ) -> set[str]:
        return _source_formats(self._table_sources(source_dir, table, file_format, data_files))

    def _known_csv_dialects(
        self,
        benchmark: Any,
        source_dir: Path,
        tables: list[str],
        data_files: Mapping[str, str | Path | Sequence[str | Path]] | None,
    ) -> Iterator[tuple[str, list[Path], CsvDialect]]:
        resolver = DataSourceResolver(platform_name=self.platform_name, table_mode="external", requested_format="csv")
        data_source = resolver.locate(benchmark, source_dir) or DataSource(source_type="none", tables={})
        declared_by_benchmark = isinstance(getattr(benchmark, "csv_delimiter", None), str) or isinstance(
            getattr(benchmark, "csv_has_header", None), bool
        )
        for table in tables:
            files = sorted(_data_files(self._table_sources(source_dir, table, "csv", data_files)))
            if not files:
                continue
            metadata = data_source.table_metadata.get(table.lower())
            declared = metadata is not None and any(key.startswith("csv_") for key in metadata)
            if not declared and not declared_by_benchmark:
                raise self._csv_refusal(table, "BenchBox does not know their delimiter or whether they have a header")
            if conflicting := data_source.conflicting_settings.get(table.lower()):
                raise self._csv_refusal(table, f"its files differ in {', '.join(conflicting)}")
            dialects = [resolve_csv_dialect(data_source, table, path, benchmark) for path in files]
            if any(dialect != dialects[0] for dialect in dialects[1:]):
                raise self._csv_refusal(
                    table, "its files differ in delimiter or header, and one table cannot declare both"
                )
            yield table, files, dialects[0]

    def _csv_refusal(self, table: str, reason: str) -> ConfigurationError:
        return ConfigurationError(
            f"Cannot load CSV table '{table}' on {self.platform_name}: {reason}. Nothing was uploaded. "
            f"Run again with {self._readable_format_options('parquet')}."
        )

    def _refuse_extra_fields(self, table: str, files: list[Path], dialect: CsvDialect, names: list[str]) -> None:
        if any(
            has_trailing_delimiter(
                path,
                dialect.delimiter,
                names,
                quotechar=dialect.quote,
                encoding=dialect.encoding,
            )
            for path in files
        ):
            raise self._csv_refusal(
                table, "its rows have more fields than the table has columns, such as a trailing delimiter"
            )

    def _prepare_csv_tables(
        self,
        benchmark: Any,
        source_dir: Path,
        tables: list[str],
        data_files: Mapping[str, str | Path | Sequence[str | Path]] | None,
    ) -> dict[str, tuple[list[tuple[str, str]], str]]:
        definitions = {}
        for table, files, dialect in self._known_csv_dialects(benchmark, source_dir, tables, data_files):
            try:
                columns = external_columns(benchmark, table, self.platform_name)
            except ValueError as e:
                raise self._csv_refusal(table, f"its column names and types are unknown ({e})") from e
            types = [(name, _spark_column_type(column_type)) for name, column_type in columns]
            if dialect.normalize_booleans and any(column_type == "BOOLEAN" for _, column_type in types):
                raise self._csv_refusal(table, "Spark cannot read the way its boolean values are written")
            self._refuse_extra_fields(table, files, dialect, [name for name, _ in types])
            options = {
                "header": str(dialect.has_header).lower(),
                "delimiter": dialect.delimiter,
                **spark_quoting_options(dialect.quote),
                "mode": "FAILFAST",
            }
            if dialect.has_header:
                options["enforceSchema"] = "false"
            if dialect.null_marker is not None:
                options["nullValue"] = dialect.null_marker
            if (encoding := delimited_encoding(dialect.encoding)) != "utf-8":
                options["encoding"] = encoding
            definitions[table] = (
                types,
                ", ".join(f"{key} {_spark_literal(value)}" for key, value in options.items()),
            )
        return definitions

    def _refuse_unreadable_sources(
        self,
        source_dir: Path,
        tables: list[str],
        file_format: str,
        table_format: str,
        data_files: Mapping[str, str | Path | Sequence[str | Path]] | None,
    ) -> None:
        for table in tables:
            found = self._table_source_formats(source_dir, table, file_format, data_files)
            if not found or (found == {table_format} and table_format in _REGISTRABLE_FORMATS - {"iceberg"}):
                continue
            advice = f"Nothing was uploaded. Run again with {self._readable_format_options(table_format)}."
            if "iceberg" in found:
                raise ConfigurationError(f"{_ICEBERG_REFUSAL} Table '{table}' is an Iceberg folder. {advice}")
            raise ConfigurationError(
                f"Cannot load table '{table}' on {self.platform_name}: its data is in {' and '.join(sorted(found))} "
                f"format, but the table would be created as {table_format}, which cannot read it. {advice}"
            )

    def _readable_format_options(self, table_format: str) -> str:
        return "--table-format delta" if table_format == "delta" else "--table-format parquet"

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
                location = self._escape_external_location(uri)
                create = self._create_table_statement(name, table, location, file_format)
                if actions[table] == REPLACE:
                    self._run_spark_ddl(f"DROP TABLE {name}")
                self._run_spark_ddl(create)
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
        found = {
            table: ExternalDefinition(
                _in_scheme_of(details.get("Location", ""), table_uris[table]),
                details.get("Provider", ""),
                _spark_columns(details),
                _spark_settings(details),
            )
            for table, details in current.items()
        }
        requested = {
            table: ExternalDefinition(
                uri,
                file_format,
                self._registered_columns(table, file_format, found.get(table)),
                comparable=file_format.lower() != "csv",
            )
            for table, uri in table_uris.items()
        }
        manifests = self._upload_manifests()
        if any(not self.definition_matches(found[table], requested[table]) for table in found):
            benchmark = benchmark or self._requested_benchmark(manifests, table_uris)
        return self.plan_external_tables(requested, found, benchmark=benchmark or "", manifests=manifests)

    def _registered_columns(
        self, table: str, file_format: str, existing: ExternalDefinition | None
    ) -> tuple[tuple[str, str], ...]:
        if file_format.lower() == "csv":
            return tuple(getattr(self, "_csv_definitions", {}).get(table, ([], ""))[0])
        if existing is None:
            return ()
        if file_format.lower() != "parquet" or self._source_paths is None:
            return ()
        return parquet_source_columns(self._source_paths(table))

    def _registration_database(self) -> str:
        return getattr(self, "database", "") or ""

    def _lookup_spark_tables(self, connection: Any, database: str, tables: list[str]) -> dict[str, dict[str, str]]:
        scope = f" IN {database}" if database else ""
        statement = f"SHOW TABLE EXTENDED{scope} LIKE '{'|'.join(tables)}'"
        with self.catalog_lookup(tables):
            rows = self._query_table_details(connection, statement)
            if rows is None:
                raise ValueError("the lookup returned no result")
            details = _parse_table_details(rows)
            if rows and not details:
                raise ValueError(f"no table entry can be read from the lookup result: {str(rows)[:200]}")
            return details

    def _query_table_details(self, connection: Any, statement: str) -> Any:
        result = self.execute_query(connection, statement, query_id="spark-table-lookup")
        if result.get("status") != "SUCCESS":
            raise RuntimeError(result.get("error") or result.get("status"))
        return result.get("results")

    def _count_registered_tables(self, connection: Any, tables: list[str]) -> dict[str, int]:
        table_stats: dict[str, int] = {}
        for table in tables:
            table_stats[table] = self._count_external_table_rows(connection, table)
            logger.info(f"Registered external table '{table}' ({table_stats[table]:,} rows)")
        return table_stats

    def _external_count_sql(self, table_name: str) -> str:
        database = self._registration_database()
        self._validate_external_identifier(table_name, "table name")
        if database:
            self._validate_external_identifier(database, "database name")
            qualified = f"{database}.{table_name}"
        else:
            qualified = table_name
        types, _ = getattr(self, "_csv_definitions", {}).get(table_name, ([], ""))
        parsed = "".join(f", COUNT(`{name}`)" for name, _ in types)
        return f"SELECT COUNT(*) AS row_count{parsed} FROM {qualified}"

    def _external_count_rows(self, connection: Any, table_name: str) -> list[Any]:
        result = self.execute_query(
            connection,
            self._external_count_sql(table_name),
            query_id=f"external-count-{table_name}",
        )
        if result.get("status") != "SUCCESS":
            raise RuntimeError(
                f"External table row count failed for '{table_name}': {result.get('error') or result.get('status')}"
            )
        return result.get("results") or []

    def _count_external_table_rows(self, connection: Any, table_name: str) -> int:
        rows = require_count_result(self._external_count_rows(connection, table_name), table_name)
        for row in rows:
            if isinstance(row, dict):
                values = list(row.values())
            elif isinstance(row, (list, tuple)):
                values = list(row)
            else:
                values = [row]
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

    def _create_table_statement(self, qualified_name: str, table: str, location: str, file_format: str) -> str:
        if file_format.lower() != "csv":
            return f"CREATE TABLE {qualified_name} USING {file_format.upper()} LOCATION '{location}'"
        definition = getattr(self, "_csv_definitions", {}).get(table)
        if definition is None:
            raise ConfigurationError(
                f"Cannot register CSV table '{table}' without its columns, delimiter and header setting."
            )
        types, options = definition
        columns = ", ".join(f"`{name}` {column_type}" for name, column_type in types)
        return f"CREATE TABLE {qualified_name} ({columns}) USING CSV OPTIONS ({options}) LOCATION '{location}'"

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
        if file_format not in _REGISTRABLE_FORMATS:
            raise ConfigurationError(
                f"Unsupported external table format {file_format!r}: expected one of {sorted(_REGISTRABLE_FORMATS)}."
            )
        return file_format

    @staticmethod
    def _detect_table_source_format(source_dir: Path, table: str) -> str | None:
        formats = _source_formats(resolve_table_source_files(source_dir, table))
        table_folders = formats & {"delta", "iceberg"}
        if table_folders:
            return min(table_folders)
        return next(iter(formats)) if len(formats) == 1 else None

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
                "them, or stage Parquet sources instead."
            )
        raise ConfigurationError(
            f"External table sources are {only.upper()} files, which Spark cannot register; "
            "stage Parquet/CSV/Delta sources instead."
        )

    def create_external_tables(
        self, benchmark: Any, connection: Any, data_dir: Path, *, namespace_ready: bool = False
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
            raise ConfigurationError(f"{_ICEBERG_REFUSAL} Run again with {self._readable_format_options('parquet')}.")
        self.external_format = file_format

        self._require_staging()
        if not namespace_ready:
            self.create_schema(benchmark, connection)
        table_uris, _ = self.stage_and_register_tables(
            benchmark, connection, source_path, tables, file_format, file_format
        )

        table_stats = self._count_registered_tables(connection, tables)
        return table_stats, elapsed_seconds(start_time), {"table_uris": table_uris}
