from __future__ import annotations

import hashlib
import logging
import os
import re
import stat
import tempfile
from collections import ChainMap
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq

from benchbox.core.manifest import (
    ConvertedFileEntry,
    ManifestV2,
    TableFormats,
    load_manifest,
    upgrade_v1_to_v2,
    verify_recorded_sha256,
    write_manifest,
)
from benchbox.core.manifest.io import _manifest_v2_to_dict
from benchbox.utils.checksums import sha256_file
from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME, DatagenBackendError
from benchbox.utils.datagen_manifest import compute_entry_size
from benchbox.utils.dataset_generation import dataset_lock, new_generation
from benchbox.utils.format_converters import (
    ConversionOptions,
    ConversionResult,
    DeltaConverter,
    DuckLakeConverter,
    IcebergConverter,
    ParquetConverter,
    VortexConverter,
)
from benchbox.utils.format_converters.base import ArrowTypeMapper, ConversionError, DelimitedFileDialect
from benchbox.utils.format_converters.parquet_converter import _verify_partition_ownership
from benchbox.utils.native_datagen import (
    NATIVE_ORGANIZATION_VERSION,
    PARQUET_ROW_GROUP_ROWS,
    load_benchbox_datagen,
    read_parquet_writer,
    write_native_tables,
)
from benchbox.utils.table_inventory import source_paths

logger = logging.getLogger(__name__)

_DIGIT_RUN = re.compile(r"(\d+)")
_DELIMITED_SOURCE_FORMATS = ("tbl", "dat", "csv")
_SNAPSHOT_CHUNK_BYTES = 1024 * 1024


def _parquet_destination(table: str, generation: Path, options: ConversionOptions) -> Path:
    if not table or table in {".", ".."} or Path(table).name != table:
        raise ValueError(f"Invalid Parquet table name: {table!r}")
    return generation / (table if options.partition_cols else f"{table}.parquet")


def _manifest_output_path(output_file: Path, manifest_root: Path) -> str:
    resolved_output = output_file.resolve()
    resolved_root = manifest_root.resolve()
    try:
        return resolved_output.relative_to(resolved_root).as_posix()
    except ValueError:
        return str(resolved_output)


def _table_format_entries(manifest: ManifestV2, table_name: str, format_key: str) -> list[ConvertedFileEntry]:
    target = format_key.lower()
    return [
        entry
        for fmt, entries in manifest.tables[table_name].formats.items()
        if fmt.lower() == target
        for entry in entries
    ]


def _validate_destinations(
    manifest: ManifestV2,
    root: Path,
    destinations: dict[str, Path],
    planned_sources: list[Path],
    *,
    source_inodes: set[tuple[int, int]] | None = None,
) -> None:
    if not destinations:
        return
    resolved_destinations = {table: path.resolve() for table, path in destinations.items()}
    selected = set(resolved_destinations.values())
    reserved = {
        (root / entry.path).resolve()
        for inventory in manifest.tables.values()
        for fmt, entries in inventory.formats.items()
        for entry in entries
        if fmt.lower() != "parquet" or (root / entry.path).resolve() not in selected
    }
    reserved_inodes = set(source_inodes or ())
    for path in (*planned_sources, *reserved):
        if path.is_file():
            st = path.stat()
            if st.st_ino:
                reserved_inodes.add((st.st_dev, st.st_ino))
    for table, path in destinations.items():
        resolved = resolved_destinations[table]
        if path.is_symlink():
            raise ValueError(f"Parquet destination aliases another file: {path}")
        if path.is_file():
            st = path.stat()
            if st.st_nlink > 1 or (st.st_ino and (st.st_dev, st.st_ino) in reserved_inodes):
                raise ValueError(f"Parquet destination aliases another file: {path}")
        elif path.is_dir():
            for child in path.rglob("*"):
                if child.is_symlink():
                    raise ValueError(f"Parquet destination aliases another file: {path}")
                if child.is_file():
                    cst = child.stat()
                    if cst.st_nlink > 1 or (cst.st_ino and (cst.st_dev, cst.st_ino) in reserved_inodes):
                        raise ValueError(f"Parquet destination aliases another file: {path}")
        if any(resolved.is_relative_to(other) or other.is_relative_to(resolved) for other in reserved):
            raise ValueError(f"Overlapping Parquet destination for {table}: {path}")
        reserved.add(resolved)


