from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import mkdtemp
from types import ModuleType
from typing import TYPE_CHECKING, Any

from benchbox.utils.datagen_backend import (
    NATIVE_BACKEND_NAME,
    BoundDatagenBackend,
    DatagenBackendError,
    get_default_datagen_backend,
    manifest_backend_name,
    require_native_organization_support,
    resolve_bound_backend,
    resolve_installed_package_version,
    validate_native_scale,
)
from benchbox.utils.datagen_contract import new_output_stamp
from benchbox.utils.datagen_manifest import (
    MANIFEST_FILENAME,
    DataGenerationManifest,
    compute_entry_size,
    get_table_files,
    require_manifest_files,
    resolve_compression_metadata,
)
from benchbox.utils.datagen_version import compute_datagen_identity_hash
from benchbox.utils.file_format import COMPRESSION_EXTENSIONS, strip_compression_suffix
from benchbox.utils.part_publication import require_writable_dataset

if TYPE_CHECKING:
    pass

DELIMITED_EXTENSIONS: dict[str, str] = {
    "tpch": ".tbl",
    "tpcds": ".dat",
    "ssb": ".tbl",
    "tpch_skew": ".tbl",
    "h2odb": ".tbl",
    "vector_search": ".csv",
    "coffeeshop": ".csv",
    "clickbench": ".csv",
    "joinorder_synthetic": ".csv",
    "amplab": ".tbl",
    "tsbs_devops": ".csv",
    "nyctaxi": ".csv",
    "flightdata": ".csv",
}

OBT_TABLE = "tpcds_sales_returns_obt"

PARQUET_WRITER_METADATA_KEY = b"benchbox.parquet_writer"
PARQUET_LAYOUT_HASH_KEY = b"benchbox.layout_hash"
NATIVE_ORGANIZATION_VERSION = 3
PARQUET_ROW_GROUP_ROWS = 122_880


@dataclass(frozen=True)
class PartRequest:
    count: int
    selected: Sequence[int]


@dataclass(frozen=True)
class NativeTableFile:
    path: Path
    rows: int
    size_bytes: int
    segments: tuple[NativeTableFile, ...] = ()
    layout_hash: str | None = None

    @property
    def parts(self) -> tuple[NativeTableFile, ...]:
        return self.segments or (self,)

    @property
    def part_paths(self) -> Path | list[Path]:
        return [part.path for part in self.segments] if self.segments else self.path


@dataclass(frozen=True)
class NativeLibraryRequest:
    benchmark: str
    scale_factor: float
    options: Mapping[str, bool | float | int | str] | None = None
    seed: int | None = None


@dataclass(frozen=True)
class NativeGeneration:
    version: str
    files: dict[str, NativeTableFile]
    output_stamp: dict[str, Any] = field(default_factory=dict)
    part_files: dict[str, tuple[tuple[int, NativeTableFile], ...]] = field(default_factory=dict)


def load_benchbox_datagen() -> ModuleType:
    try:
        import benchbox_datagen
    except ImportError as exc:
        raise DatagenBackendError(
            "--datagen-backend native requires the benchbox-datagen package and a wheel for this platform "
            f"({exc}). Reinstall benchbox so that benchbox-datagen is installed, "
            "or pass --datagen-backend legacy."
        ) from exc
    return benchbox_datagen


def write_native_tables(
    benchmark: str,
    scale_factor: float,
    output_dir: Path,
    *,
    table_format: str = "tbl",
    compression: str | Mapping[str, Any] | None = None,
    threads: int | None = None,
    options: Mapping[str, bool | float | int | str] | None = None,
    seed: int | None = None,
    tables: Sequence[str] | None = None,
    parts: int | PartRequest = 1,
    layout: Mapping[str, Any] | None = None,
) -> NativeGeneration:
    benchmark_key = benchmark.strip().lower()
    validate_native_scale(benchmark_key, scale_factor)
    require_writable_dataset(output_dir)
    module = load_benchbox_datagen()
    output_stamp = new_output_stamp(benchmark_key, float(scale_factor))
    library_options: dict[str, Any] = {"options": dict(options)} if options else {}
    if seed is not None:
        library_options["seed"] = seed
    if tables is not None:
        library_options["tables"] = list(tables)
    if layout:
        library_options["layout"] = dict(layout)
    selected_parts = tuple(sorted(set(parts.selected))) if isinstance(parts, PartRequest) else None
    parts = parts.count if isinstance(parts, PartRequest) else parts
    if selected_parts is not None and layout:
        raise DatagenBackendError("Organized layout cannot be combined with part selection.")
    if selected_parts is not None and table_format != "tbl":
        raise DatagenBackendError(f"Part selection requires the delimited format, not {table_format!r}")
    output_dir.mkdir(parents=True, exist_ok=True)
    stats = module.write_tables(
        benchmark_key,
        float(scale_factor),
        output_dir,
        format=table_format,
        compression=compression,
        threads=threads,
        **({"parts": parts} if (table_format == "tbl" or layout) and parts > 1 else {}),
        **({"part": list(selected_parts)} if selected_parts is not None else {}),
        **library_options,
    )
    extension = DELIMITED_EXTENSIONS[benchmark_key] if table_format == "tbl" else None
    grouped: dict[str, list[tuple[int, NativeTableFile]]] = {}
    for stat in stats:
        path = Path(stat.path)
        shard = 0
        if extension is not None:
            path, shard = _rename_delimited_part(path, extension)
        elif path.suffix[1:].isdigit():
            shard = int(path.suffix[1:])
        grouped.setdefault(stat.table, []).append(
            (shard, NativeTableFile(path, stat.rows, stat.bytes, layout_hash=getattr(stat, "layout_hash", None)))
        )
    if selected_parts is None:
        files = {table: _combine_parts(table, entries) for table, entries in grouped.items()}
        part_files: dict[str, tuple[tuple[int, NativeTableFile], ...]] = {}
    else:
        part_files = {table: tuple(sorted(entries, key=lambda entry: entry[0])) for table, entries in grouped.items()}
        files = {table: _combine_selected_parts(entries) for table, entries in part_files.items()}
    if extension is not None:
        for table, file in files.items():
            _remove_stale_table_files(
                output_dir, table, extension, {segment.path for segment in file.parts}, selected_parts
            )
    return NativeGeneration(
        version=str(module.__version__), files=files, output_stamp=output_stamp, part_files=part_files
    )


