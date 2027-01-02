from __future__ import annotations

import logging
import os
import re
import shutil
from contextlib import ExitStack, closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from benchbox.core.manifest import (
    ConvertedFileEntry,
    ManifestV2,
    TableFormats,
    load_manifest,
    upgrade_v1_to_v2,
    write_manifest,
)
from benchbox.core.manifest.file_headers import FILE_HEADERS_KEY, conflicting_settings, merge_entry_metadata
from benchbox.core.native_dialects import declared_value_dialect
from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME, DatagenBackendError
from benchbox.utils.datagen_contract import recorded_output_stamp
from benchbox.utils.datagen_manifest import file_sha256, forget_replaced_files, layout_requested, read_source_manifest
from benchbox.utils.datagen_version import PARQUET_WRITER, PARTITIONED_PARQUET_WRITER, native_source_staleness
from benchbox.utils.file_format import delimited_encoding, delimited_null_marker
from benchbox.utils.format_converters import (
    ConversionOptions,
    ConversionResult,
    DeltaConverter,
    DuckLakeConverter,
    IcebergConverter,
    ParquetConverter,
    VortexConverter,
)
from benchbox.utils.format_converters.base import DEFAULT_NULL_MARKER
from benchbox.utils.format_converters.iceberg_converter import stage_first_version
from benchbox.utils.generation_marker import dataset_lock
from benchbox.utils.native_datagen import (
    DELIMITED_EXTENSIONS,
    NATIVE_ORGANIZATION_VERSION,
    PARQUET_ROW_GROUP_ROWS,
    NativeLibraryRequest,
    NativeTableFile,
    publish_native_tables,
    validate_native_parquet_request,
    vector_row_group_layout,
    vector_table_layouts,
)
from benchbox.utils.organized_publication import (
    GenerationLeases,
    converting_table,
    owned_table_paths,
    publishing_files,
    refuse_unlisted_files,
    remove_replaced_files,
)
from benchbox.utils.source_files import refuse_repeated_sources

logger = logging.getLogger(__name__)

_DIGIT_RUN = re.compile(r"(\d+)")
_DELIMITED_SOURCE_FORMATS = ("tbl", "dat", "csv")


_PARQUET_STAMP_KEYS = (
    "parquet_writer",
    "parquet_row_group_size",
    "parquet_table_layouts",
    "parquet_data_generation_identity_hash",
)


def _parquet_physical_options(options: ConversionOptions) -> dict[str, Any]:
    return {
        "compression": options.compression,
        "row_group_size": options.row_group_size,
        "merge_shards": options.merge_shards,
        "partition_cols": options.partition_cols,
        "data_page_version": options.data_page_version,
        "delimiter": options.delimiter,
        "has_header": options.has_header,
        "null_marker": options.null_marker,
        "quote": options.quote,
        **({"encoding": options.encoding} if options.encoding not in (None, "utf-8") else {}),
        "file_headers": options.file_headers,
        "strict_schema": options.strict_schema,
    }


def _parquet_table_layouts(manifest: ManifestV2) -> dict[str, dict[str, Any]]:
    organized = manifest.extra_fields.get("data_organization")
    layouts = {}
    for table, formats in manifest.tables.items():
        if not (entries := formats.formats.get("parquet")):
            continue
        entry = entries[0]
        metadata = entry.metadata
        if organized:
            layouts[table] = {
                "writer": metadata["parquet_writer"],
                "row_group_size": metadata["row_group_size"],
                "compression": metadata["compression"],
            }
            if physical_options := entry.conversion_options.get("physical_options"):
                layouts[table]["physical_options"] = physical_options
        elif table == "vectors" and len(entries) > 1 and manifest.benchmark == "vector_search":
            layouts.update(
                vector_table_layouts(
                    ((entry.row_count, entry.row_groups) for entry in entries if entry.row_count is not None),
                    manifest.extra_fields["native_options"]["dimensions"],
                )
            )
        elif "row_group_bytes" in metadata:
            layouts[table] = {key: metadata[key] for key in ("row_group_size", "row_group_bytes", "row_group_rows")}
    return layouts


def _exports_elsewhere(options: ConversionOptions, output_dir: Path) -> bool:
    return options.output_dir is not None and options.output_dir.resolve() != output_dir.resolve()


def _chunk_order_key(entry: Any) -> list[str | int]:
    return [int(part) if index % 2 else part for index, part in enumerate(_DIGIT_RUN.split(str(entry.path)))]


