from __future__ import annotations

import bz2
import contextlib
import csv
import gzip
import hashlib
import io
import json
import logging
import lzma
import os
import tempfile
import time
import zlib
from collections.abc import Iterator, Mapping
from copy import copy
from decimal import Context, Decimal
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, Any, Union

import zstandard as zstd

from benchbox.core.data_fetch.locking import interprocess_lock
from benchbox.core.tpch.generator import TPCHDataGenerator
from benchbox.core.tpch.schema import get_table
from benchbox.utils.clock import elapsed_seconds, mono_time
from benchbox.utils.cloud_storage import CloudStorageGeneratorMixin, create_path_handler, is_cloud_path
from benchbox.utils.compression_mixin import CompressionMixin
from benchbox.utils.datagen_backend import resolve_bound_backend
from benchbox.utils.datagen_contract import EVIDENCE_CLASS_FIELD, recorded_output_stamp
from benchbox.utils.datagen_contract_registry import ENTRIES_FIELD
from benchbox.utils.datagen_manifest import (
    MANIFEST_FILENAME,
    PARQUET_SOURCE_FIELDS,
    REPLACED_FILES_FILENAME,
    DataGenerationManifest,
    ManifestTableEntry,
    _tree_digest,
    _tree_files,
    compute_entry_size,
    file_sha256,
    get_table_files,
    layout_requested,
    read_source_generator,
    read_source_manifest,
    recorded_sha256,
    require_manifest_files,
    resolve_compression_metadata,
    resolve_table_source,
    resolve_table_source_with_entries,
    select_source_provenance,
)
from benchbox.utils.duckdb_paths import duckdb_path_list
from benchbox.utils.file_format import detect_compression
from benchbox.utils.generation_marker import generation_in_progress
from benchbox.utils.hive_paths import hive_key_types, hive_parquet_select, hive_partition_keys, hive_table_root
from benchbox.utils.native_datagen import (
    PARQUET_ROW_GROUP_ROWS,
    data_organization_in_effect,
    manifest_matches_plain_output,
    release_parquet_dataset,
)
from benchbox.utils.open_table_files import live_table_files
from benchbox.utils.organized_publication import (
    matches_digest,
    owned_table_paths,
    publishing_files,
    record_replaceable_files,
    refuse_unlisted_files,
    remove_replaced_files,
)
from benchbox.utils.part_publication import publish_json
from benchbox.utils.path_utils import get_benchmark_runs_datagen_path
from benchbox.utils.scale_factor import format_scale_factor
from benchbox.utils.verbosity import VerbosityMixin, compute_verbosity

_SOURCE_PROVENANCE_KEYS = (
    "generator_backend",
    "generator_backend_version",
    "data_generation_identity_hash",
    "base_constants_hash",
    "data_organization",
    ENTRIES_FIELD,
    EVIDENCE_CLASS_FIELD,
)

if TYPE_CHECKING:
    import pyarrow as pa
    from cloudpathlib import CloudPath

PathLike = Union[Path, "CloudPath"]

_BULK_LOAD_SIZES = (("small", 1_000, "1k"), ("medium", 100_000, "100k"), ("large", 1_000_000, "1m"))
_BULK_PARQUET_CODECS = {"uncompressed": "none", "snappy": "snappy", "gzip": "gzip", "zstd": "zstd"}
_ORDER_PRICE_PRECISION_SCALE = (15, 2)
_BULK_METADATA = ".bulk_load_metadata.json"
_BULK_PENDING = ".bulk_load_pending.json"
_BULK_FORMAT_VERSION = 2
_BULK_CSV_SUFFIXES = (".csv", ".csv.gz", ".csv.zst", ".csv.bz2")
_BULK_PARALLEL_PARTS = tuple(f"csv_parallel_part{part}.csv" for part in range(1, 5))
_PARALLEL_ROWS_PER_PART = 1_000
_BULK_SPECIAL_FILES = (
    "csv_with_errors.csv",
    "csv_with_nulls.csv",
    "csv_upsert_data.csv",
    "csv_quoted_fields.csv",
    "csv_custom_delim.psv",
    "csv_custom_dates.csv",
    "csv_utf8_encoded.csv",
)


def _bulk_parquet_filename(size: str, suffix: str, codec: str) -> str:
    codec_suffix = "" if codec == "uncompressed" else f"_{codec}"
    return f"parquet_{size}_{suffix}{codec_suffix}.parquet"


_BULK_REQUIRED_ROWS = {
    name: count
    for size, count, suffix in _BULK_LOAD_SIZES
    for name in (
        *(f"csv_{size}_{suffix}{ext}" for ext in _BULK_CSV_SUFFIXES),
        *(_bulk_parquet_filename(size, suffix, codec) for codec in _BULK_PARQUET_CODECS),
    )
}
_BULK_REQUIRED_ROWS.update(dict.fromkeys(_BULK_PARALLEL_PARTS, _PARALLEL_ROWS_PER_PART))
_BULK_FILENAMES = frozenset((*_BULK_REQUIRED_ROWS, *_BULK_SPECIAL_FILES))


def hive_tpch_columns(table_name: str, paths: list[Path]) -> dict[str, str] | None:
    if not hive_partition_keys(paths[0]):
        return None
    columns = {column.name: column.get_sql_type() for column in get_table(table_name).columns}
    return columns if hive_key_types(paths, columns) else None


def iter_hive_parquet_batches(paths: list[Path], columns: Mapping[str, str]) -> Iterator[pa.RecordBatch]:
    import pyarrow as pa
    import pyarrow.dataset as ds

    from benchbox.core.dataframe.data_loader import hive_arrow_keys

    keys = hive_arrow_keys(paths, dict(columns))
    parsed = pa.schema([field.with_type(pa.string()) if pa.types.is_decimal(field.type) else field for field in keys])
    dataset = ds.dataset(
        [str(path) for path in paths],
        format="parquet",
        partitioning=ds.partitioning(parsed, flavor="hive"),
        partition_base_dir=str(hive_table_root(paths[0])),
    )
    for batch in dataset.to_batches(columns=list(columns), batch_size=65_536):
        target = pa.schema([keys.field(f.name) if f.name in keys.names else f for f in batch.schema])
        yield from pa.Table.from_batches([batch]).cast(target).to_batches()