def _rename_delimited_part(path: Path, extension: str) -> tuple[Path, int]:
    compression = path.suffix if strip_compression_suffix(path) != path else ""
    plain = strip_compression_suffix(path)
    shard = int(plain.suffix[1:]) if plain.suffix[1:].isdigit() else 0
    base = plain.with_suffix("") if shard else plain
    target = base.with_suffix(extension)
    if shard:
        target = target.with_name(f"{target.name}.{shard}")
    target = target.with_name(target.name + compression)
    return (path.replace(target) if target != path else path), shard


def _combine_parts(table: str, entries: list[tuple[int, NativeTableFile]]) -> NativeTableFile:
    if len(entries) == 1 and entries[0][0] == 0:
        return entries[0][1]
    shards = sorted(shard for shard, _ in entries)
    if shards != list(range(1, len(entries) + 1)):
        raise DatagenBackendError(f"benchbox-datagen wrote parts {shards} for {table}; expected 1..{len(entries)}")
    ordered = tuple(file for _, file in sorted(entries, key=lambda entry: entry[0]))
    return NativeTableFile(
        ordered[0].path,
        sum(part.rows for part in ordered),
        sum(part.size_bytes for part in ordered),
        ordered,
        layout_hash=ordered[0].layout_hash,
    )


def _combine_selected_parts(entries: tuple[tuple[int, NativeTableFile], ...]) -> NativeTableFile:
    ordered = tuple(file for _, file in entries)
    return NativeTableFile(
        ordered[0].path,
        sum(segment.rows for segment in ordered),
        sum(segment.size_bytes for segment in ordered),
        ordered,
    )


def _remove_stale_table_files(
    output_dir: Path, table: str, extension: str, keep: set[Path], selected_parts: Collection[int] | None = None
) -> None:
    compression = "|".join(re.escape(ext) for ext in COMPRESSION_EXTENSIONS)
    pattern = re.compile(rf"^{re.escape(table)}{re.escape(extension)}(?:\.(\d+))?(?:{compression})?$")
    for candidate in output_dir.iterdir():
        matched = pattern.match(candidate.name)
        if matched is None or candidate in keep:
            continue
        if selected_parts is None or int(matched.group(1) or 1) in selected_parts:
            candidate.unlink()


@dataclass(frozen=True)
class NativeObtGeneration:
    version: str
    files: list[NativeTableFile]
    manifest: Path
    output_stamp: dict[str, Any] = field(default_factory=dict)


def write_native_obt(
    scale_factor: float,
    output_dir: Path,
    *,
    dimension_mode: str,
    channels: list[str],
    table_format: str,
    threads: int | None = None,
) -> NativeObtGeneration:
    validate_native_scale("tpcds_obt", scale_factor)
    module = load_benchbox_datagen()
    output_stamp = new_output_stamp("tpcds_obt", float(scale_factor))
    output_dir.mkdir(parents=True, exist_ok=True)
    stats = module.write_source_files(
        "tpcds_obt",
        float(scale_factor),
        output_dir,
        threads,
        {"dimension_mode": dimension_mode, "channels": channels, "format": table_format},
    )
    manifest_path = next(Path(stat.path) for stat in stats if stat.table == f"{OBT_TABLE}_manifest")
    listed = json.loads(manifest_path.read_text(encoding="utf-8"))["output_files"]
    files = [
        NativeTableFile(path=output_dir / entry["file"], rows=int(entry["rows"]), size_bytes=int(entry["bytes"]))
        for entry in listed
    ]
    return NativeObtGeneration(
        version=str(module.__version__), files=files, manifest=manifest_path, output_stamp=output_stamp
    )