def _source_key(entries: list[ConvertedFileEntry]) -> list[list[Any]]:
    return [
        [entry.path, entry.size_bytes, entry.row_count, entry.metadata.get("sha256"), entry.checksum]
        for entry in entries
    ]


def _parquet_physical_options(
    options: ConversionOptions, schema: dict[str, Any], source_entries: list[ConvertedFileEntry]
) -> dict[str, Any]:
    fields = ArrowTypeMapper.build_arrow_schema(schema, strict=options.strict_schema)
    return {
        "schema": [[field.name, str(field.type), field.nullable] for field in fields],
        "sources": _source_key(source_entries),
        "compression": options.compression,
        "row_group_size": options.row_group_size,
        "merge_shards": options.merge_shards,
        "partition_cols": options.partition_cols,
        "data_page_version": options.data_page_version,
        "source_dialects": [asdict(dialect) for dialect in options.file_dialects.values()],
        "verified_shard_rows": list(options.expected_shard_rows),
        "strict_schema": options.strict_schema,
    }


def _validate_conversion_sources(
    paths: list[Path], entries: list[ConvertedFileEntry], *, parquet: bool, require_verified_source: bool
) -> None:
    for path, entry in zip(paths, entries, strict=True):
        if not path.is_file():
            raise ValueError(f"Manifest source is not a file: {path}")
        if path.stat().st_size != entry.size_bytes:
            raise ValueError(f"Manifest source size differs at {path}")
        if parquet:
            digest = sha256_file(path)
            if not verify_recorded_sha256(entry, digest) and require_verified_source:
                raise ValueError(f"Cannot verify historical source {path}; regenerate the source data")
            entry.metadata["sha256"] = digest