class PrimitivesDataGeneratorBase(CompressionMixin, CloudStorageGeneratorMixin, VerbosityMixin):
    _benchmark_name: str
    _display_name: str
    _auxiliary_dir: str
    _logger_name: str

    def __init__(
        self,
        scale_factor: float = 1.0,
        output_dir: Union[str, Path] | None = None,
        verbose: int | bool = 0,
        quiet: bool = False,
        parallel: int = 1,
        force_regenerate: bool = False,
        compress_data: bool = False,
        compression_type: str | None = None,
        compression_level: int | None = None,
        **kwargs,
    ) -> None:
        compression_kwargs = {}
        if compress_data:
            compression_kwargs["compress_data"] = compress_data
        if compression_type is not None:
            compression_kwargs["compression_type"] = compression_type
        if compression_level is not None:
            compression_kwargs["compression_level"] = compression_level

        super().__init__(**compression_kwargs, **kwargs)

        self.scale_factor = scale_factor

        if output_dir is None:
            output_dir = get_benchmark_runs_datagen_path("tpch", scale_factor)

        self.output_dir = create_path_handler(output_dir)

        verbosity_settings = compute_verbosity(verbose, quiet)
        self.apply_verbosity(verbosity_settings)
        self.logger = logging.getLogger(self._logger_name)

        self.parallel = parallel
        self.force_regenerate = force_regenerate
        self._staging_row_counts: dict[str, int] = {}
        self._staging_parquet_metadata: dict[str, dict[str, Any]] = {}

        tpch_kwargs = {
            "scale_factor": scale_factor,
            "output_dir": self.source_dir,
            "verbose": verbose,
            "quiet": quiet,
            "parallel": parallel,
            "force_regenerate": force_regenerate,
        }
        if compress_data:
            tpch_kwargs["compress_data"] = compress_data
        if compression_type is not None:
            tpch_kwargs["compression_type"] = compression_type
        if compression_level is not None:
            tpch_kwargs["compression_level"] = compression_level

        self.tpch_generator = TPCHDataGenerator(**tpch_kwargs, **kwargs)

        self._files_dir: PathLike | None = None
        self.staging_data: dict[str, Path] = {}
        self._orders_stamp: tuple | None = None
        self._orders_digest = ""
        self._orders_member_digests: dict[Path, str] = {}

    @property
    def files_dir(self) -> PathLike:
        return self._files_dir if self._files_dir is not None else self.output_dir / self._auxiliary_dir

    @files_dir.setter
    def files_dir(self, directory: PathLike) -> None:
        self._files_dir = directory

    @property
    def source_dir(self) -> PathLike:
        native = resolve_bound_backend(getattr(self, "tpch_generator", None)).is_native
        scale = format_scale_factor(self.scale_factor)
        source_folder = f"{self.get_data_source_benchmark()}_{scale}"
        if is_cloud_path(self.output_dir):
            return self.output_dir / source_folder if native else self.output_dir
        own_folder = f"{self._benchmark_name}_{scale}"
        name = self.output_dir.name.lower()
        suffix = name[len(own_folder) :]
        if not name.startswith(own_folder) or (suffix and not suffix.startswith("__")):
            return self.output_dir / source_folder if native else self.output_dir
        return self.output_dir.parent / f"{source_folder}{suffix}"

    def manifest_matches_datagen_identity(self, manifest: dict[str, Any]) -> bool:
        if not resolve_bound_backend(self.tpch_generator).is_native:
            return not manifest.get("source_provenance") and not data_organization_in_effect(self.tpch_generator)
        source = read_source_manifest(self.source_dir)
        return (
            source.get("benchmark") == self.get_data_source_benchmark()
            and not generation_in_progress(self.source_dir)
            and self.tpch_generator.manifest_matches_datagen_identity(source)
            and manifest.get("source_provenance") == self._source_provenance(source)
            and manifest_matches_plain_output(
                manifest, self.tpch_generator.native_table_format(), self.tpch_generator.native_parquet_codec()
            )
        )

    @staticmethod
    def _source_provenance(source: dict[str, Any]) -> dict[str, Any]:
        return select_source_provenance(source, _SOURCE_PROVENANCE_KEYS)

    def generate(self) -> dict[str, Path]:
        with interprocess_lock(self._generation_lock_target()):
            return self._generate_locked()

    def _generation_lock_target(self) -> Path:
        if not is_cloud_path(self.output_dir):
            return Path(self.output_dir) / f".{self._auxiliary_dir}.generation"
        digest = hashlib.sha256(str(self.output_dir).encode("utf-8")).hexdigest()
        return Path(tempfile.gettempdir()) / "benchbox-primitives-locks" / digest

    def _generate_locked(self) -> dict[str, Path]:
        self.log_verbose(f"Generating {self._display_name} data at scale factor {self.scale_factor}...")

        if isinstance(self.output_dir, Path) and (self.output_dir / MANIFEST_FILENAME).is_file():
            owned = owned_table_paths(self.output_dir, read_source_manifest(self.output_dir))
            record_replaceable_files(self.output_dir, owned)

        self.tpch_generator.output_dir = self.source_dir
        release_parquet_dataset(self.tpch_generator, self.source_dir)
        tpch_tables = self.tpch_generator.generate()
        self.log_verbose(f"TPC-H base data available: {len(tpch_tables)} tables")

        staging_tables = self._generate_staging_table_files()
        self.log_verbose(f"Generated {len(staging_tables)} staging table files")

        self.ensure_bulk_load_files(force=self.force_regenerate)
        all_tables = {**tpch_tables, **staging_tables}
        self._write_manifest(all_tables)

        return all_tables

    def _generate_staging_table_files(self) -> dict[str, Path]:

        staging_files: dict[str, Path] = {}
        self._staging_parquet_metadata = {}
        parquet = self.tpch_generator.native_table_format() == "parquet"
        local = isinstance(self.output_dir, Path)
        owned = owned_table_paths(self.output_dir, read_source_manifest(self.output_dir)) if local else {}

        for source_table in ("orders", "lineitem"):
            stage_key = f"{source_table}_stage"
            stage_filename = f"{stage_key}.{'parquet' if parquet else 'tbl'}"
            resolved = resolve_table_source(Path(str(self.source_dir)), source_table)
            if resolved is None:
                self.log_verbose(f"No {source_table} data found, skipping {stage_filename} generation")
                continue
            fmt, paths = resolved
            self.log_verbose(f"Generating {stage_filename} from {source_table} {fmt} data...")
            with (
                publishing_files(self.output_dir, owned, [stage_filename]) if local else contextlib.nullcontext()
            ) as work:
                if parquet:
                    written = self._write_parquet_staging_file(stage_key, source_table, fmt, paths, target_dir=work)
                elif fmt == "tbl":
                    written = self._write_staging_file(
                        stage_filename, f"{source_table}.tbl*", source_paths=paths, target_dir=work
                    )
                else:
                    written = self._write_staging_file_from_arrow_source(
                        stage_filename, source_table, fmt, paths, target_dir=work
                    )
            staging_files[stage_key] = self.output_dir / written.name
            if local:
                remove_replaced_files(self.output_dir, stage_key, owned.get(stage_key, ()), [staging_files[stage_key]])

        return staging_files

    @staticmethod
    def _iter_top_n(batches: Iterator[Any], order_keys: tuple[str, ...], limit: int) -> Iterator[Any]:
        import pyarrow as pa

        kept: list[pa.RecordBatch] = []
        kept_rows = 0
        prune_at = 2 * max(limit, 65_536)

        def top() -> pa.Table:
            table = pa.Table.from_batches(kept)
            columns = [(key, "ascending") for key in order_keys if key in table.column_names]
            return (table.sort_by(columns) if columns else table).slice(0, limit)

        for batch in batches:
            kept.append(batch)
            kept_rows += batch.num_rows
            if kept_rows >= prune_at:
                kept = top().to_batches()
                kept_rows = limit
        if kept:
            yield from top().to_batches(max_chunksize=65_536)

    @contextlib.contextmanager
    def _ordered_arrow_source_batches(self, source_table: str, fmt: str, paths: list[Path], limit: int):
        from benchbox.utils.datagen_manifest import iter_table_source_batches

        order_keys = {"orders": ("o_orderkey",), "lineitem": ("l_orderkey", "l_linenumber")}.get(source_table, ())
        hive_columns = hive_tpch_columns(source_table, paths) if fmt == "parquet" else None
        try:
            import duckdb
        except ImportError:
            duckdb = None
        if fmt == "parquet" and duckdb is not None:
            import pyarrow.parquet as pq

            col_names = set(hive_columns or pq.read_schema(paths[0]).names)
            order_columns = [key for key in order_keys if key in col_names]
            self.output_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".primitives-sort-", dir=self.output_dir) as spill_dir:
                order_cols_sql = [f'"{col.replace(chr(34), chr(34) * 2)}" ASC' for col in order_columns]
                order_clause = f" ORDER BY {', '.join(order_cols_sql)}" if order_cols_sql else ""
                select = hive_parquet_select(paths, hive_columns) if hive_columns else None
                source_query = (
                    select or f"SELECT * FROM read_parquet({duckdb_path_list(paths)}, hive_partitioning=false)"
                )
                query = f"{source_query}{order_clause} LIMIT {int(limit)}"
                conn = duckdb.connect()
                try:
                    conn.execute("SET memory_limit = '256MB'")
                    escaped_spill = spill_dir.replace("'", "''")
                    conn.execute(f"SET temp_directory = '{escaped_spill}'")
                    yield conn.sql(query).to_arrow_reader(batch_size=65_536)
                except duckdb.Error as exc:
                    raise ValueError(f"Could not read {source_table} Parquet inputs: {exc}") from exc
                finally:
                    conn.close()
            return

        batches = (
            iter_hive_parquet_batches(paths, hive_columns) if hive_columns else iter_table_source_batches(fmt, paths)
        )
        yield self._iter_top_n(batches, order_keys, int(limit))

    def _write_parquet_staging_file(
        self,
        stage_key: str,
        source_table: str,
        fmt: str,
        paths: list[Path],
        limit: int = 1_000_000,
        *,
        target_dir: Path | None = None,
    ) -> PathLike:
        import pyarrow.parquet as pq

        from benchbox.utils.format_converters.parquet_converter import iter_row_groups

        output_path = (target_dir or self.output_dir) / f"{stage_key}.parquet"
        codec = self.tpch_generator.native_parquet_codec()
        written = 0
        row_groups = 0
        with (
            self._ordered_arrow_source_batches(source_table, fmt, paths, limit) as batches,
            open(output_path, "wb") as sink,
        ):
            source = iter(batches)
            first = next(source, None)
            if first is not None:

                def limited() -> Iterator[pa.RecordBatch]:
                    remaining = limit
                    for batch in chain((first,), source):
                        batch = batch.slice(0, remaining)
                        remaining -= batch.num_rows
                        yield batch
                        if remaining <= 0:
                            return

                with pq.ParquetWriter(sink, first.schema, compression=codec, store_decimal_as_integer=True) as writer:
                    for group in iter_row_groups(limited(), first.schema, PARQUET_ROW_GROUP_ROWS):
                        writer.write_table(group)
                        written += group.num_rows
                        row_groups += 1

        self._staging_row_counts[stage_key] = written
        self._staging_parquet_metadata[stage_key] = {
            "parquet_writer": "pyarrow",
            "row_group_size": PARQUET_ROW_GROUP_ROWS,
            "row_groups": row_groups,
            "compression": codec,
        }
        self.log_verbose(f"Generated {output_path} ({written} rows)")
        return output_path

    def _write_staging_file_from_arrow_source(
        self,
        filename: str,
        source_table: str,
        fmt: str,
        paths: list[Path],
        limit: int = 1_000_000,
        *,
        target_dir: Path | None = None,
    ) -> PathLike:
        output_path = (target_dir or self.output_dir) / filename
        written = 0
        with (
            self._ordered_arrow_source_batches(source_table, fmt, paths, limit) as batches,
            open(output_path, "wb") as sink,
        ):
            for batch in batches:
                columns = [column.to_pylist() for column in batch.columns]
                row_count = min(batch.num_rows, limit - written)
                for row_idx in range(row_count):
                    line = "|".join("" if col[row_idx] is None else str(col[row_idx]) for col in columns)
                    sink.write((line + "\n").encode("utf-8"))
                written += row_count
                if written >= limit:
                    break

        self.__dict__.setdefault("_staging_row_counts", {})[Path(filename).stem] = written
        self.log_verbose(f"Generated {output_path} ({written} rows)")

        if self.tpch_generator.should_use_compression():
            compressor = self.tpch_generator.get_compressor()
            compressed_path = compressor.compress_file(output_path)
            output_path.unlink()
            self.log_verbose(f"Compressed {output_path} -> {compressed_path}")
            return compressed_path

        return output_path

    @contextlib.contextmanager
    def _open_tbl_binary(self, file_path: Path):
        compression = detect_compression(file_path)
        if compression == "zstd":
            with open(file_path, "rb") as raw, zstd.ZstdDecompressor().stream_reader(raw) as reader:
                yield io.BufferedReader(reader)
        elif compression == "gzip":
            with gzip.open(file_path, "rb") as stream:
                yield stream
        elif compression == "bzip2":
            with bz2.open(file_path, "rb") as stream:
                yield stream
        elif compression == "xz":
            with lzma.open(file_path, "rb") as stream:
                yield stream
        else:
            with open(file_path, "rb") as stream:
                yield stream

    def _write_staging_file(
        self,
        filename: str,
        file_pattern: str,
        limit: int = 1_000_000,
        *,
        source_paths: list[Path] | None = None,
        target_dir: Path | None = None,
    ) -> PathLike:
        output_path = (target_dir or self.output_dir) / filename
        written = 0
        paths_to_read = source_paths if source_paths is not None else sorted(self.source_dir.glob(file_pattern))

        with open(output_path, "wb") as sink:
            for file_path in paths_to_read:
                if written >= limit:
                    break
                with self._open_tbl_binary(file_path) as stream:
                    strip_trailing_delimiter = False
                    for index, raw_line in enumerate(stream):
                        line = raw_line.rstrip(b"\r\n")
                        if index == 0:
                            if not line:
                                break
                            strip_trailing_delimiter = line.endswith(b"|")
                        if strip_trailing_delimiter and line.endswith(b"|"):
                            line = line[:-1]
                        sink.write(line + b"\n")
                        written += 1
                        if written >= limit:
                            break

        self.__dict__.setdefault("_staging_row_counts", {})[Path(filename).stem] = written
        self.log_verbose(f"Generated {output_path} ({written} rows)")

        if self.tpch_generator.should_use_compression():
            compressor = self.tpch_generator.get_compressor()
            compressed_path = compressor.compress_file(output_path)
            output_path.unlink()
            self.log_verbose(f"Compressed {filename} to {compressed_path.name}")
            return compressed_path

        return output_path

    def _write_manifest(self, table_paths: dict[str, Path]) -> None:
        if not table_paths:
            return

        source = read_source_manifest(self.source_dir) if resolve_bound_backend(self.tpch_generator).is_native else {}
        manifest = self._new_staging_manifest(source)

        file_count = 0
        for table_name, file_path in table_paths.items():
            source_entries = get_table_files(source, table_name) if source else []
            if source_entries:
                self._copy_source_entries(manifest, table_name, source, source_entries)
                file_count += len(source_entries)
                continue
            staging_counts = getattr(self, "_staging_row_counts", {})
            if table_name == "orders_stage":
                expected_rows = staging_counts.get("orders_stage", min(self._get_tpch_row_count("orders"), 1_000_000))
            elif table_name == "lineitem_stage":
                expected_rows = staging_counts.get(
                    "lineitem_stage", min(self._get_tpch_row_count("lineitem"), 1_000_000)
                )
            elif table_name == "orders":
                expected_rows = self._get_tpch_row_count("orders")
            elif table_name == "lineitem":
                expected_rows = self._get_tpch_row_count("lineitem")
            elif table_name in [
                "orders_new",
                "orders_summary",
                "lineitem_enriched",
                "bulk_load_target",
                "write_ops_log",
                "batch_metadata",
            ]:
                continue
            else:
                expected_rows = self._get_tpch_row_count(table_name)

            if isinstance(file_path, list):
                chunk_count = len(file_path)
                rows_per_chunk = expected_rows // chunk_count if chunk_count else expected_rows
                remainder = expected_rows - rows_per_chunk * chunk_count
                for i, chunk_file in enumerate(file_path):
                    rc = rows_per_chunk + (remainder if i == chunk_count - 1 else 0)
                    self._add_manifest_entry(manifest, table_name, chunk_file, rc)
                file_count += chunk_count
            else:
                self._add_manifest_entry(manifest, table_name, file_path, expected_rows)
                file_count += 1

        require_manifest_files(file_count, label=self._display_name, output_dir=self.output_dir)
        manifest.write()
        self.log_verbose(f"Wrote manifest with {len(table_paths)} tables")

    def _new_staging_manifest(self, source: dict[str, Any]) -> DataGenerationManifest:
        native = resolve_bound_backend(self.tpch_generator).is_native
        if native and source.get("benchmark") != self.get_data_source_benchmark():
            raise RuntimeError("Native staging requires a current TPC-H source manifest")
        source_backend, source_backend_version = (
            (source.get("generator_backend"), source.get("generator_backend_version"))
            if native
            else read_source_generator(self.source_dir)
        )
        metadata = (
            {"source_provenance": self._source_provenance(source), **(recorded_output_stamp(source) or {})}
            if native
            else {}
        )
        metadata.update({field: source[field] for field in PARQUET_SOURCE_FIELDS if field in source})
        if layout := source.get("data_organization"):
            metadata["data_organization"] = layout
            if layout_requested(layout):
                metadata["data_generation_identity_hash"] = source["data_generation_identity_hash"]
            if identity := source.get("parquet_data_generation_identity_hash"):
                metadata["parquet_data_generation_identity_hash"] = identity
        return DataGenerationManifest(
            output_dir=self.output_dir,
            benchmark=self._benchmark_name,
            scale_factor=self.scale_factor,
            compression=resolve_compression_metadata(self.tpch_generator),
            parallel=self.parallel,
            seed=getattr(self.tpch_generator, "seed", None),
            generator_backend=source_backend,
            generator_backend_version=source_backend_version,
            extra_metadata=metadata,
            formats=list(source["formats"]) if "formats" in source else None,
            parquet_writer=source.get("parquet_writer"),
            parquet_row_group_size=source.get("parquet_row_group_size"),
        )

    def _copy_source_entries(
        self,
        manifest: DataGenerationManifest,
        table_name: str,
        source: dict[str, Any],
        source_entries: list[dict[str, Any]],
    ) -> None:
        table_formats = source["tables"][table_name]
        source_format = (
            next((key for key, entries in table_formats.get("formats", {}).items() if entries is source_entries), "tbl")
            if isinstance(table_formats, dict)
            else "tbl"
        )
        for entry in source_entries:
            path = self.source_dir / entry["path"]
            if is_cloud_path(self.output_dir):
                manifest.add_entry(
                    table_name,
                    path,
                    row_count=entry["row_count"],
                    size_bytes=entry["size_bytes"],
                    format=source_format,
                    metadata=entry.get("metadata"),
                )
            else:
                manifest.extend(
                    table_name,
                    [
                        ManifestTableEntry(
                            path=Path(os.path.relpath(path, self.output_dir)).as_posix(),
                            size_bytes=entry["size_bytes"],
                            row_count=entry["row_count"],
                            format=source_format,
                            metadata=entry.get("metadata"),
                            is_directory=entry.get("is_directory"),
                        )
                    ],
                    format=source_format,
                )

    def _add_manifest_entry(
        self, manifest: DataGenerationManifest, table_name: str, file_path: PathLike, row_count: int
    ) -> None:
        parquet = getattr(self, "_staging_parquet_metadata", {}).get(table_name)
        output_format = {"format": "parquet", "metadata": parquet} if parquet else {}
        if is_cloud_path(self.output_dir) or self.source_dir == self.output_dir:
            manifest.add_entry(table_name, file_path, row_count=row_count, **output_format)
            return
        resolved = Path(file_path).resolve()
        if resolved.is_relative_to(Path(self.output_dir).resolve()):
            manifest.add_entry(table_name, file_path, row_count=row_count, **output_format)
            return
        relative = Path(os.path.relpath(resolved, Path(self.output_dir).resolve())).as_posix()
        manifest.extend(
            table_name,
            [ManifestTableEntry(path=relative, size_bytes=resolved.stat().st_size, row_count=row_count, format="tbl")],
        )

    def _get_tpch_row_count(self, table_name: str) -> int:
        base_row_counts = {
            "region": 5,
            "nation": 25,
            "supplier": 10_000,
            "customer": 150_000,
            "part": 200_000,
            "partsupp": 800_000,
            "orders": 1_500_000,
            "lineitem": 6_001_215,
        }

        base = base_row_counts.get(table_name.lower(), 0)
        if table_name.lower() in {"nation", "region"}:
            return base
        return max(0, int(round(base * float(self.scale_factor))))

    def _acquire_bulk_load_lock(self, timeout: int = 300) -> bool:
        self.files_dir.mkdir(parents=True, exist_ok=True)

        lock_file = self.files_dir / ".bulk_load_generation.lock"
        start_time = mono_time()

        while elapsed_seconds(start_time) < timeout:
            try:
                fd = os.open(lock_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, f"pid:{os.getpid()}\n".encode())
                os.close(fd)
                self._lock_file = lock_file
                return True
            except FileExistsError:
                time.sleep(0.5)

        if lock_file.exists():
            try:
                with open(lock_file, encoding="utf-8") as f:
                    lock_content = f.read().strip()

                lock_pid = None
                if lock_content.startswith("pid:"):
                    try:
                        lock_pid = int(lock_content.split(":")[1])
                    except (IndexError, ValueError):
                        pass

                is_stale = False
                if lock_pid is not None and not self._is_process_running(lock_pid):
                    self.log_verbose(f"Lock held by dead process (PID {lock_pid}) - removing")
                    is_stale = True
                else:
                    age = time.time() - lock_file.stat().st_mtime
                    if age > 300:
                        self.log_verbose(f"Removing stale lock file (age: {age:.0f}s, PID: {lock_pid})")
                        is_stale = True

                if is_stale:
                    lock_file.unlink()
                    return self._acquire_bulk_load_lock(timeout=30)

            except Exception as e:
                self.log_verbose(f"Error checking stale lock: {e}")

        return False

    def _is_process_running(self, pid: int) -> bool:
        import sys

        try:
            if sys.platform == "win32":
                import ctypes

                PROCESS_QUERY_INFORMATION = 0x0400
                handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_INFORMATION, False, pid)
                if handle:
                    ctypes.windll.kernel32.CloseHandle(handle)
                    return True
                return False
            else:
                os.kill(pid, 0)
                return True
        except (OSError, AttributeError):
            return False

    def _release_bulk_load_lock(self) -> None:
        if hasattr(self, "_lock_file") and self._lock_file.exists():
            try:
                self._lock_file.unlink()
            except Exception as e:
                self.log_verbose(f"Warning: Failed to release lock: {e}")

    def _read_bulk_load_metadata(self, name: str = _BULK_METADATA) -> dict[str, Any]:
        path = self.files_dir / name
        if path.is_symlink() or not path.is_file():
            return {}
        try:
            metadata = json.loads(path.read_bytes())
        except (OSError, ValueError):
            return {}
        if (
            not isinstance(metadata, dict)
            or metadata.get("format_version") not in (1, _BULK_FORMAT_VERSION)
            or not isinstance(metadata.get("files"), dict)
            or metadata["files"].keys() != _BULK_FILENAMES
        ):
            return {}
        return metadata

    def _matches_bulk_file(self, name: str, entry: Any) -> bool:
        if not isinstance(entry, dict):
            return False
        try:
            return matches_digest(self.files_dir / name, entry.get("size_bytes"), entry.get("sha256"))
        except OSError:
            return False

    def _owned_bulk_load_files(self, metadata: dict[str, Any], pending: dict[str, Any]) -> dict[str, Any]:
        owned = {}
        complete = metadata.get("files", {})
        incoming = pending.get("files", {})
        previous = pending.get("previous")
        prior = previous if isinstance(previous, dict) and incoming != complete else {}
        record = self.files_dir / REPLACED_FILES_FILENAME
        if record.is_symlink():
            raise ValueError(f"Refusing to replace {record}")
        if record.exists():
            journal = json.loads(record.read_bytes())
            if not (incoming or complete) or not isinstance(journal, dict) or not journal:
                raise ValueError(f"Refusing to replace {record}")
            for table, files in journal.items():
                if not isinstance(files, list) or not files:
                    raise ValueError(f"Refusing to replace {record}")
                for name in files:
                    if not isinstance(name, str) or name not in _BULK_FILENAMES or table != name.split(".", 1)[0]:
                        raise ValueError(f"Refusing to replace {record}")
        published = owned_table_paths(self.files_dir, None) if incoming and incoming != complete else {}
        moved = {name for names in published.values() for name in names}
        for name in _BULK_FILENAMES:
            staged_entry = incoming.get(name) if name in prior or name in moved else None
            entries = (complete.get(name), prior.get(name), staged_entry)
            if entry := next((entry for entry in entries if self._matches_bulk_file(name, entry)), None):
                owned[name] = entry
        return owned

    def ensure_bulk_load_files(self, *, force: bool = False) -> None:
        try:
            if not force and self.check_bulk_load_files_exist():
                return
            if not self._acquire_bulk_load_lock():
                self.logger.warning("Bulk load files unavailable: generation lock timed out")
                return
            try:
                if force or not self.check_bulk_load_files_exist():
                    self.generate_bulk_load_files()
            finally:
                self._release_bulk_load_lock()
        except (
            ValueError,
            OSError,
            RuntimeError,
            ArithmeticError,
            csv.Error,
            ImportError,
            EOFError,
            zlib.error,
            lzma.LZMAError,
            zstd.ZstdError,
        ) as exc:
            self.logger.warning("Bulk load files unavailable: %s", exc)

    def _orders_input(self) -> tuple[tuple[str, list[Path]], str]:
        root = Path(str(self.source_dir)).resolve()
        resolved = resolve_table_source_with_entries(root, "orders", expected_scale=self.scale_factor)
        if resolved is None:
            raise ValueError("No TPC-H orders data files found for bulk generation")
        fmt, paths, entries = resolved
        members = (
            [member for path in paths for member, _ in live_table_files(path, fmt, require_local_scan=True)]
            if fmt in {"delta", "iceberg"}
            else paths
        )
        expected = {}
        for path, entry in zip(paths, entries, strict=False):
            if recorded := recorded_sha256(entry):
                expected[path] = recorded
            elif "size_bytes" in entry:
                size = entry["size_bytes"]
                if type(size) is not int or size != compute_entry_size(path):
                    raise ValueError(f"Orders source size changed since generation: {path}")
        trees = {path: _tree_files(path) for path in expected} if fmt in {"delta", "iceberg"} else {}
        self._fingerprint_orders(root, fmt, members, trees)
        digests = self._orders_member_digests
        for path, recorded in expected.items():
            actual = (
                _tree_digest(path, {member: digests[member] for member in trees[path]})
                if path in trees
                else digests[path]
            )
            if actual != recorded:
                raise ValueError(f"Orders source changed since generation: {path}")
        return (fmt, paths), self._orders_digest

    def _fingerprint_orders(self, root: Path, fmt: str, members: list[Path], trees: dict[Path, list[Path]]) -> None:
        hash_paths = dict.fromkeys(members)
        for tree in trees.values():
            hash_paths.update(dict.fromkeys(tree))
        stamp = []
        for path in hash_paths:
            if path.is_symlink() or not path.resolve().is_relative_to(root):
                raise ValueError(f"Untrusted orders source: {path}")
            info = path.stat()
            stamp.append((path, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
        signature = (fmt, tuple(members), *stamp)
        if signature != self._orders_stamp:
            digests = {path: file_sha256(path) for path in hash_paths}
            digest = hashlib.sha256(fmt.encode())
            for path in members:
                digest.update(path.relative_to(root).as_posix().encode())
                digest.update(b"\0")
                digest.update(digests[path].encode())
            self._orders_digest = digest.hexdigest()
            self._orders_member_digests = digests
            self._orders_stamp = signature

    def _reusable_bulk_file_records(self) -> dict[str, Any]:
        if generation_in_progress(self.output_dir) or generation_in_progress(self.source_dir):
            return {}
        if self.files_dir.is_symlink():
            return {}
        metadata = self._read_bulk_load_metadata()
        if metadata.get("format_version") != _BULK_FORMAT_VERSION or metadata.get("scale_factor") != self.scale_factor:
            return {}
        available = self._get_tpch_row_count("orders")
        for name, required in _BULK_REQUIRED_ROWS.items():
            entry = metadata["files"][name]
            if not isinstance(entry, dict) or entry.get("row_count") != min(required, available):
                return {}
        try:
            _, source = self._orders_input()
        except (ValueError, OSError, ImportError, RuntimeError):
            return {}
        if metadata.get("orders_sha256") != source:
            return {}
        pending_path = self.files_dir / _BULK_PENDING
        if pending_path.exists() or pending_path.is_symlink():
            if self._read_bulk_load_metadata(_BULK_PENDING).get("files") != metadata["files"]:
                return {}
        return metadata["files"]

    def check_bulk_load_files_exist(self) -> bool:
        records = self._reusable_bulk_file_records()
        return bool(records) and all(self._matches_bulk_file(name, entry) for name, entry in records.items())

    def unverified_bulk_load_dependencies(self, dependencies: list[str]) -> list[str]:
        records = self._reusable_bulk_file_records()
        if not records:
            return dependencies
        unverified = []
        for dependency in dependencies:
            if "*" in dependency:
                names = [path.relative_to(self.files_dir).as_posix() for path in self.files_dir.glob(dependency)]
            else:
                names = [dependency]
            if not names or not all(
                (name not in _BULK_REQUIRED_ROWS or records[name]["row_count"] == _BULK_REQUIRED_ROWS[name])
                and self._matches_bulk_file(name, records.get(name))
                for name in names
            ):
                unverified.append(dependency)
        return unverified

    def generate_bulk_load_files(self) -> dict[str, Path]:

        resolved, source = self._orders_input()

        destination = self.files_dir
        refuse_unlisted_files(destination.parent, (destination.name,), {destination.name})
        destination.mkdir(parents=True, exist_ok=True)
        metadata = self._read_bulk_load_metadata()
        pending = self._read_bulk_load_metadata(_BULK_PENDING)
        owned = self._owned_bulk_load_files(metadata, pending)
        receipts = {name for name, record in ((_BULK_METADATA, metadata), (_BULK_PENDING, pending)) if record}
        expected = (*sorted(_BULK_FILENAMES), _BULK_PENDING)

        def verify_before_publish(moves: Mapping[str, Path]) -> None:
            refuse_unlisted_files(destination.parent, (destination.name,), {destination.name})
            current = self._read_bulk_load_metadata()
            current_pending = self._read_bulk_load_metadata(_BULK_PENDING)
            verified = {}
            current_receipts = set()
            if current == metadata and current_pending == pending:
                verified = self._owned_bulk_load_files(current, current_pending)
                current_receipts = receipts
            refuse_unlisted_files(destination, (*expected, _BULK_METADATA), verified.keys() | current_receipts)
            next_metadata = json.loads(moves[_BULK_METADATA].read_bytes())
            publish_json(destination / _BULK_PENDING, {**next_metadata, "previous": verified})

        with publishing_files(
            destination,
            {"bulk": owned.keys() | receipts},
            expected,
            companions={_BULK_METADATA},
            before_publish=verify_before_publish,
        ) as work:
            staged = copy(self)
            staged.files_dir = work
            generated_files = staged._materialize_bulk_load_files(resolved)
            if self._orders_input()[1] != source:
                raise ValueError("Orders source changed during bulk generation")
            staged._write_bulk_load_metadata(generated_files, source)

        return {key: destination / path.name for key, path in generated_files.items()}

    def _materialize_bulk_load_files(self, resolved: tuple[str, list[Path]]) -> dict[str, Path]:
        import pyarrow.parquet as pq

        generated_files: dict[str, Path] = {}
        fmt, paths = resolved
        if fmt == "tbl":
            self.log_verbose(f"Reading source data from {len(paths)} file(s)")
            rows = self._read_tbl_files("orders.tbl*", limit=1_000_000, files=paths)
        else:
            self.log_verbose(f"Reading source data from {fmt} ({paths[0].name})")
            rows = self._read_arrow_source_rows("orders", fmt, paths, limit=1_000_000)

        width = len(self._ORDERS_HEADER)
        if not rows or any(len(row) != width for row in rows):
            raise ValueError(f"Bulk generation requires nonempty orders data with {width} columns")

        expected = min(self._get_tpch_row_count("orders"), _BULK_LOAD_SIZES[-1][1])
        if len(rows) != expected:
            raise ValueError(f"Bulk generation requires {expected} orders at this scale, found {len(rows)}")

        for size_name, row_count, size_suffix in _BULK_LOAD_SIZES:
            subset = rows[:row_count]
            csv_file = self._write_csv(f"csv_{size_name}_{size_suffix}.csv", subset)
            generated_files[f"csv_{size_name}_uncompressed"] = csv_file

            gz_file = self._compress_file(csv_file, "gzip")
            generated_files[f"csv_{size_name}_gzip"] = gz_file

            zst_file = self._compress_file(csv_file, "zstd")
            generated_files[f"csv_{size_name}_zstd"] = zst_file

            bz2_file = self._compress_file(csv_file, "bzip2")
            generated_files[f"csv_{size_name}_bzip2"] = bz2_file

        for size_name, row_count, size_suffix in _BULK_LOAD_SIZES:
            pa_table = self._rows_to_pyarrow_table(rows[:row_count])
            for codec, compression in _BULK_PARQUET_CODECS.items():
                path = self.files_dir / _bulk_parquet_filename(size_name, size_suffix, codec)
                pq.write_table(pa_table, path, compression=compression)
                generated_files[f"parquet_{size_name}_{codec}"] = path
                self.log_verbose(f"Generated {path}")

        generated_files.update(self._generate_special_test_files(rows))
        return generated_files

    def _write_bulk_load_metadata(self, generated_files: dict[str, Path], source: str) -> None:
        files = {
            path.name: {"size_bytes": path.stat().st_size, "sha256": file_sha256(path)}
            for path in generated_files.values()
        }
        if files.keys() != _BULK_FILENAMES:
            raise ValueError("Bulk load generation did not produce every expected file")
        available = self._get_tpch_row_count("orders")
        for name, requested in _BULK_REQUIRED_ROWS.items():
            files[name]["row_count"] = min(available, requested)
        metadata = {
            "format_version": _BULK_FORMAT_VERSION,
            "scale_factor": self.scale_factor,
            "orders_sha256": source,
            "files": files,
        }
        publish_json(self.files_dir / _BULK_METADATA, metadata)

    def _read_tbl_file(self, path: Path, limit: int = 1_000_000) -> list[tuple]:
        rows = []
        with open(path, encoding="utf-8") as f:
            reader = csv.reader(f, delimiter="|")
            for i, row in enumerate(reader):
                if i >= limit:
                    break
                if row and row[-1] == "":
                    row = row[:-1]
                rows.append(tuple(row))
        return rows

    def _read_tbl_files(
        self, file_pattern: str, limit: int = 1_000_000, *, files: list[Path] | None = None
    ) -> list[tuple]:
        paths_to_read = files if files is not None else sorted(self.source_dir.glob(file_pattern))
        rows = []

        for file_path in paths_to_read:
            if len(rows) >= limit:
                break

            with self._open_tbl_binary(file_path) as source, io.TextIOWrapper(source, encoding="utf-8") as stream:
                rows.extend(self._parse_tbl_stream(stream, limit - len(rows)))

        return rows

    def _read_arrow_source_rows(
        self, source_table: str, fmt: str, paths: list[Path], limit: int = 1_000_000
    ) -> list[tuple]:
        rows: list[tuple] = []
        with self._ordered_arrow_source_batches(source_table, fmt, paths, limit) as batches:
            for batch in batches:
                columns = [column.to_pylist() for column in batch.columns]
                row_count = min(batch.num_rows, limit - len(rows))
                for row_idx in range(row_count):
                    rows.append(tuple("" if col[row_idx] is None else str(col[row_idx]) for col in columns))
                if len(rows) >= limit:
                    break
        return rows

    def _parse_tbl_stream(self, stream, limit: int) -> list[tuple]:
        rows = []
        reader = csv.reader(stream, delimiter="|")
        for i, row in enumerate(reader):
            if i >= limit:
                break
            if row and row[-1] == "":
                row = row[:-1]
            rows.append(tuple(row))
        return rows

    def _validate_filename(self, filename: str) -> str:
        if not filename or not filename.strip():
            raise ValueError("Filename cannot be empty")

        if "\x00" in filename:
            raise ValueError(f"Filename contains null byte: {filename!r}")

        basename = os.path.basename(filename)

        if not basename or basename in (".", ".."):
            raise ValueError(f"Invalid filename: {filename}")

        import re

        if not re.match(r"^[a-zA-Z0-9._-]+$", basename):
            raise ValueError(
                f"Filename contains invalid characters: {basename}. "
                "Only alphanumeric, dots, dashes, and underscores allowed."
            )

        if basename.startswith(".") and basename.count(".") == 1:
            raise ValueError(f"Hidden files not allowed: {basename}")

        return basename

    def _write_csv(self, filename: str, rows: list[tuple]) -> PathLike:
        safe_filename = self._validate_filename(filename)
        output_path = self.files_dir / safe_filename

        with open(output_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(self._ORDERS_HEADER)
            writer.writerows(rows)

        self.log_verbose(f"Generated {output_path} ({len(rows)} rows)")
        return output_path

    def _compress_file(self, source_path: Path, compression: str) -> Path:
        if compression == "gzip":
            output_path = source_path.with_suffix(source_path.suffix + ".gz")
            with open(source_path, "rb") as f_in, gzip.open(output_path, "wb") as f_out:
                f_out.writelines(f_in)
        elif compression == "zstd":
            output_path = source_path.with_suffix(source_path.suffix + ".zst")
            with open(source_path, "rb") as f_in, open(output_path, "wb") as f_out:
                zstd.ZstdCompressor().copy_stream(f_in, f_out)
        elif compression == "bzip2":
            output_path = source_path.with_suffix(source_path.suffix + ".bz2")
            with open(source_path, "rb") as f_in, bz2.open(output_path, "wb") as f_out:
                f_out.writelines(f_in)
        else:
            raise ValueError(f"Unsupported compression: {compression}")

        self.log_verbose(f"Compressed {source_path} to {output_path}")
        return output_path

    def _rows_to_pyarrow_table(self, rows: list[tuple]) -> pa.Table:
        import pyarrow as pa

        price_type = pa.decimal128(*_ORDER_PRICE_PRECISION_SCALE)
        schema = pa.schema(
            [
                ("o_orderkey", pa.int64()),
                ("o_custkey", pa.int64()),
                ("o_orderstatus", pa.string()),
                ("o_totalprice", price_type),
                ("o_orderdate", pa.string()),
                ("o_orderpriority", pa.string()),
                ("o_clerk", pa.string()),
                ("o_shippriority", pa.int64()),
                ("o_comment", pa.string()),
            ]
        )

        columns = list(zip(*rows))
        arrays = [
            pa.array([int(v) for v in columns[0]]),
            pa.array([int(v) for v in columns[1]]),
            pa.array(columns[2]),
            pa.array([Decimal(v) for v in columns[3]], type=price_type),
            pa.array(columns[4]),
            pa.array(columns[5]),
            pa.array(columns[6]),
            pa.array([int(v) for v in columns[7]]),
            pa.array(columns[8]),
        ]

        return pa.Table.from_arrays(arrays, schema=schema)

    _ORDERS_HEADER = [
        "o_orderkey",
        "o_custkey",
        "o_orderstatus",
        "o_totalprice",
        "o_orderdate",
        "o_orderpriority",
        "o_clerk",
        "o_shippriority",
        "o_comment",
    ]

    def _generate_special_test_files(self, rows: list[tuple]) -> dict[str, Path]:
        special_files: dict[str, Path] = {}

        special_files.update(self._generate_error_and_null_files(rows))
        special_files.update(self._generate_format_variant_files(rows))
        special_files.update(self._generate_parallel_load_files(rows))

        return special_files

    def _generate_error_and_null_files(self, rows: list[tuple]) -> dict[str, Path]:
        header = self._ORDERS_HEADER
        result: dict[str, Path] = {}

        error_file = self.files_dir / "csv_with_errors.csv"
        with open(error_file, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(header)
            good_rows_count = min(100, len(rows))
            for row in rows[:good_rows_count]:
                writer.writerow(row)
            if len(rows) > 100:
                writer.writerow([rows[100][0], rows[100][1]])
            if len(rows) > 101:
                writer.writerow([rows[101][0], "INVALID_NUMBER", rows[101][2]])
            if len(rows) > 102:
                for row in rows[102 : min(200, len(rows))]:
                    writer.writerow(row)
        result["csv_with_errors"] = error_file
        self.log_verbose(f"Generated {error_file}")

        null_file = self.files_dir / "csv_with_nulls.csv"
        with open(null_file, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(header)
            for i, row in enumerate(rows[:1000]):
                row_list = list(row)
                if i % 10 == 0:
                    row_list[8] = ""
                if i % 20 == 0:
                    row_list[6] = ""
                writer.writerow(row_list)
        result["csv_with_nulls"] = null_file
        self.log_verbose(f"Generated {null_file}")

        upsert_file = self.files_dir / "csv_upsert_data.csv"
        with open(upsert_file, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(header)
            multiplier = Decimal("1.5")
            arithmetic = Context(prec=_ORDER_PRICE_PRECISION_SCALE[0] + 2)
            for row in rows[:50]:
                row_list = list(row)
                row_list[3] = format(arithmetic.multiply(Decimal(row_list[3]), multiplier), "f")
                writer.writerow(row_list)
        result["csv_upsert_data"] = upsert_file
        self.log_verbose(f"Generated {upsert_file}")

        return result

    def _generate_format_variant_files(self, rows: list[tuple]) -> dict[str, Path]:
        header = self._ORDERS_HEADER
        result: dict[str, Path] = {}

        quoted_file = self.files_dir / "csv_quoted_fields.csv"
        with open(quoted_file, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f, quoting=csv.QUOTE_ALL)
            writer.writerow(header)
            for row in rows[:1000]:
                row_list = list(row)
                row_list[8] = 'Comment with "quotes" and, commas'
                writer.writerow(row_list)
        result["csv_quoted_fields"] = quoted_file
        self.log_verbose(f"Generated {quoted_file}")

        psv_file = self.files_dir / "csv_custom_delim.psv"
        with open(psv_file, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f, delimiter="|")
            writer.writerow(header)
            for row in rows[:1000]:
                writer.writerow(row)
        result["csv_custom_delim"] = psv_file
        self.log_verbose(f"Generated {psv_file}")

        custom_dates_file = self.files_dir / "csv_custom_dates.csv"
        with open(custom_dates_file, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(header)
            for row in rows[:1000]:
                row_list = list(row)
                if row_list[4]:
                    row_list[4] = row_list[4].replace("-", "/")
                writer.writerow(row_list)
        result["csv_custom_dates"] = custom_dates_file
        self.log_verbose(f"Generated {custom_dates_file}")

        utf8_file = self.files_dir / "csv_utf8_encoded.csv"
        with open(utf8_file, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(header)
            for row in rows[:1000]:
                row_list = list(row)
                row_list[8] = "Comment with UTF-8: café, naïve, 日本語"
                writer.writerow(row_list)
        result["csv_utf8_encoded"] = utf8_file
        self.log_verbose(f"Generated {utf8_file}")

        return result

    def _generate_parallel_load_files(self, rows: list[tuple]) -> dict[str, Path]:
        count = _PARALLEL_ROWS_PER_PART
        return {
            Path(name).stem: self._write_csv(name, rows[index * count : (index + 1) * count])
            for index, name in enumerate(_BULK_PARALLEL_PARTS)
        }

    def get_data_source_benchmark(self) -> str:
        return "tpch"