def read_parquet_writer(path: Path) -> str:
    import pyarrow.parquet as pq

    value = (pq.read_metadata(path).metadata or {}).get(PARQUET_WRITER_METADATA_KEY)
    if value is None:
        raise DatagenBackendError(f"{path} does not record its Parquet writer ({PARQUET_WRITER_METADATA_KEY.decode()})")
    return value.decode("utf-8")


def build_library_layout(config: Any, tables: Iterable[str]) -> dict[str, dict[str, Any]]:
    if getattr(config, "physical_partitioning", False) and getattr(config, "output_format", "parquet") == "parquet":
        raise ValueError(
            "physical_partitioning is not supported with Parquet output; use output_format 'delta' or 'iceberg', "
            "or leave physical_partitioning=False for sort-prefix ordering"
        )
    layout: dict[str, dict[str, Any]] = {}
    for table in tables:
        sort_cols = config.get_sort_columns_for_table(table)
        partition_cols = config.get_partition_columns_for_table(table)
        cluster_cols = config.get_cluster_columns_for_table(table)
        if not (sort_cols or partition_cols or cluster_cols):
            continue
        if sort_cols and cluster_cols:
            raise ValueError(f"Table '{table}' cannot specify both sort and clustering")
        entry: dict[str, Any] = {}
        effective_sort: list[dict[str, str]] = []
        seen_sort: set[str] = set()
        if partition_cols and not cluster_cols:
            for col_name in partition_cols:
                if col_name not in seen_sort:
                    effective_sort.append({"column": col_name, "direction": "asc", "nulls": "last"})
                    seen_sort.add(col_name)
        for col in sort_cols:
            if col.name not in seen_sort:
                effective_sort.append({"column": col.name, "direction": col.order.value, "nulls": "last"})
                seen_sort.add(col.name)
        if effective_sort:
            entry["sort"] = effective_sort
        if cluster_cols:
            if partition_cols:
                entry["partition_by"] = list(partition_cols)
            method = config.get_clustering_method_for_table(table)
            entry["clustering"] = {
                "method": "zorder" if method == "z_order" else "hilbert",
                "columns": list(cluster_cols),
            }
        entry["parquet"] = {"row_group_rows": config.row_group_size}
        layout[table] = entry
    return layout


def _cast_coffeeshop_order_time_parquet(path: Path, compression: str, row_group_size: int) -> int:
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.parquet as pq

    parquet_file = pq.ParquetFile(path)
    source_schema = parquet_file.schema_arrow
    if "order_time" not in source_schema.names:
        return path.stat().st_size
    time_idx = source_schema.get_field_index("order_time")
    if pa.types.is_time(source_schema.field(time_idx).type):
        return path.stat().st_size
    fields = [
        pa.field(field.name, pa.time32("ms"), nullable=field.nullable, metadata=field.metadata)
        if idx == time_idx
        else field
        for idx, field in enumerate(source_schema)
    ]
    preserved_meta = {k: v for k, v in (parquet_file.metadata.metadata or {}).items() if k != b"ARROW:schema"}
    base_writer = preserved_meta.get(PARQUET_WRITER_METADATA_KEY, b"benchbox-datagen-0").decode("utf-8")
    preserved_meta[PARQUET_WRITER_METADATA_KEY] = f"{base_writer}+pyarrow-time32".encode()
    target_schema = pa.schema(fields, metadata=preserved_meta)
    compression_map = {"snappy": "SNAPPY", "gzip": "GZIP", "zstd": "ZSTD", "none": None}
    codec = compression_map.get(compression)
    tmp_path = path.with_name(f".{path.stem}.typed.parquet")
    try:
        with pq.ParquetWriter(
            tmp_path, target_schema, compression=codec, use_dictionary=True, write_statistics=True
        ) as writer:
            for rg_idx in range(parquet_file.num_row_groups):
                batch_table = parquet_file.read_row_group(rg_idx)
                cast_col = pc.cast(
                    pc.strptime(batch_table.column(time_idx), format="%H:%M:%S", unit="ms"),
                    pa.time32("ms"),
                )
                typed_table = batch_table.set_column(time_idx, target_schema.field(time_idx), cast_col)
                writer.write_table(typed_table, row_group_size=row_group_size)
            if parquet_file.num_row_groups == 0:
                writer.write_table(target_schema.empty_table())
        tmp_path.replace(path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return path.stat().st_size


def _open_table_commit_digest(output_format: str, table_dir: Path) -> str | None:
    if output_format == "delta":
        log_dir = table_dir / "_delta_log"
        if not log_dir.is_dir():
            return None
        commit_files = sorted(path for path in log_dir.glob("*.json") if path.is_file())
        if not commit_files:
            return None
        digest = hashlib.sha256()
        for commit_file in commit_files:
            digest.update(commit_file.name.encode("utf-8"))
            digest.update(b"\0")
            digest.update(commit_file.read_bytes())
            digest.update(b"\0")
        return digest.hexdigest()
    if output_format == "iceberg":
        from benchbox.utils.iceberg_layout import resolve_iceberg_metadata_file

        metadata_file = resolve_iceberg_metadata_file(table_dir)
        if metadata_file is None or not metadata_file.is_file():
            return None
        return hashlib.sha256(metadata_file.read_bytes()).hexdigest()
    return None


_DEFAULT_OPEN_TABLE_MEMORY_LIMIT = 2 * 1024 * 1024 * 1024


def _resolve_open_table_memory_limit() -> int:
    raw = os.getenv("BENCHBOX_DATA_ORG_MAX_IN_MEMORY_BYTES")
    if raw is None or not raw.strip():
        return _DEFAULT_OPEN_TABLE_MEMORY_LIMIT
    try:
        limit = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"BENCHBOX_DATA_ORG_MAX_IN_MEMORY_BYTES must be a positive integer, got {raw!r}") from exc
    if limit <= 0:
        raise ValueError(f"BENCHBOX_DATA_ORG_MAX_IN_MEMORY_BYTES must be a positive integer, got {raw!r}")
    return limit