def _snapshot_and_verify_sources(
    plans: list[_TableConversionPlan], snapshot_root: Path
) -> tuple[dict[str, list[Path]], set[tuple[int, int]]]:
    seen: set[tuple[int, int] | Path] = set()
    source_inodes: set[tuple[int, int]] = set()
    snapshots: dict[str, list[Path]] = {}
    for plan_idx, plan in enumerate(plans):
        table_snapshots: list[Path] = []
        for shard_idx, (path, entry) in enumerate(zip(plan.source_files, plan.source_entries, strict=True)):
            try:
                src_stream = path.open("rb")
            except (FileNotFoundError, IsADirectoryError):
                raise ValueError(f"Manifest source is not a file: {path}") from None
            with src_stream:
                info = os.fstat(src_stream.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError(f"Manifest source is not a file: {path}")
                identity: tuple[int, int] | Path = (info.st_dev, info.st_ino) if info.st_ino else path.resolve()
                if identity in seen:
                    raise ValueError(f"Manifest lists duplicate source file {path}")
                seen.add(identity)
                if info.st_ino:
                    source_inodes.add((info.st_dev, info.st_ino))
                shard_dir = snapshot_root / f"{plan_idx}_{shard_idx}"
                shard_dir.mkdir()
                dst_path = shard_dir / path.name
                hasher = hashlib.sha256()
                copied = 0
                with dst_path.open("wb") as dst_stream:
                    while chunk := src_stream.read(_SNAPSHOT_CHUNK_BYTES):
                        hasher.update(chunk)
                        dst_stream.write(chunk)
                        copied += len(chunk)
            if copied != entry.size_bytes:
                raise ValueError(f"Manifest source size differs at {path}")
            digest = hasher.hexdigest()
            if not verify_recorded_sha256(entry, digest) and plan.require_verified_source:
                raise ValueError(f"Cannot verify historical source {path}; regenerate the source data")
            entry.metadata["sha256"] = digest
            table_snapshots.append(dst_path)
        if plan.physical_options is not None:
            plan.physical_options["sources"] = _source_key(plan.source_entries)
        snapshots[plan.table_name] = table_snapshots
    return snapshots, source_inodes


def _parquet_checksums(path: Path, files: list[Path]) -> dict[str, str]:
    return {file.relative_to(path).as_posix(): sha256_file(file) for file in files}


def _published_layout(entry: ConvertedFileEntry) -> dict[str, Any]:
    layout = {key: entry.metadata[key] for key in ("row_group_size", "compression")}
    layout["writer"] = entry.metadata["parquet_writer"]
    if options := entry.conversion_options.get("physical_options"):
        physical = {
            key: value
            for key, value in options.items()
            if key not in {"sources", "file_headers", "source_dialects", "verified_shard_rows"}
        }
        if dialects := options.get("source_dialects"):
            if all(dialect == dialects[0] for dialect in dialects):
                physical.update(dialects[0])
            else:
                physical["shard_dialects"] = dialects
        elif "source_dialects" not in options:
            overrides = options.get("file_headers") or {}
            sources = options.get("sources") or []
            effective_headers = [overrides.get(Path(source[0]).name, options.get("has_header")) for source in sources]
            if effective_headers and len(set(effective_headers)) > 1:
                physical.pop("has_header", None)
                physical["shard_headers"] = effective_headers
            elif effective_headers:
                physical["has_header"] = effective_headers[0]
        layout["physical_options"] = physical
    return layout


@dataclass(frozen=True)
class _TableConversionPlan:
    table_name: str
    source_files: list[Path]
    source_entries: list[ConvertedFileEntry]
    schema: dict[str, Any]
    table_options: ConversionOptions
    physical_options: dict[str, Any] | None
    require_verified_source: bool
    position: str


def _chunk_order_key(entry: Any) -> list[str | int]:
    return [int(part) if index % 2 else part for index, part in enumerate(_DIGIT_RUN.split(str(entry.path)))]


class FormatConversionOrchestrator:
    def __init__(self) -> None:
        self.committed_manifest: dict[str, Any] | None = None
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
        expected_manifest: dict[str, Any] | None = None,
    ) -> dict[str, ConversionResult]:
        self.committed_manifest = None
        manifest_path = manifest_path.resolve()
        with dataset_lock(manifest_path):
            manifest = load_manifest(manifest_path, expected=expected_manifest)
            if not isinstance(manifest, ManifestV2):
                manifest = upgrade_v1_to_v2(manifest)
            results = self._convert_locked(manifest, manifest_path, output_dir, target_format, schemas, options)
            self.committed_manifest = _manifest_v2_to_dict(manifest)
            return results

    def _convert_locked(
        self,
        manifest: ManifestV2,
        manifest_path: Path,
        output_dir: Path,
        target_format: str,
        schemas: dict[str, dict[str, Any]],
        options: ConversionOptions | None,
    ) -> dict[str, ConversionResult]:

        target_key = target_format.lower()
        converter = self._get_converter(target_key)
        layout = manifest.extra_fields.get("data_organization")
        self._require_compatible_layout(layout, target_key)

        if (
            target_key == "parquet"
            and manifest.extra_fields.get("generator_backend") == NATIVE_BACKEND_NAME
            and not layout
        ):
            native_options = options or ConversionOptions()
            return self._publish_native_parquet(manifest, manifest_path, output_dir, native_options)

        base_options = options or ConversionOptions()
        use_parquet_batch = target_key == "parquet" and isinstance(converter, ParquetConverter)
        plans, destinations, reused = self._plan_table_conversions(
            manifest,
            output_dir,
            target_format,
            target_key,
            schemas,
            base_options,
            defer_source_verification=use_parquet_batch,
        )

        planned_sources = [path for plan in plans for path in plan.source_files]
        source_paths(planned_sources)
        _validate_destinations(manifest, output_dir, destinations, planned_sources)
        if use_parquet_batch and plans:
            return self._convert_and_publish_parquet_batch(
                converter, manifest, manifest_path, output_dir, plans, destinations, base_options
            )
        results = {}
        generation = new_generation(base_options.output_dir or output_dir) if plans else None
        for plan in plans:
            logger.info(f"[{plan.position}] Converting table: {plan.table_name}")
            options = replace(plan.table_options, output_dir=generation)
            results[plan.table_name] = self._convert_table(converter, manifest, replace(plan, table_options=options))

        if results:
            self._update_manifest_with_results(manifest, results, target_key, output_dir, base_options)
        elif reused and manifest.format_preference[:1] != [target_key]:
            manifest.format_preference = [target_key, *(fmt for fmt in manifest.format_preference if fmt != target_key)]
        else:
            return results
        write_manifest(manifest, manifest_path)
        return results

    def _plan_table_conversions(
        self,
        manifest: ManifestV2,
        output_dir: Path,
        target_format: str,
        target_key: str,
        schemas: dict[str, dict[str, Any]],
        base_options: ConversionOptions,
        *,
        defer_source_verification: bool = False,
    ) -> tuple[list[_TableConversionPlan], dict[str, Path], bool]:
        plans: list[_TableConversionPlan] = []
        destinations: dict[str, Path] = {}
        reused = False
        total_tables = len(manifest.tables)

        for idx, table_name in enumerate(manifest.tables, 1):
            source_format, source_entries = self._get_source_format_and_entries(
                manifest, table_name, target_format=target_key
            )
            source_files = [output_dir / f.path for f in source_entries]

            if not source_files:
                logger.warning(f"No source files found for table: {table_name}")
                continue

            if source_format == target_key:
                self._check_same_format(table_name, target_key, source_files, source_entries, base_options)
                if target_key == "parquet":
                    for index, path in enumerate(source_files):
                        destinations[f"{table_name}:{index}"] = path
                logger.info(f"[{idx}/{total_tables}] Skipping {table_name}: already available in {target_format}")
                continue

            schema = schemas.get(table_name)
            if not schema:
                logger.warning(f"No schema found for table: {table_name}, skipping")
                continue

            table_options = base_options
            if source_format in _DELIMITED_SOURCE_FORMATS:
                table_options = self._resolve_conversion_options(
                    manifest, base_options, output_dir, source_files, source_entries
                )
                if manifest.extra_fields.get("row_counts_source") == "measured":
                    counts = tuple(entry.row_count for entry in source_entries)
                    if any(not isinstance(count, int) or isinstance(count, bool) or count < 0 for count in counts):
                        raise ValueError(f"Invalid measured source shard row counts for {table_name}")
                    expected = table_options.expected_row_count
                    table_options = replace(
                        table_options,
                        expected_shard_rows=counts,
                        expected_row_count=sum(counts) if expected is None else expected,
                    )
            physical_options = (
                _parquet_physical_options(table_options, schema, source_entries) if target_key == "parquet" else None
            )
            if physical_options is not None and self._reuse_parquet(
                manifest, table_name, output_dir, table_options, physical_options
            ):
                destinations[table_name] = output_dir / _table_format_entries(manifest, table_name, "parquet")[0].path
                reused = True
                continue

            targets = _table_format_entries(manifest, table_name, target_key)
            require_verified = bool(targets)
            if not defer_source_verification:
                _validate_conversion_sources(
                    source_files,
                    source_entries,
                    parquet=target_key == "parquet",
                    require_verified_source=require_verified,
                )
            if physical_options is not None and not defer_source_verification:
                physical_options["sources"] = _source_key(source_entries)
            plans.append(
                _TableConversionPlan(
                    table_name=table_name,
                    source_files=source_files,
                    source_entries=source_entries,
                    schema=schema,
                    table_options=table_options,
                    physical_options=physical_options,
                    require_verified_source=require_verified,
                    position=f"{idx}/{total_tables}",
                )
            )
        return plans, destinations, reused

    def _convert_and_publish_parquet_batch(
        self,
        converter: Any,
        manifest: ManifestV2,
        manifest_path: Path,
        output_dir: Path,
        plans: list[_TableConversionPlan],
        destinations: dict[str, Path],
        base_options: ConversionOptions,
    ) -> dict[str, ConversionResult]:
        results: dict[str, ConversionResult] = {}
        root = base_options.output_dir or output_dir
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".benchbox-parquet-src-", dir=root) as staging:
            snapshots, source_inodes = _snapshot_and_verify_sources(plans, Path(staging))
            generation = new_generation(root)
            for plan in plans:
                destinations[plan.table_name] = _parquet_destination(plan.table_name, generation, plan.table_options)
            planned_sources = [path for plan in plans for path in plan.source_files]
            _validate_destinations(manifest, output_dir, destinations, planned_sources, source_inodes=source_inodes)
            for plan in plans:
                staged_files = snapshots[plan.table_name]
                dialects = plan.table_options.file_dialects
                options = replace(
                    plan.table_options,
                    output_dir=generation,
                    file_dialects={
                        staged: dialects[path]
                        for path, staged in zip(plan.source_files, staged_files, strict=True)
                        if path in dialects
                    },
                )
                results[plan.table_name] = self._convert_table(
                    converter,
                    manifest,
                    replace(plan, table_options=options, source_files=staged_files),
                )
        self._commit_parquet(manifest, manifest_path, output_dir, results, base_options)
        return results

    def _publish_native_parquet(
        self, manifest: ManifestV2, manifest_path: Path, output_dir: Path, options: ConversionOptions
    ) -> dict[str, ConversionResult]:
        results = self._convert_native_parquet(manifest, output_dir, options)
        self._retain_native_selection(manifest, results)
        self._commit_parquet(manifest, manifest_path, output_dir, results, options)
        return results

    def _commit_parquet(
        self,
        manifest: ManifestV2,
        manifest_path: Path,
        output_dir: Path,
        results: dict[str, ConversionResult],
        options: ConversionOptions,
    ) -> None:
        for name, result in results.items():
            (path,) = result.output_files
            files = sorted(path.rglob("*.parquet")) if path.is_dir() else [path]
            rows = 0
            for file in files:
                with pq.ParquetFile(file, page_checksum_verification=True) as reader:
                    rows += sum(batch.num_rows for batch in reader.iter_batches())
            if rows != result.row_count:
                raise RuntimeError(f"Decoded Parquet row count mismatch for {name}: {rows} != {result.row_count}")
            if path.is_dir():
                _verify_partition_ownership(path, path, result.metadata.get("parquet_sha256"), require_receipt=True)
            else:
                result.metadata["parquet_sha256"] = _parquet_checksums(path, files)
        self._update_manifest_with_results(manifest, results, "parquet", output_dir, options)
        _validate_destinations(
            manifest,
            output_dir,
            {name: result.output_files[0] for name, result in results.items()},
            [],
        )
        write_manifest(manifest, manifest_path)

    @staticmethod
    def _retain_native_selection(manifest: ManifestV2, results: dict[str, ConversionResult]) -> None:
        selection = manifest.extra_fields.get("native_table_selection")
        if selection is not None:
            if results.keys() != set(selection):
                raise DatagenBackendError("Native Parquet output does not match the requested table selection.")
            for stale_table in manifest.tables.keys() - results.keys():
                del manifest.tables[stale_table]

    def _check_same_format(
        self,
        table: str,
        fmt: str,
        paths: list[Path],
        entries: list[ConvertedFileEntry],
        options: ConversionOptions,
    ) -> None:
        if options.partition_cols or not all(path.exists() for path in paths):
            raise RuntimeError(f"Cannot convert {table} from {fmt} to {fmt} without delimited source files")
        source_paths(paths, check_files=False)
        for path, entry in zip(paths, entries, strict=True):
            if path.is_symlink():
                raise RuntimeError(f"Existing {fmt} path cannot be a symlink for {table}: {path}")
            if entry.is_directory != path.is_dir():
                raise RuntimeError(f"Existing {fmt} entry kind mismatch for {table}: {path}")
            if fmt != "parquet" and not entry.is_directory and (entry.checksum or "sha256" in entry.metadata):
                verify_recorded_sha256(entry, sha256_file(path))
        if fmt == "parquet":
            selected = []
            for path, entry in zip(paths, entries, strict=True):
                recorded = entry.metadata.get("parquet_sha256")
                has_physical = bool(entry.conversion_options.get("physical_options"))
                if entry.is_directory:
                    if entry.checksum or "sha256" in entry.metadata:
                        raise RuntimeError(f"Existing Parquet checksum mismatch for {table}: {path}")
                    try:
                        _verify_partition_ownership(path, path, recorded, require_receipt=has_physical)
                    except ConversionError as exc:
                        raise RuntimeError(f"Existing Parquet checksum mismatch for {table}: {path}") from exc
                    files = sorted(path.rglob("*.parquet"))
                else:
                    files = [path]
                    if (
                        not files
                        or (has_physical and recorded is None)
                        or (recorded is not None and recorded != _parquet_checksums(path, files))
                    ):
                        raise RuntimeError(f"Existing Parquet checksum mismatch for {table}: {path}")
                    if entry.checksum or "sha256" in entry.metadata:
                        verify_recorded_sha256(entry, sha256_file(path))
                selected.extend(files)
            paths = source_paths(selected)
        if options.validate_row_count:
            expected = options.expected_row_count
            if expected is None:
                expected = _recorded_row_total(entries)
            self._validate_existing_same_format_files(table, fmt, paths, expected)

    def _convert_table(
        self,
        converter: Any,
        manifest: ManifestV2,
        plan: _TableConversionPlan,
    ) -> ConversionResult:
        options = plan.table_options
        if options.expected_row_count is None:
            source_row_count = self._get_source_row_count(manifest, plan.table_name)
            if source_row_count is not None:
                options = replace(options, expected_row_count=source_row_count)
        try:
            result = converter.convert(
                source_files=plan.source_files,
                table_name=plan.table_name,
                schema=plan.schema,
                options=options,
            )
        except Exception as e:
            logger.error(f"[{plan.position}] ✗ Failed to convert {plan.table_name}: {e}")
            raise RuntimeError(f"Conversion failed for table {plan.table_name}") from e
        if plan.physical_options is not None:
            result.conversion_options["physical_options"] = plan.physical_options
        compression_info = f"{result.compression_ratio:.2f}x" if result.compression_ratio > 0 else "N/A"
        logger.info(
            f"[{plan.position}] ✓ Converted {plan.table_name}: {result.row_count:,} rows, compression: {compression_info}"
        )
        return result

    @staticmethod
    def _require_compatible_layout(layout: dict[str, Any] | None, target_format: str) -> None:
        if not layout:
            return
        if target_format != layout["format"]:
            raise DatagenBackendError(
                f"Cannot convert organized {layout['format']} tables to {target_format} and preserve their layout. "
                "Generate the organized data directly in the requested format."
            )
        if layout.get("version") != NATIVE_ORGANIZATION_VERSION:
            raise DatagenBackendError("The organized data predates typed layouts; regenerate it with --force.")

    def _reuse_parquet(
        self,
        manifest: ManifestV2,
        table_name: str,
        output_dir: Path,
        options: ConversionOptions,
        physical_options: dict[str, Any],
    ) -> bool:
        existing = _table_format_entries(manifest, table_name, "parquet")
        if len(existing) != 1:
            return False

        entry = existing[0]
        if entry.conversion_options.get("physical_options") != physical_options:
            return False

        partitioned = bool(options.partition_cols)
        root = (options.output_dir or output_dir).resolve()
        path = output_dir / entry.path
        parent = path.parent.resolve()
        if parent != root and not (parent.parent == root and parent.name.startswith(".benchbox-generation-")):
            return False
        if path.name != (table_name if partitioned else f"{table_name}.parquet") or entry.is_directory != partitioned:
            return False

        if not (path.is_dir() if partitioned else path.is_file()) or compute_entry_size(path) != entry.size_bytes:
            return False

        if partitioned:
            try:
                _verify_partition_ownership(path, path, entry.metadata.get("parquet_sha256"), require_receipt=True)
            except ConversionError:
                return False
            files = sorted(path.rglob("*.parquet"))
        else:
            files = [path]
            if path.is_symlink() or entry.metadata.get("parquet_sha256") != _parquet_checksums(path, files):
                return False
        expected_rows = None
        if options.validate_row_count:
            expected_rows = options.expected_row_count
            if expected_rows is None:
                expected_rows = self._get_source_row_count(manifest, table_name)
            if expected_rows is None:
                validated = entry.metadata.get("measured_source_row_count")
                if isinstance(validated, int) and not isinstance(validated, bool) and validated >= 0:
                    expected_rows = validated
            if expected_rows is None:
                return False
        try:
            if expected_rows is not None and entry.row_count != expected_rows:
                return False
            self._validate_existing_same_format_files(table_name, "parquet", files, entry.row_count)
        except RuntimeError:
            return False
        return True

    def _convert_native_parquet(
        self,
        manifest: ManifestV2,
        output_dir: Path,
        options: ConversionOptions,
    ) -> dict[str, ConversionResult]:
        unsupported = [
            name
            for name, present in (
                ("partition columns", bool(options.partition_cols)),
                ("a custom row-group size", options.row_group_size != PARQUET_ROW_GROUP_ROWS),
                ("a data page version", options.data_page_version is not None),
                ("unmerged shards", not options.merge_shards),
                ("discarding the source files", not options.preserve_source),
                ("the DuckDB writer requirement", bool(options.metadata.get("require_duckdb_writer"))),
                (
                    "CSV dialect overrides",
                    options.delimiter is not None
                    or options.has_header is not None
                    or bool(options.file_headers or options.file_dialects or options.null_marker),
                ),
            )
            if present
        ]
        if unsupported:
            raise DatagenBackendError(
                f"--datagen-backend native writes whole-table Parquet files with {PARQUET_ROW_GROUP_ROWS}-row row "
                f"groups and does not support {', '.join(unsupported)}; remove it or pass --datagen-backend legacy."
            )
        for table in manifest.tables:
            source_format, entries = self._get_source_format_and_entries(manifest, table, target_format="parquet")
            if source_format not in _DELIMITED_SOURCE_FORMATS:
                continue
            paths = [output_dir / entry.path for entry in entries]
            effective = self._resolve_conversion_options(manifest, options, output_dir, paths, entries)
            if len(set(effective.file_dialects.values())) > 1:
                raise DatagenBackendError(f"Native Parquet regeneration does not support mixed CSV dialects in {table}")
        recorded_version = manifest.extra_fields.get("generator_backend_version")
        installed_version = str(load_benchbox_datagen().__version__)
        if recorded_version != installed_version:
            raise DatagenBackendError(
                f"the delimited data was generated by benchbox-datagen {recorded_version}, but "
                f"{installed_version} is installed; regenerate the data with --force."
            )
        target_root = options.output_dir or output_dir
        for name in manifest.extra_fields.get("native_table_selection") or manifest.tables:
            _parquet_destination(name, target_root, options)
        generation = write_native_tables(
            manifest.benchmark,
            manifest.scale_factor,
            new_generation(target_root),
            table_format="parquet",
            compression=options.compression or "none",
            options=manifest.extra_fields.get("native_options"),
            seed=manifest.extra_fields.get("native_seed"),
            tables=manifest.extra_fields.get("native_table_selection"),
        )
        results: dict[str, ConversionResult] = {}
        for table_name, table_file in generation.files.items():
            parquet_metadata = pq.read_metadata(table_file.path)
            if options.validate_row_count:
                expected_rows = options.expected_row_count
                if expected_rows is None:
                    expected_rows = self._get_source_row_count(manifest, table_name)
                if expected_rows is not None and expected_rows != parquet_metadata.num_rows:
                    raise RuntimeError(
                        f"Row count mismatch for {table_name}: expected {expected_rows}, "
                        f"found {parquet_metadata.num_rows} in Parquet"
                    )
            source_entries = self._get_source_entries(manifest, table_name)
            results[table_name] = ConversionResult(
                output_files=[table_file.path],
                row_count=parquet_metadata.num_rows,
                source_size_bytes=sum(entry.size_bytes for entry in source_entries),
                output_size_bytes=table_file.size_bytes,
                metadata={
                    "row_groups": parquet_metadata.num_row_groups,
                    "compression": options.compression,
                    "partitioned": False,
                    "parquet_writer": read_parquet_writer(table_file.path),
                },
                converted_at=datetime.now(timezone.utc).isoformat(),
                conversion_options={
                    "compression": options.compression,
                    "row_group_size": PARQUET_ROW_GROUP_ROWS,
                    "merge_shards": True,
                    "partition_cols": [],
                    "validate_row_count": options.validate_row_count,
                },
            )
        return results

    def _resolve_conversion_options(
        self,
        manifest: ManifestV2,
        options: ConversionOptions,
        source_root: Path,
        source_files: list[Path],
        source_entries: list[ConvertedFileEntry],
    ) -> ConversionOptions:
        extras = manifest.extra_fields
        headers = options.headers_for(source_files, root=source_root)
        dialects = {}
        for path, entry in zip(source_files, source_entries, strict=True):
            try:
                dialect = options.file_dialects.get(path)
                if dialect is None:
                    metadata = ChainMap(entry.metadata, extras)
                    encoding = metadata.get("csv_encoding")
                    if encoding not in (None, "", "utf-8", "UTF-8"):
                        raise ValueError(f"unsupported encoding {encoding!r}")
                    if metadata.get("csv_normalize_booleans"):
                        raise ValueError("boolean normalization is not supported")
                    quote = metadata.get("csv_quote", '"')
                    dialect = DelimitedFileDialect(
                        delimiter=options.delimiter if options.delimiter is not None else metadata.get("csv_delimiter"),
                        has_header=headers.get(
                            path,
                            options.has_header if options.has_header is not None else metadata.get("csv_has_header"),
                        ),
                        null_marker=options.null_marker if options.null_marker else metadata.get("csv_null_marker", ""),
                        quote=None if quote == "" else quote,
                    )
                dialect.initial_delimiter(path)
            except ValueError as exc:
                raise ValueError(f"Unsupported CSV dialect in {path}: {exc}") from exc
            dialects[path] = dialect
        return replace(options, file_headers={}, file_dialects=dialects)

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

    def _get_source_files(self, manifest: ManifestV2, table_name: str, output_dir: Path) -> list[Path]:
        return [output_dir / f.path for f in self._get_source_entries(manifest, table_name)]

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

    def _update_manifest_with_results(
        self,
        manifest: ManifestV2,
        results: dict[str, ConversionResult],
        target_format: str,
        output_dir: Path,
        effective_options: ConversionOptions | None = None,
    ) -> None:
        for table_name, result in results.items():
            table_formats = manifest.tables.get(table_name)
            if not table_formats:
                table_formats = TableFormats(formats={})
                manifest.tables[table_name] = table_formats

            converted_files = []
            for output_file in result.output_files:
                file_entry = ConvertedFileEntry(
                    path=_manifest_output_path(output_file, output_dir),
                    size_bytes=result.output_size_bytes,
                    row_count=result.row_count,
                    converted_from=result.source_format,
                    converted_at=result.converted_at,
                    compression=result.conversion_options.get("compression"),
                    row_groups=result.metadata.get("row_groups"),
                    is_directory=output_file.is_dir(),
                    conversion_options=result.conversion_options,
                    metadata={
                        "parquet_writer": result.metadata["parquet_writer"],
                        "row_group_size": result.conversion_options.get("row_group_size"),
                        "row_groups": result.metadata.get("row_groups"),
                        "compression": result.conversion_options.get("compression"),
                    }
                    if target_format.lower() == "parquet" and "parquet_writer" in result.metadata
                    else {},
                )
                if target_format == "parquet" and (
                    file_entry.conversion_options.get("physical_options") or "parquet_sha256" in result.metadata
                ):
                    file_entry.metadata["parquet_sha256"] = (
                        result.metadata["parquet_sha256"]
                        if file_entry.is_directory
                        else result.metadata.get("parquet_sha256") or _parquet_checksums(output_file, [output_file])
                    )
                    if "measured_source_row_count" in result.metadata:
                        file_entry.metadata["measured_source_row_count"] = result.metadata["measured_source_row_count"]
                converted_files.append(file_entry)

            table_formats.formats[target_format] = converted_files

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
        from benchbox.utils.datagen_version import (
            PARQUET_WRITER,
            PARTITIONED_PARQUET_WRITER,
            compute_datagen_identity_hash,
        )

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
        table_layouts = None
        if layout:
            table_layouts = {
                table: _published_layout(entries[0])
                for table, formats in manifest.tables.items()
                if (entries := formats.formats.get("parquet"))
            }
            parquet_writer = "+".join(sorted({entry["writer"] for entry in table_layouts.values()}))
            sizes = {entry["row_group_size"] for entry in table_layouts.values()}
            row_group_size = next(iter(sizes)) if len(sizes) == 1 else None
            manifest.extra_fields["parquet_table_layouts"] = table_layouts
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
            )
            return
        configuration: dict[str, Any] | None = None
        raw_skew = manifest.extra_fields.get("skew_configuration")
        native_seed = manifest.extra_fields.get("native_seed")
        native_configuration = manifest.extra_fields.get("data_generation_configuration")
        if isinstance(raw_skew, dict):
            configuration = raw_skew
        elif isinstance(native_configuration, dict):
            configuration = native_configuration
        elif native_seed is not None:
            configuration = {"seed": native_seed}
        native_options = manifest.extra_fields.get("native_options")
        if layout:
            configuration = {
                **(configuration or {}),
                **({"options": native_options} if native_options else {}),
                "data_organization": layout,
                "parquet_table_layouts": table_layouts,
            }
        backend = manifest.extra_fields.get("generator_backend")
        backend_version = manifest.extra_fields.get("generator_backend_version")
        manifest.extra_fields["parquet_data_generation_identity_hash"] = compute_datagen_identity_hash(
            manifest.benchmark,
            configuration,
            backend=str(backend) if backend is not None else None,
            backend_version=str(backend_version) if backend_version is not None else None,
            parquet_writer=parquet_writer,
            parquet_row_group_size=row_group_size,
            scale_factor=manifest.scale_factor,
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
            from deltalake import DeltaTable

            def count_rows(path: Path) -> int:
                return DeltaTable(str(path)).to_pyarrow_dataset().count_rows()
        elif target_format == "iceberg":
            from pyiceberg.table import StaticTable

            from benchbox.utils.iceberg_layout import resolve_iceberg_metadata_file

            def count_rows(path: Path) -> int:
                metadata = resolve_iceberg_metadata_file(path)
                if metadata is None:
                    raise FileNotFoundError(f"No Iceberg metadata in {path}")
                return StaticTable.from_metadata(str(metadata)).scan().count()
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


def _recorded_row_total(entries: list[Any]) -> int | None:
    counts = [getattr(entry, "row_count", None) for entry in entries]
    if not counts or any(not isinstance(rc, int) or isinstance(rc, bool) or rc < 0 for rc in counts):
        return None
    return sum(counts)