class FormatConversionOrchestrator:
    def __init__(self) -> None:
        self.kept_codecs: set[str] = set()
        self.kept_entries: dict[str, list[Any]] = {}
        self._converters = {
            "parquet": ParquetConverter(),
            "delta": DeltaConverter(),
            "iceberg": IcebergConverter(),
            "ducklake": DuckLakeConverter(),
            "vortex": VortexConverter(),
        }

    def convert_benchmark_tables(
        self,
        manifest_path: Path,
        output_dir: Path,
        target_format: str,
        schemas: dict[str, dict[str, Any]],
        options: ConversionOptions | None = None,
        *,
        export: bool = False,
    ) -> dict[str, ConversionResult]:
        target_key = target_format.lower()
        self.kept_entries.clear()
        if target_key in {"delta", "iceberg"} and isinstance(output_dir, Path) and not export:
            snapshot = load_manifest(manifest_path)
            if (
                isinstance(snapshot, ManifestV2)
                and snapshot.tables
                and all(table.formats.keys() == {target_key} for table in snapshot.tables.values())
            ):
                with closing(GenerationLeases()) as leases:
                    for table in snapshot.tables.values():
                        for entry in table.formats[target_key]:
                            if entry.is_directory:
                                leases.hold(output_dir, output_dir / entry.path)
                    if load_manifest(manifest_path) != snapshot:
                        raise DatagenBackendError("The manifest changed before validation. Retry the conversion.")
                    result = self._convert_tables(
                        manifest_path, output_dir, target_key, schemas, options, direct=snapshot
                    )
                    if load_manifest(manifest_path) != snapshot:
                        raise DatagenBackendError("The manifest changed during validation. Retry the conversion.")
                    return result

        target_dir = (options.output_dir if options else None) or output_dir
        with ExitStack() as locks:
            for directory in sorted({output_dir.resolve(), target_dir.resolve()}):
                locks.enter_context(dataset_lock(directory))
            if export and (target_dir / manifest_path.name).exists():
                raise DatagenBackendError(
                    f"{target_dir} already holds a {target_key} dataset. Remove it or choose another --output."
                )
            results = self._convert_tables(manifest_path, output_dir, target_format, schemas, options, export=export)
            if export:
                self._write_export_manifest(manifest_path, target_dir, target_key, results, options)
            return results

    def _convert_tables(
        self,
        manifest_path: Path,
        output_dir: Path,
        target_format: str,
        schemas: dict[str, dict[str, Any]],
        options: ConversionOptions | None,
        *,
        direct: ManifestV2 | None = None,
        export: bool = False,
    ) -> dict[str, ConversionResult]:
        logger.info(f"Loading manifest: {manifest_path}")
        manifest = direct or load_manifest(manifest_path)

        if not isinstance(manifest, ManifestV2):
            logger.info("Upgrading manifest v1 to v2")
            manifest = upgrade_v1_to_v2(manifest)

        target_key = target_format.lower()
        converter = self._get_converter(target_key)
        layout = manifest.extra_fields.get("data_organization")
        self._require_compatible_layout(layout, target_key)
        self._require_part_set_format(manifest.extra_fields.get("part_set"), target_key)

        if (
            target_key == "parquet"
            and manifest.extra_fields.get("generator_backend") == NATIVE_BACKEND_NAME
            and manifest.benchmark.lower() in DELIMITED_EXTENSIONS
            and not layout
        ):
            return self._write_native_parquet(manifest, manifest_path, output_dir, options or ConversionOptions())

        results = {}
        tables_list = list(manifest.tables.keys())
        total_tables = len(tables_list)
        refuse_repeated_sources(
            {name: self._get_source_files(manifest, name, output_dir, target_key) for name in tables_list}
        )

        logger.info(f"Converting {total_tables} tables to {target_format}")
        if export:
            self._require_exportable_tables(manifest, output_dir, target_key, schemas)

        base_options = options or ConversionOptions()
        in_place = direct is None and not _exports_elsewhere(base_options, output_dir)

        for idx, table_name in enumerate(tables_list, 1):
            logger.info(f"[{idx}/{total_tables}] Converting table: {table_name}")

            source_format, source_entries = self._get_source_format_and_entries(
                manifest, table_name, target_format=target_key
            )
            source_files = [output_dir / f.path for f in source_entries]

            if not source_files and direct is None:
                logger.warning(f"No source files found for table: {table_name}")
                continue

            if source_format == target_key:
                if source_files and not base_options.partition_cols and all(f.exists() for f in source_files):
                    self._keep_target_files(table_name, target_key, source_files, source_entries, base_options)
                    self.kept_entries[table_name] = source_entries
                    logger.info(f"[{idx}/{total_tables}] Skipping {table_name}: already available in {target_format}")
                    continue
                raise RuntimeError(
                    f"Cannot convert {table_name} from {source_format} to {target_format} without delimited source files"
                )

            missing_files = [f for f in source_files if not f.exists()]
            if missing_files:
                logger.error(f"Missing source files for {table_name}: {missing_files}")
                continue

            schema = schemas.get(table_name)
            if not schema:
                logger.warning(f"No schema found for table: {table_name}, skipping")
                continue

            table_options = self._resolve_conversion_options(manifest, base_options, source_entries)
            physical_options = _parquet_physical_options(table_options) if layout and target_key == "parquet" else None
            if physical_options is not None and self._reuse_mixed_parquet(
                manifest, table_name, output_dir, source_entries, table_options, physical_options
            ):
                continue
            if in_place and not results and self._withdraw_dataset_stamp(manifest, target_key):
                write_manifest(manifest, manifest_path)
            results[table_name] = self._convert_table(
                converter,
                manifest,
                table_name,
                source_files,
                schema,
                table_options,
                physical_options,
                f"{idx}/{total_tables}",
                (base_options.output_dir or output_dir) / table_name,
            )
            if in_place:
                self._add_converted_files(manifest, {table_name: results[table_name]}, target_key, manifest_path.parent)
                write_manifest(manifest, manifest_path)

        if in_place and (results or self._converted_without_stamp(manifest, target_key)):
            self._stamp_converted_dataset(manifest, results, target_key, base_options)
            write_manifest(manifest, manifest_path)
        return results

    def _require_exportable_tables(
        self, manifest: ManifestV2, output_dir: Path, target_key: str, schemas: dict[str, dict[str, Any]]
    ) -> None:
        missing = []
        for table_name in manifest.tables:
            source_format, entries = self._get_source_format_and_entries(manifest, table_name, target_format=target_key)
            complete = entries and all((output_dir / entry.path).exists() for entry in entries)
            if not complete or (source_format != target_key and not schemas.get(table_name)):
                missing.append(table_name)
        if missing:
            raise DatagenBackendError(
                f"Nothing was exported: no complete source files or schema for {', '.join(missing)}"
            )

    @staticmethod
    def _withdraw_dataset_stamp(manifest: ManifestV2, target_format: str) -> bool:
        if target_format not in manifest.format_preference:
            return False
        manifest.format_preference.remove(target_format)
        if target_format == "parquet":
            for key in _PARQUET_STAMP_KEYS:
                manifest.extra_fields.pop(key, None)
        return True

    @staticmethod
    def _converted_without_stamp(manifest: ManifestV2, target_format: str) -> bool:
        return target_format not in manifest.format_preference and all(
            target_format in table.formats for table in manifest.tables.values()
        )

    def _keep_target_files(
        self,
        table_name: str,
        target_key: str,
        source_files: list[Path],
        source_entries: list[Any],
        options: ConversionOptions,
    ) -> None:
        if options.validate_row_count:
            expected_rows = _expected_rows(options, source_entries)
            self._validate_existing_same_format_files(table_name, target_key, source_files, expected_rows)
        self.kept_codecs.update(
            codec for entry in source_entries if (codec := entry.metadata.get("compression", entry.compression))
        )

    def _write_native_parquet(
        self, manifest: ManifestV2, manifest_path: Path, output_dir: Path, options: ConversionOptions
    ) -> dict[str, ConversionResult]:
        self._require_native_parquet_options(options)
        self._require_current_native_source(manifest)
        if self._native_parquet_unchanged(manifest, output_dir, options):
            logger.info("Native Parquet output is already current; nothing to convert")
            return {}
        results = self._convert_native_parquet(manifest, output_dir, options)
        if _exports_elsewhere(options, output_dir):
            return results
        selection = manifest.extra_fields.get("native_table_selection")
        if selection is not None:
            if results.keys() != set(selection):
                raise DatagenBackendError("Native Parquet output does not match the requested table selection.")
            for stale_table in manifest.tables.keys() - results.keys():
                del manifest.tables[stale_table]
        self._update_manifest_with_results(manifest, results, "parquet", output_dir, options)
        if "parquet_compression" in manifest.extra_fields:
            manifest.extra_fields["parquet_compression"] = options.compression or "none"
        write_manifest(manifest, manifest_path)
        return results

    def _convert_table(
        self,
        converter: Any,
        manifest: ManifestV2,
        table_name: str,
        source_files: list[Path],
        schema: dict[str, Any],
        options: ConversionOptions,
        physical_options: dict[str, Any] | None,
        position: str,
        directory: Path,
    ) -> ConversionResult:
        writes_folder = isinstance(converter, (DeltaConverter, IcebergConverter, DuckLakeConverter)) or (
            isinstance(converter, ParquetConverter) and bool(options.partition_cols)
        )
        if options.expected_row_count is None:
            source_row_count = self._get_source_row_count(manifest, table_name)
            if source_row_count is not None:
                options = replace(options, expected_row_count=source_row_count)
        try:
            if writes_folder:
                result = converter.convert(
                    source_files=source_files, table_name=table_name, schema=schema, options=options
                )
            else:
                target_dir = directory.parent
                name = f"{table_name}.{'parquet' if isinstance(converter, ParquetConverter) else 'vortex'}"
                with publishing_files(
                    target_dir, owned_table_paths(target_dir, read_source_manifest(target_dir)), [name]
                ) as work:
                    result = converter.convert(
                        source_files=source_files,
                        table_name=table_name,
                        schema=schema,
                        options=replace(options, output_dir=work),
                    )
                result.output_files = [target_dir / path.name for path in result.output_files]
        except DatagenBackendError:
            raise
        except Exception as e:
            logger.error(f"[{position}] ✗ Failed to convert {table_name}: {e}")
            raise RuntimeError(f"Conversion failed for table {table_name}: {e}") from e
        if physical_options is not None:
            result.conversion_options["physical_options"] = physical_options
        compression_info = f"{result.compression_ratio:.2f}x" if result.compression_ratio > 0 else "N/A"
        logger.info(
            f"[{position}] ✓ Converted {table_name}: {result.row_count:,} rows, compression: {compression_info}"
        )
        return result

    @staticmethod
    def _require_part_set_format(part_set: dict[str, Any] | None, target_format: str) -> None:
        stored = (part_set or {}).get("table_format")
        if stored and stored != target_format:
            raise DatagenBackendError(
                f"This part set holds {stored} tables and cannot be converted to {target_format}. "
                f"Generate every part with --format {target_format}."
            )

    @staticmethod
    def _require_compatible_layout(layout: dict[str, Any] | None, target_format: str) -> None:
        if not layout:
            return
        if target_format != layout["format"]:
            if not layout_requested(layout):
                raise DatagenBackendError(
                    f"This dataset holds only {layout['format']} tables, with no delimited files to convert. "
                    f"Regenerate it with --table-format {target_format}."
                )
            raise DatagenBackendError(
                f"Cannot convert organized {layout['format']} tables to {target_format} and preserve their layout. "
                "Generate the organized data directly in the requested format."
            )
        if layout.get("version") != NATIVE_ORGANIZATION_VERSION:
            raise DatagenBackendError("The organized data predates typed layouts; regenerate it with --force.")

    def _reuse_mixed_parquet(
        self,
        manifest: ManifestV2,
        table_name: str,
        output_dir: Path,
        source_entries: list[Any],
        options: ConversionOptions,
        physical_options: dict[str, Any],
    ) -> bool:
        existing = manifest.tables[table_name].formats.get("parquet", [])
        output_root = options.output_dir or output_dir
        paths = [output_dir / entry.path for entry in existing]
        if not existing or not all(
            entry.conversion_options.get("physical_options") == physical_options
            and entry.metadata.get("parquet_writer") in {PARQUET_WRITER, PARTITIONED_PARQUET_WRITER}
            and path.parent == output_root
            and path.is_file()
            for entry, path in zip(existing, paths, strict=True)
        ):
            return False
        if options.validate_row_count:
            expected_rows = _expected_rows(options, source_entries)
            self._validate_existing_same_format_files(table_name, "parquet", paths, expected_rows)
        return True

    @staticmethod
    def _require_native_parquet_options(options: ConversionOptions) -> None:
        validate_native_parquet_request(
            partition_cols=options.partition_cols,
            row_group_size=options.row_group_size,
            data_page_version=options.data_page_version,
            merge_shards=options.merge_shards,
            preserve_source=options.preserve_source,
            require_duckdb_writer=bool(options.metadata.get("require_duckdb_writer")),
        )

    @staticmethod
    def _native_parquet_unchanged(manifest: ManifestV2, output_dir: Path, options: ConversionOptions) -> bool:
        if not manifest.tables or _exports_elsewhere(options, output_dir):
            return False
        selection = manifest.extra_fields.get("native_table_selection")
        if selection is not None and manifest.tables.keys() != set(selection):
            return False
        codec = options.compression or "none"
        for formats in manifest.tables.values():
            entries = formats.formats.get("parquet")
            if not entries:
                return False
            for entry in entries:
                path = output_dir / entry.path
                recorded_codec = entry.metadata.get("compression", entry.compression)
                if not path.is_file() or path.stat().st_size != entry.size_bytes or recorded_codec != codec:
                    return False
        return True

    @staticmethod
    def _require_current_native_source(manifest: ManifestV2) -> None:
        stale = native_source_staleness(
            {**manifest.extra_fields, "benchmark": manifest.benchmark, "scale_factor": manifest.scale_factor}
        )
        if stale is not None:
            raise DatagenBackendError(f"the generated data is stale ({stale}); regenerate the data with --force.")

    def _convert_native_parquet(
        self,
        manifest: ManifestV2,
        output_dir: Path,
        options: ConversionOptions,
    ) -> dict[str, ConversionResult]:
        target_dir = options.output_dir or output_dir
        previous = read_source_manifest(target_dir)
        owned = owned_table_paths(target_dir, previous)
        existing: dict[str, set[str]] = {}
        for path in target_dir.glob("*.parquet"):
            table, _, suffix = path.stem.partition(".")
            if table in manifest.tables and (path.stem == table or suffix.isdecimal()):
                existing.setdefault(table, set()).add(path.name)
        for table, names in existing.items():
            refuse_unlisted_files(target_dir, names, owned.get(table, ()))
        generation = publish_native_tables(
            NativeLibraryRequest(
                manifest.benchmark,
                manifest.scale_factor,
                manifest.extra_fields.get("native_options"),
                manifest.extra_fields.get("native_seed"),
                table_format="parquet",
                compression=options.compression or "none",
            ),
            target_dir,
            owned,
            tables=manifest.extra_fields.get("native_table_selection"),
            parts=manifest.extra_fields.get("native_parts", 1),
        )
        for table, file in generation.files.items():
            if table in existing:
                remove_replaced_files(target_dir, table, existing[table], (part.path for part in file.parts))
        if existing and _exports_elsewhere(options, output_dir):
            forget_replaced_files(target_dir, previous)
        results: dict[str, ConversionResult] = {}
        dimensions = (manifest.extra_fields.get("native_options") or {}).get("dimensions")

        def file_metadata(table: str, part: NativeTableFile) -> dict[str, Any]:
            metadata: dict[str, Any] = {"row_groups": part.row_groups, "sha256": part.sha256}
            if table == "vectors" and manifest.benchmark == "vector_search" and part.row_groups is not None:
                metadata.update(vector_row_group_layout(part.rows, part.row_groups, int(dimensions)) or {})
            return metadata

        for table_name, table_file in generation.files.items():
            if options.validate_row_count:
                expected_rows = options.expected_row_count
                if expected_rows is None:
                    expected_rows = self._get_source_row_count(manifest, table_name)
                if expected_rows is not None and expected_rows != table_file.rows:
                    raise RuntimeError(
                        f"Row count mismatch for {table_name}: expected {expected_rows}, "
                        f"found {table_file.rows} in Parquet"
                    )
            source_entries = self._get_source_entries(manifest, table_name)
            files = table_file.parts
            metadata: dict[str, Any] = {
                "compression": options.compression,
                "partitioned": False,
                "parquet_writer": files[0].parquet_writer,
            }
            if table_file.segments:
                metadata["parts"] = [
                    {"size_bytes": part.size_bytes, "row_count": part.rows, **file_metadata(table_name, part)}
                    for part in files
                ]
            else:
                metadata.update(file_metadata(table_name, table_file))
            results[table_name] = ConversionResult(
                output_files=[part.path for part in files],
                row_count=table_file.rows,
                source_size_bytes=sum(entry.size_bytes for entry in source_entries),
                output_size_bytes=table_file.size_bytes,
                metadata=metadata,
                converted_at=datetime.now(timezone.utc).isoformat(),
                conversion_options={
                    "compression": options.compression,
                    "row_group_size": PARQUET_ROW_GROUP_ROWS,
                    "merge_shards": len(files) == 1,
                    "partition_cols": [],
                    "validate_row_count": options.validate_row_count,
                },
            )
        return results

    def _resolve_conversion_options(
        self,
        manifest: ManifestV2,
        options: ConversionOptions | None,
        source_entries: list[Any] | None = None,
    ) -> ConversionOptions:
        base_opts = options or ConversionOptions()
        overrides = {
            "csv_delimiter": base_opts.delimiter is not None,
            "csv_quote": base_opts.quote is not None,
            "csv_encoding": base_opts.encoding is not None,
            "csv_null_marker": base_opts.null_marker is not DEFAULT_NULL_MARKER,
        }
        if conflicting := [key for key in conflicting_settings(source_entries or []) if not overrides.get(key, True)]:
            raise RuntimeError(
                f"Cannot convert {Path(source_entries[0].path).name}: "
                f"the files of this table differ in {', '.join(conflicting)}"
            )
        extras = manifest.extra_fields or {}
        entry_meta: dict[str, Any] = {}
        for entry in source_entries or ():
            meta = getattr(entry, "metadata", None)
            if isinstance(meta, dict) and meta:
                entry_meta = meta
                break

        delimiter = base_opts.delimiter
        if delimiter is None:
            raw_delim = entry_meta.get("csv_delimiter", extras.get("csv_delimiter"))
            if isinstance(raw_delim, str) and len(raw_delim) == 1:
                delimiter = raw_delim

        has_header = base_opts.has_header
        if has_header is None:
            raw_header = entry_meta.get("csv_has_header", extras.get("csv_has_header"))
            if isinstance(raw_header, bool):
                has_header = raw_header

        current = declared_value_dialect(manifest.benchmark)
        null_marker = base_opts.null_marker
        if null_marker is DEFAULT_NULL_MARKER:
            declared = entry_meta if "csv_null_marker" in entry_meta else extras
            null_marker = declared.get("csv_null_marker")
            if null_marker is None:
                null_marker = current.get("csv_null_marker")
            if null_marker is None and "csv_null_marker" not in declared:
                null_marker = delimited_null_marker(source_entries[0].path) if source_entries else ""

        quote = base_opts.quote
        if quote is None:
            quote = entry_meta.get("csv_quote", extras.get("csv_quote"))
        if quote is None:
            quote = current.get("csv_quote")

        encoding = base_opts.encoding
        if encoding is None:
            declared_encoding = entry_meta.get("csv_encoding", extras.get("csv_encoding"))
            if declared_encoding:
                encoding = delimited_encoding(declared_encoding)

        file_headers = dict(base_opts.file_headers)
        if base_opts.has_header is None:
            merged = merge_entry_metadata(source_entries or [])
            file_headers = (merged or {}).get(FILE_HEADERS_KEY) or file_headers

        if (delimiter, has_header, null_marker, quote, encoding, file_headers) == (
            base_opts.delimiter,
            base_opts.has_header,
            base_opts.null_marker,
            base_opts.quote,
            base_opts.encoding,
            base_opts.file_headers,
        ):
            return base_opts
        return replace(
            base_opts,
            delimiter=delimiter,
            has_header=has_header,
            null_marker=null_marker,
            quote=quote,
            encoding=encoding,
            file_headers=file_headers,
        )

    def _get_converter(self, format_name: str):
        converter = self._converters.get(format_name.lower())
        if not converter:
            available = ", ".join(self._converters.keys())
            raise ValueError(f"Unknown format: {format_name}. Available formats: {available}")
        return converter

    def _get_source_format_and_entries(
        self,
        manifest: ManifestV2,
        table_name: str,
        *,
        target_format: str | None = None,
    ) -> tuple[str | None, list[Any]]:
        table_formats = manifest.tables.get(table_name)
        if not table_formats:
            return None, []

        formats = {name.lower(): files for name, files in table_formats.formats.items()}
        layout = manifest.extra_fields.get("data_organization")
        if layout and table_name in layout["tables"]:
            organized_format = layout["format"]
            return organized_format, sorted(formats[organized_format], key=_chunk_order_key)
        for name in (*_DELIMITED_SOURCE_FORMATS, "parquet", target_format):
            if name is not None and name in formats:
                logger.info(f"Using {name} files as source for {table_name}")
                return name, sorted(formats[name], key=_chunk_order_key)
        return None, []

    def _get_source_entries(self, manifest: ManifestV2, table_name: str) -> list[Any]:
        return self._get_source_format_and_entries(manifest, table_name)[1]

    def _get_source_files(
        self, manifest: ManifestV2, table_name: str, output_dir: Path, target_format: str | None = None
    ) -> list[Path]:
        _, entries = self._get_source_format_and_entries(manifest, table_name, target_format=target_format)
        return [output_dir / f.path for f in entries]

    def _get_source_row_count(self, manifest: ManifestV2, table_name: str) -> int | None:
        if manifest.extra_fields.get("row_counts_source") != "measured":
            return None
        entries = self._get_source_entries(manifest, table_name)
        if not entries:
            return None
        total = 0
        has_nonzero_size = False
        for entry in entries:
            rc = getattr(entry, "row_count", None)
            if not isinstance(rc, int) or isinstance(rc, bool) or rc < 0:
                return None
            if getattr(entry, "size_bytes", 0) > 0:
                has_nonzero_size = True
            total += rc
        if total == 0 and has_nonzero_size:
            return None
        return total

    def _write_export_manifest(
        self,
        manifest_path: Path,
        export_dir: Path,
        target_format: str,
        results: dict[str, ConversionResult],
        options: ConversionOptions | None,
    ) -> None:
        manifest = load_manifest(manifest_path)
        if not isinstance(manifest, ManifestV2):
            manifest = upgrade_v1_to_v2(manifest)
        self._add_converted_files(manifest, results, target_format, export_dir)
        self._copy_kept_tables(manifest_path.parent, export_dir, target_format)
        manifest.tables = {
            name: TableFormats(
                formats={target_format: self.kept_entries.get(name) or manifest.tables[name].formats[target_format]}
            )
            for name in manifest.tables
            if name in results or name in self.kept_entries
        }
        manifest.format_preference = []
        manifest.extra_fields.pop("part_set", None)
        if "formats" in manifest.extra_fields:
            manifest.extra_fields["formats"] = []
        if results:
            for key in _PARQUET_STAMP_KEYS:
                manifest.extra_fields.pop(key, None)
            self._stamp_converted_dataset(manifest, results, target_format, options)
        else:
            manifest.format_preference = [target_format]
        write_manifest(manifest, export_dir / manifest_path.name)

    def _copy_kept_tables(self, source_dir: Path, export_dir: Path, target_format: str) -> None:
        if target_format == "iceberg":
            for table_name, entries in self.kept_entries.items():
                self.kept_entries[table_name] = [
                    self._relocate_kept_table(source_dir, export_dir, entry) for entry in entries
                ]
            return
        names = [entry.path for entries in self.kept_entries.values() for entry in entries]
        if not names:
            return
        owned = owned_table_paths(export_dir, read_source_manifest(export_dir))
        with publishing_files(export_dir, owned, names) as work:
            for name in names:
                (work / name).parent.mkdir(parents=True, exist_ok=True)
                if (source_dir / name).is_dir():
                    shutil.copytree(source_dir / name, work / name)
                else:
                    shutil.copy2(source_dir / name, work / name)

    @staticmethod
    def _relocate_kept_table(source_dir: Path, export_dir: Path, entry: Any) -> Any:
        destination = export_dir / entry.path
        with converting_table(destination, "iceberg") as (work, written):
            stage_first_version(source_dir / entry.path, work, destination, shutil.copy2)
        return replace(
            entry,
            size_bytes=sum((destination / name).stat().st_size for name in written),
            metadata={**entry.metadata, "directory_files": sorted(written), "size_from_members": True},
        )

    def _update_manifest_with_results(
        self,
        manifest: ManifestV2,
        results: dict[str, ConversionResult],
        target_format: str,
        output_dir: Path,
        effective_options: ConversionOptions | None = None,
    ) -> None:
        self._add_converted_files(manifest, results, target_format, output_dir)
        self._stamp_converted_dataset(manifest, results, target_format, effective_options)

    def _add_converted_files(
        self,
        manifest: ManifestV2,
        results: dict[str, ConversionResult],
        target_format: str,
        output_dir: Path,
    ) -> None:
        for table_name, result in results.items():
            table_formats = manifest.tables.get(table_name)
            if not table_formats:
                table_formats = TableFormats(formats={})
                manifest.tables[table_name] = table_formats

            converted_files = []
            parts = result.metadata.get("parts")
            for index, output_file in enumerate(result.output_files):
                facts = parts[index] if parts else result.metadata
                try:
                    relative_path = output_file.relative_to(output_dir)
                except ValueError:
                    relative_path = Path(os.path.relpath(output_file.resolve(), output_dir.resolve()))

                file_entry = ConvertedFileEntry(
                    path=str(relative_path),
                    size_bytes=facts.get("size_bytes", result.output_size_bytes),
                    row_count=facts.get("row_count", result.row_count),
                    converted_from=result.source_format,
                    converted_at=result.converted_at,
                    compression=result.conversion_options.get("compression"),
                    row_groups=facts.get("row_groups"),
                    is_directory=output_file.is_dir(),
                    sha256=facts.get("sha256") or (file_sha256(output_file) if output_file.is_file() else None),
                    conversion_options=result.conversion_options,
                    metadata={
                        "parquet_writer": result.metadata["parquet_writer"],
                        "row_group_size": result.conversion_options.get("row_group_size"),
                        "row_groups": facts.get("row_groups"),
                        "compression": result.conversion_options.get("compression"),
                        **{key: facts[key] for key in ("row_group_bytes", "row_group_rows") if key in facts},
                    }
                    if target_format.lower() == "parquet" and "parquet_writer" in result.metadata
                    else {},
                )
                if file_entry.is_directory:
                    file_entry.metadata["directory_files"] = result.metadata["directory_files"]
                    if result.metadata.get("size_from_members"):
                        file_entry.metadata["size_from_members"] = True
                converted_files.append(file_entry)

            table_formats.formats[target_format] = converted_files

    def _stamp_converted_dataset(
        self,
        manifest: ManifestV2,
        results: dict[str, ConversionResult],
        target_format: str,
        effective_options: ConversionOptions | None,
    ) -> None:
        if target_format in manifest.format_preference:
            manifest.format_preference.remove(target_format)
        manifest.format_preference.insert(0, target_format)

        formats_list = manifest.extra_fields.get("formats")
        if isinstance(formats_list, list) and target_format not in formats_list:
            manifest.extra_fields["formats"] = [*formats_list, target_format]

        if target_format.lower() == "parquet":
            self._stamp_parquet_provenance(manifest, results, effective_options)

    def _stamp_parquet_provenance(
        self,
        manifest: ManifestV2,
        results: dict[str, ConversionResult],
        effective_options: ConversionOptions | None,
    ) -> None:
        from benchbox.utils.datagen_version import native_parquet_identity

        row_group_size: int | None = None
        if effective_options is not None and isinstance(effective_options.row_group_size, int):
            row_group_size = effective_options.row_group_size
        else:
            for result in results.values():
                candidate = result.conversion_options.get("row_group_size")
                if isinstance(candidate, int) and not isinstance(candidate, bool):
                    row_group_size = candidate
                    break

        native_writers = {
            writer
            for writer in (result.metadata.get("parquet_writer") for result in results.values())
            if writer is not None and writer not in {PARQUET_WRITER, PARTITIONED_PARQUET_WRITER}
        }
        parquet_writer = (
            "+".join(sorted(native_writers))
            if native_writers
            else PARTITIONED_PARQUET_WRITER
            if any(result.metadata.get("partitioned") for result in results.values())
            else PARQUET_WRITER
        )
        layout = manifest.extra_fields.get("data_organization")
        table_layouts = _parquet_table_layouts(manifest) if layout or manifest.benchmark == "vector_search" else None
        if layout and table_layouts:
            parquet_writer = "+".join(sorted({entry["writer"] for entry in table_layouts.values()}))
            sizes = {entry["row_group_size"] for entry in table_layouts.values()}
            row_group_size = next(iter(sizes)) if len(sizes) == 1 else None
        if table_layouts:
            manifest.extra_fields["parquet_table_layouts"] = table_layouts
        elif manifest.benchmark == "vector_search":
            manifest.extra_fields.pop("parquet_table_layouts", None)
        manifest.extra_fields["parquet_writer"] = parquet_writer
        if row_group_size is not None:
            manifest.extra_fields["parquet_row_group_size"] = row_group_size
        else:
            manifest.extra_fields.pop("parquet_row_group_size", None)

        if manifest.benchmark.lower() == "tpcds_obt":
            from benchbox.core.tpcds_obt.schema import get_schema_version
            from benchbox.utils.datagen_version import compute_obt_identity_hash

            backend_version = manifest.extra_fields.get("generator_backend_version")
            manifest.extra_fields["parquet_data_generation_identity_hash"] = compute_obt_identity_hash(
                scale_factor=manifest.scale_factor,
                dimension_mode=str(manifest.extra_fields.get("dimension_mode", "")),
                channels=manifest.extra_fields.get("channels") or [],
                output_format="parquet",
                obt_schema_version=get_schema_version(),
                backend_version=str(backend_version) if backend_version is not None else None,
                parquet_writer=parquet_writer,
                parquet_row_group_size=row_group_size,
                output_stamp=recorded_output_stamp(manifest.extra_fields),
            )
            return
        manifest.extra_fields["parquet_data_generation_identity_hash"] = native_parquet_identity(
            {
                **manifest.extra_fields,
                "benchmark": manifest.benchmark,
                "scale_factor": manifest.scale_factor,
            },
            parquet_writer=parquet_writer,
            parquet_row_group_size=row_group_size,
            table_layouts=table_layouts,
        )

    def _validate_existing_same_format_files(
        self,
        table_name: str,
        target_format: str,
        source_files: list[Path],
        expected_row_count: int | None,
    ) -> None:
        if target_format == "parquet":
            import pyarrow.parquet as pq

            def count_rows(path: Path) -> int:
                return pq.ParquetFile(path).metadata.num_rows
        elif target_format == "delta":
            from benchbox.utils.open_table_files import delta_row_count as count_rows
        elif target_format == "iceberg":
            from benchbox.utils.iceberg_layout import open_iceberg_directory

            def count_rows(path: Path) -> int:
                return open_iceberg_directory(path).scan().count()
        elif target_format == "vortex":
            import vortex

            def count_rows(path: Path) -> int:
                return len(vortex.open(str(path)))
        else:
            raise RuntimeError(
                f"Cannot validate existing {target_format} files for {table_name} without delimited source files"
            )
        actual_rows = 0
        for path in source_files:
            try:
                actual_rows += count_rows(path)
            except Exception as e:
                raise RuntimeError(f"Failed to validate existing {target_format} file {path} for {table_name}") from e
        if expected_row_count is not None and actual_rows != expected_row_count:
            raise RuntimeError(
                f"Existing {target_format} row count mismatch for {table_name}: "
                f"expected {expected_row_count}, found {actual_rows}"
            )


def _expected_rows(options: ConversionOptions, entries: list[Any]) -> int | None:
    return _recorded_row_total(entries) if options.expected_row_count is None else options.expected_row_count


def _recorded_row_total(entries: list[Any]) -> int | None:
    counts = [getattr(entry, "row_count", None) for entry in entries]
    if not counts or any(not isinstance(rc, int) or isinstance(rc, bool) or rc < 0 for rc in counts):
        return None
    return sum(counts)