def _write_open_table_format(table: str, parquet_paths: Sequence[Path], output_dir: Path, config: Any) -> Path:
    import pyarrow as pa
    import pyarrow.parquet as pq

    max_bytes = _resolve_open_table_memory_limit()
    uncompressed_bytes = sum(
        rg.total_byte_size
        for p in parquet_paths
        for rg_i in range(pq.read_metadata(p).num_row_groups)
        for rg in (pq.read_metadata(p).row_group(rg_i),)
    )
    if uncompressed_bytes > max_bytes:
        raise MemoryError(
            f"Table '{table}' ({uncompressed_bytes} uncompressed bytes) exceeds in-memory open table format "
            f"conversion limit ({max_bytes} bytes)"
        )
    arrow_tables = [pq.read_table(p) for p in parquet_paths]
    arrow_table = pa.concat_tables(arrow_tables) if len(arrow_tables) > 1 else arrow_tables[0]
    partition_cols = (
        list(config.get_partition_columns_for_table(table)) if getattr(config, "physical_partitioning", False) else []
    )
    if config.output_format == "delta":
        try:
            from deltalake import write_deltalake
            from deltalake.writer import WriterProperties
        except ImportError as exc:
            raise RuntimeError(
                "Delta output requires the 'deltalake' package. Install with: uv add deltalake --optional table-formats"
            ) from exc
        time_fields = [field.name for field in arrow_table.schema if pa.types.is_time(field.type)]
        if time_fields:
            raise DatagenBackendError(
                f"Delta Lake output does not support typed TIME columns on table '{table}' ({time_fields}); "
                "use Parquet or Iceberg instead."
            )
        output_path = output_dir / table
        output_path.mkdir(parents=True, exist_ok=True)
        compression_map = {"snappy": "SNAPPY", "gzip": "GZIP", "zstd": "ZSTD", "none": "UNCOMPRESSED"}
        writer_properties = WriterProperties(compression=compression_map.get(config.compression, "SNAPPY"))
        write_deltalake(
            str(output_path),
            arrow_table,
            partition_by=partition_cols or None,
            mode="overwrite",
            writer_properties=writer_properties,
            name=table,
            description=f"BenchBox organized data for {table}",
        )
        return output_path
    if config.output_format == "iceberg":
        try:
            from benchbox.utils.format_converters import IcebergConverter
        except ImportError as exc:
            raise RuntimeError(
                "Iceberg output requires conversion support dependencies (pyiceberg). "
                "Install with: uv add pyiceberg --optional table-formats"
            ) from exc
        return IcebergConverter().write_arrow_table(
            arrow_table, table, output_dir, config.compression, partition_cols=partition_cols or None
        )
    raise ValueError(f"Unsupported organized output_format: {config.output_format!r}")


def write_native_organized_tables(
    benchmark: str,
    scale_factor: float,
    output_dir: Path,
    *,
    config: Any | None,
    all_tables: Sequence[str],
    plain_compression: str | Mapping[str, Any] | None = None,
    options: Mapping[str, bool | float | int | str] | None = None,
    seed: int | None = None,
    tables: Sequence[str] | None = None,
    parts: int = 1,
    organization_dir: Path | None = None,
) -> tuple[NativeGeneration, dict[str, Path | list[Path]]]:
    target_tables = list(tables) if tables is not None else list(all_tables)
    library_layout = build_library_layout(config, target_tables) if config is not None else {}
    if not library_layout:
        generation = write_native_tables(
            benchmark,
            scale_factor,
            output_dir,
            compression=plain_compression,
            options=options,
            seed=seed,
            tables=tables,
            parts=parts,
        )
        return generation, {table: file.part_paths for table, file in generation.files.items()}

    assert config is not None
    organized_tables = [table for table in target_tables if table in library_layout]
    plain_tables = [table for table in target_tables if table not in library_layout]
    combined_files: dict[str, NativeTableFile] = {}
    paths: dict[str, Path | list[Path]] = {}
    version = ""
    output_stamp: dict[str, Any] = {}

    if config.output_format == "parquet":
        org_gen = write_native_tables(
            benchmark,
            scale_factor,
            output_dir,
            table_format="parquet",
            compression=config.compression,
            options=options,
            seed=seed,
            tables=organized_tables,
            parts=parts,
            layout=library_layout,
        )
        version = org_gen.version
        output_stamp = org_gen.output_stamp
        for table, table_file in org_gen.files.items():
            if benchmark.strip().lower() == "coffeeshop" and table == "order_lines":
                updated_segments = tuple(
                    NativeTableFile(
                        part.path,
                        part.rows,
                        _cast_coffeeshop_order_time_parquet(part.path, config.compression, config.row_group_size),
                        layout_hash=part.layout_hash,
                    )
                    for part in table_file.parts
                )
                table_file = NativeTableFile(
                    updated_segments[0].path,
                    table_file.rows,
                    sum(seg.size_bytes for seg in updated_segments),
                    updated_segments if len(updated_segments) > 1 else (),
                    layout_hash=table_file.layout_hash,
                )
            combined_files[table] = table_file
            paths[table] = table_file.part_paths
    else:
        import tempfile

        _resolve_open_table_memory_limit()
        target_org_dir = organization_dir or output_dir
        output_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".organized-", dir=output_dir) as scratch:
            org_gen = write_native_tables(
                benchmark,
                scale_factor,
                Path(scratch),
                table_format="parquet",
                compression="snappy",
                options=options,
                seed=seed,
                tables=organized_tables,
                layout=library_layout,
            )
            version = org_gen.version
            output_stamp = org_gen.output_stamp
            for table, table_file in org_gen.files.items():
                if benchmark.strip().lower() == "coffeeshop" and table == "order_lines":
                    for part in table_file.parts:
                        _cast_coffeeshop_order_time_parquet(part.path, "snappy", config.row_group_size)
                written = _write_open_table_format(
                    table, [part.path for part in table_file.parts], target_org_dir, config
                )
                combined_files[table] = NativeTableFile(
                    written, table_file.rows, compute_entry_size(written), layout_hash=table_file.layout_hash
                )
                paths[table] = written

    if plain_tables:
        plain_gen = write_native_tables(
            benchmark,
            scale_factor,
            output_dir,
            table_format="tbl",
            compression=plain_compression,
            options=options,
            seed=seed,
            tables=plain_tables,
            parts=parts,
        )
        if not version:
            version = plain_gen.version
            output_stamp = plain_gen.output_stamp
        for table, table_file in plain_gen.files.items():
            combined_files[table] = table_file
            paths[table] = table_file.part_paths

    ordered_files = {table: combined_files[table] for table in target_tables if table in combined_files}
    ordered_paths = {table: paths[table] for table in target_tables if table in paths}
    return NativeGeneration(version=version, files=ordered_files, output_stamp=output_stamp), ordered_paths


class DatagenBackendBinding:
    datagen_binding: BoundDatagenBackend | None = None

    @property
    def uses_native_datagen(self) -> bool:
        return resolve_bound_backend(self).is_native


class NativeDatagenMixin(DatagenBackendBinding):
    declared_nullability = False
    native_options_in_identity = False

    def native_compression(self) -> dict[str, Any] | None:
        if not self.should_use_compression() or getattr(self, "_data_organization_config", None) is not None:
            return None
        return {"codec": self.compression_type, "level": self.get_compressor().level}

    def native_organization_schemas(self) -> Mapping[str, Mapping[str, Any]] | None:
        return getattr(self, "schemas", None)

    def validate_native_organization(
        self,
        schemas: Mapping[str, Mapping[str, Any]] | None = None,
        tables: Collection[str] | None = None,
    ) -> Any | None:
        config = getattr(self, "_data_organization_config", None)
        if config is None:
            return None
        if schemas is None:
            schemas = self.native_organization_schemas()
        if schemas is None:
            raise DatagenBackendError("No schema available for requested data organization")
        resolved = config.resolved(schemas, tables)
        if tables is None:
            self._data_organization_config = resolved
        return resolved

    def _native_layout(self, tables: Iterable[str], *, config: Any | None = None) -> dict[str, Any] | None:
        config = config if config is not None else getattr(self, "_data_organization_config", None)
        if config is None:
            return None
        layout = {}
        for table in tables:
            sort = config.get_sort_columns_for_table(table)
            partition = config.get_partition_columns_for_table(table)
            cluster = config.get_cluster_columns_for_table(table)
            if sort or partition or cluster:
                layout[table] = {
                    "sort": [column.to_dict() for column in sort],
                    "partition": partition,
                    "cluster": cluster,
                    **({"clustering_method": config.get_clustering_method_for_table(table)} if cluster else {}),
                }
        if not layout:
            return None
        return {
            "version": NATIVE_ORGANIZATION_VERSION,
            **({"declared_nullability": True} if self.declared_nullability else {}),
            "tables": layout,
            "format": config.output_format,
            "compression": config.compression,
            **({"physical_partitioning": True} if getattr(config, "physical_partitioning", False) else {}),
            **({"row_group_size": config.row_group_size} if config.output_format == "parquet" else {}),
        }

    def native_parts(self) -> int:
        return 1

    @staticmethod
    def _local_output_dir(output_dir: Any) -> Path | None:
        if isinstance(output_dir, Path):
            return output_dir
        from benchbox.utils.cloud_storage import CloudStagingPath, DatabricksPath

        if isinstance(output_dir, (CloudStagingPath, DatabricksPath)):
            return output_dir._path
        return None

    @classmethod
    def _table_layout_hash_matches(
        cls,
        output_format: str,
        expected_hash: str,
        fmt_entries: Sequence[Mapping[str, Any]],
        output_dir: Any,
    ) -> bool:
        local_dir = cls._local_output_dir(output_dir)
        if local_dir is None:
            return True
        if output_format in {"delta", "iceberg"}:
            expected_digest = expected_hash.rsplit(":", 1)[-1]
            for entry in fmt_entries:
                table_dir = local_dir / entry["path"]
                if not table_dir.exists():
                    return False
                if _open_table_commit_digest(output_format, table_dir) != expected_digest:
                    return False
            return True
        import pyarrow.parquet as pq

        for entry in fmt_entries:
            pq_path = local_dir / entry["path"]
            if not pq_path.is_file():
                return False
            footer_meta = pq.read_metadata(pq_path).metadata or {}
            actual_hash = footer_meta.get(b"benchbox.layout_hash")
            if actual_hash is None or actual_hash.decode("utf-8") != expected_hash:
                return False
        return True

    def _layout_hashes_match(self, manifest: Mapping[str, Any], expected_layout: Mapping[str, Any] | None) -> bool:
        if expected_layout is None:
            return True
        output_format = expected_layout.get("format")
        if output_format not in {"parquet", "delta", "iceberg"}:
            return True
        recorded_hashes = manifest.get("layout_hashes")
        if not isinstance(recorded_hashes, dict):
            return False
        output_dir = getattr(self, "output_dir", None)
        for table_name in expected_layout.get("tables", {}):
            expected_hash = recorded_hashes.get(table_name)
            if not isinstance(expected_hash, str) or not expected_hash:
                return False
            table_entry = (manifest.get("tables") or {}).get(table_name, {})
            fmt_entries = (table_entry.get("formats") or {}).get(output_format) or []
            if not fmt_entries or not self._table_layout_hash_matches(
                output_format, expected_hash, fmt_entries, output_dir
            ):
                return False
        return True

    def manifest_matches_datagen_identity(self, manifest: dict[str, Any]) -> bool:
        if not self.uses_native_datagen:
            return manifest.get("data_organization") is None
        self.validate_native_organization()
        expected_layout = self._native_layout(manifest.get("tables", {}))
        layout_matches = manifest.get("data_organization") == expected_layout
        parts_match = "part_set" in manifest or manifest.get("native_parts", 1) == self.native_parts()
        if not (layout_matches and parts_match):
            return False
        return self._layout_hashes_match(manifest, expected_layout)

    def _native_layout_metadata(
        self,
        benchmark: str,
        scale: float,
        generation: NativeGeneration,
        configuration: Mapping[str, Any] | None = None,
        *,
        config: Any | None = None,
    ) -> tuple[list[str], dict[str, Any]]:
        layout = self._native_layout(generation.files, config=config)
        if layout is None:
            return ["tbl"], {}
        layout_hashes: dict[str, str] = {}
        output_format = layout["format"]
        for table, file in generation.files.items():
            if file.layout_hash is None:
                continue
            if output_format in {"delta", "iceberg"}:
                commit_digest = _open_table_commit_digest(output_format, file.path)
                if commit_digest is not None:
                    layout_hashes[table] = f"{file.layout_hash}:{commit_digest}"
            else:
                layout_hashes[table] = file.layout_hash
        parquet_writer: str | None = None
        if output_format == "parquet":
            writer_tokens = sorted(
                {
                    token
                    for table, file in generation.files.items()
                    if table in layout["tables"]
                    for part in file.parts
                    if part.path.is_file()
                    for token in read_parquet_writer(part.path).split("+")
                    if token
                }
            )
            parquet_writer = "+".join(writer_tokens) if writer_tokens else None
        identity_configuration = {
            **(configuration or {}),
            "data_organization": layout,
        }
        identity = compute_datagen_identity_hash(
            benchmark,
            scale_factor=scale,
            backend=NATIVE_BACKEND_NAME,
            backend_version=generation.version,
            configuration=identity_configuration,
            output_stamp=generation.output_stamp or None,
        )
        return [output_format], {
            "data_organization": layout,
            **({"layout_hashes": layout_hashes} if layout_hashes else {}),
            "data_generation_identity_hash": identity,
            **(
                {
                    "parquet_writer": parquet_writer,
                    "parquet_data_generation_identity_hash": compute_datagen_identity_hash(
                        benchmark,
                        scale_factor=scale,
                        backend=NATIVE_BACKEND_NAME,
                        backend_version=generation.version,
                        configuration=identity_configuration,
                        parquet_writer=parquet_writer,
                        parquet_row_group_size=layout["row_group_size"],
                        output_stamp=generation.output_stamp or None,
                    ),
                }
                if output_format == "parquet" and parquet_writer is not None
                else {}
            ),
        }

    def _native_table_paths_from_manifest(self, output_dir: Path) -> dict[str, Path] | None:
        if getattr(self, "_data_organization_config", None) is None or not self.uses_native_datagen:
            return None
        manifest = json.loads((output_dir / MANIFEST_FILENAME).read_text(encoding="utf-8"))
        return {
            table: output_dir / entries[0]["path"]
            for table in manifest["tables"]
            if (entries := get_table_files(manifest, table))
        }

    @staticmethod
    @contextmanager
    def _native_organization_dir(target_dir: Path, output_format: str) -> Iterator[Path]:
        if output_format in ("tbl", "parquet"):
            yield target_dir
            return
        output_dir = target_dir / "organized" / output_format
        if output_format in ("delta", "iceberg"):
            output_dir.mkdir(parents=True, exist_ok=True)
            generation_dir = Path(mkdtemp(dir=output_dir))
            try:
                yield generation_dir
            except BaseException:
                shutil.rmtree(generation_dir)
                raise
        else:
            yield output_dir

    def _add_native_manifest_entry(
        self,
        manifest: DataGenerationManifest,
        table: str,
        file: NativeTableFile,
        output: Path,
        output_format: str,
        source_metadata: Mapping[str, Any] | None = None,
        *,
        config: Any | None = None,
    ) -> None:
        config = config if config is not None else getattr(self, "_data_organization_config", None)
        is_organized = config is not None and bool(build_library_layout(config, [table]))
        if not is_organized:
            for part in file.parts:
                manifest.add_entry(
                    table,
                    part.path,
                    row_count=part.rows,
                    size_bytes=part.size_bytes,
                    metadata=dict(source_metadata) if source_metadata else None,
                )
            return
        assert config is not None
        if not isinstance(file.layout_hash, str) or not file.layout_hash:
            raise DatagenBackendError(f"Organized table '{table}' is missing its required layout_hash stamp.")
        if output_format == "parquet":
            import pyarrow.parquet as pq

            for part in file.parts:
                parquet = pq.read_metadata(part.path)
                metadata = {
                    "parquet_writer": (parquet.metadata or {})[PARQUET_WRITER_METADATA_KEY].decode(),
                    "layout_hash": file.layout_hash,
                    "row_group_size": config.row_group_size,
                    "row_groups": parquet.num_row_groups,
                    "compression": config.compression,
                }
                manifest.add_entry(
                    table,
                    part.path,
                    row_count=part.rows,
                    size_bytes=part.size_bytes,
                    format="parquet",
                    metadata=metadata,
                )
        else:
            manifest.add_entry(
                table,
                output,
                row_count=file.rows,
                size_bytes=compute_entry_size(output),
                format=output_format,
                metadata={"layout_hash": file.layout_hash},
            )


def generate_native_benchmark_tables(
    generator: Any,
    benchmark: str,
    output_dir: Path,
    *,
    label: str,
    expected_rows: Mapping[str, int],
    schemas: Mapping[str, Mapping[str, Any]],
    tables: Collection[str] | None = None,
    options: Mapping[str, bool | float | int | str] | None = None,
    entry_metadata: Mapping[str, Any] | None = None,
    seed: int | None = None,
) -> dict[str, Path]:
    check_options = getattr(generator, "require_native_compatible_options", None)
    if callable(check_options):
        check_options()
    selected = None
    if tables is not None:
        requested = set(tables)
        if unknown := requested.difference(schemas):
            raise DatagenBackendError(f"Unknown {label} tables: {sorted(unknown)}")
        if len(requested) != len(schemas):
            selected = [table for table in schemas if table in requested]
    config = generator.validate_native_organization(schemas, selected)
    required_rows = {table: rows for table, rows in expected_rows.items() if selected is None or table in selected}
    require_writable_dataset(output_dir)
    (output_dir / MANIFEST_FILENAME).unlink(missing_ok=True)
    output_format = config.output_format if config is not None else "tbl"
    with generator._native_organization_dir(output_dir, output_format) as organization_dir:
        generation, raw_paths = write_native_organized_tables(
            benchmark,
            generator.scale_factor,
            output_dir,
            config=config,
            all_tables=list(schemas),
            plain_compression=generator.native_compression(),
            options=options,
            seed=seed,
            tables=selected,
            organization_dir=organization_dir,
        )
    generated = {table: table_file.rows for table, table_file in generation.files.items()}
    if generated != required_rows:
        raise DatagenBackendError(
            f"benchbox-datagen produced {label} row counts {generated} but the benchmark requires "
            f"{required_rows} at scale factor {generator.scale_factor:g}"
        )
    identity_configuration = {
        **({"seed": seed} if seed is not None else {}),
        **({"options": dict(options)} if options else {}),
    }
    hashed_configuration = identity_configuration if generator.native_options_in_identity else {"seed": seed}
    formats, layout_metadata = generator._native_layout_metadata(
        benchmark, generator.scale_factor, generation, identity_configuration, config=config
    )
    paths = {table: (p[0] if isinstance(p, list) else p) for table, p in raw_paths.items()}
    manifest = DataGenerationManifest(
        output_dir=output_dir,
        benchmark=benchmark,
        scale_factor=generator.scale_factor,
        compression=resolve_compression_metadata(generator),
        extra_metadata={
            "row_counts_source": "measured",
            **dict(getattr(generator, "extra_manifest_metadata", None) or {}),
            **({"native_table_selection": selected} if selected is not None else {}),
            **({"native_options": dict(options)} if options else {}),
            **({"native_seed": seed} if seed is not None else {}),
            **generation.output_stamp,
            **(
                {
                    "data_generation_configuration": hashed_configuration,
                    "data_generation_identity_hash": compute_datagen_identity_hash(
                        benchmark,
                        hashed_configuration,
                        backend=NATIVE_BACKEND_NAME,
                        backend_version=generation.version,
                        scale_factor=generator.scale_factor,
                        output_stamp=generation.output_stamp or None,
                    ),
                }
                if seed is not None or (generator.native_options_in_identity and options)
                else {}
            ),
            **layout_metadata,
        },
        formats=formats,
        generator_backend=NATIVE_BACKEND_NAME,
        generator_backend_version=generation.version,
        parquet_writer=layout_metadata.get("parquet_writer"),
        parquet_row_group_size=layout_metadata.get("data_organization", {}).get("row_group_size"),
    )
    for table, table_file in generation.files.items():
        generator._add_native_manifest_entry(
            manifest, table, table_file, paths[table], formats[0], entry_metadata, config=config
        )
    require_manifest_files(manifest.file_counts()[1], label=label, output_dir=output_dir)
    manifest.write()
    return paths


_BINDING_COMPONENTS = (
    "data_generator",
    "query_manager",
    "tpch_generator",
    "_tpch_generator",
    "_data_generator",
    "_query_manager",
    "_param_generator",
)


def _instance_component(target: Any, name: str) -> Any:
    return getattr(target, "__dict__", {}).get(name)


def _apply_binding(target: Any, bound: BoundDatagenBackend, seen: set[int]) -> None:
    if target is None or id(target) in seen:
        return
    seen.add(id(target))
    target.datagen_binding = bound
    for name in _BINDING_COMPONENTS:
        _apply_binding(_instance_component(target, name), bound, seen)


def inherit_datagen_binding(child: Any, parent: Any) -> Any:
    bound = getattr(parent, "datagen_binding", None)
    if isinstance(bound, BoundDatagenBackend) and bound.name is not None:
        _apply_binding(child, bound, set())
    return child


def bind_datagen_backend(benchmark: Any, backend: str, version: str | None) -> None:
    implementation = benchmark.__dict__.get("_impl")
    if manifest_backend_name(backend) == NATIVE_BACKEND_NAME:
        for target in (benchmark, implementation):
            benchmark_name = getattr(target, "_get_benchmark_name", None)
            if callable(benchmark_name) and data_organization_in_effect(target):
                require_native_organization_support(benchmark_name())
            generator = _instance_component(target, "data_generator")
            check_options = getattr(generator, "require_native_compatible_options", None)
            if callable(check_options):
                check_options()
    bound = BoundDatagenBackend(backend, version)
    seen: set[int] = set()
    for target in (benchmark, implementation):
        _apply_binding(target, bound, seen)


DATA_ORGANIZATION_ENV = "BENCHBOX_DATA_ORGANIZATION_CONFIG_JSON"


def _environment_data_organization_in_effect() -> bool:
    return bool(os.getenv(DATA_ORGANIZATION_ENV))


def data_organization_in_effect(benchmark: Any) -> bool:
    generator = _instance_component(benchmark, "data_generator")
    components = (
        benchmark,
        generator,
        _instance_component(generator, "tpch_generator"),
        _instance_component(benchmark, "_tpch_generator"),
        _instance_component(benchmark, "_data_generator"),
    )
    if any(getattr(component, "_data_organization_config", None) is not None for component in components):
        return True
    return _environment_data_organization_in_effect()


def bind_default_datagen_backend(benchmark: Any, benchmark_key: str) -> None:
    backend = get_default_datagen_backend(benchmark_key, scale_factor=getattr(benchmark, "scale_factor", None))
    if backend != "native":
        return
    _apply_binding(
        benchmark,
        BoundDatagenBackend("native", resolve_installed_package_version(NATIVE_BACKEND_NAME), is_default=True),
        set(),
    )


__all__ = [
    "DatagenBackendBinding",
    "bind_datagen_backend",
    "bind_default_datagen_backend",
    "data_organization_in_effect",
    "inherit_datagen_binding",
    "DELIMITED_EXTENSIONS",
    "PARQUET_LAYOUT_HASH_KEY",
    "PARQUET_ROW_GROUP_ROWS",
    "PARQUET_WRITER_METADATA_KEY",
    "NativeDatagenMixin",
    "NativeGeneration",
    "NativeLibraryRequest",
    "NativeObtGeneration",
    "NativeTableFile",
    "build_library_layout",
    "load_benchbox_datagen",
    "read_parquet_writer",
    "write_native_obt",
    "write_native_organized_tables",
    "generate_native_benchmark_tables",
    "write_native_tables",
]
