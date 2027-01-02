from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from benchbox.utils.compression import DEFAULT_OUTPUT_COMPRESSION_TYPE
from benchbox.utils.datagen_backend import (
    DIRECT_PARQUET_BENCHMARKS,
    NATIVE_BACKEND_NAME,
    NATIVE_SOURCE_BENCHMARKS,
    PARQUET_CODECS,
    STAGED_FROM_TPCH_BENCHMARKS,
    BoundDatagenBackend,
    DatagenBackendError,
    get_default_datagen_backend,
    manifest_backend_name,
    resolve_bound_backend,
    resolve_installed_package_version,
    validate_native_scale,
)
from benchbox.utils.datagen_contract import new_output_stamp
from benchbox.utils.datagen_manifest import (
    MANIFEST_FILENAME,
    DataGenerationManifest,
    compute_entry_size,
    directory_sha256,
    get_table_files,
    layout_requested,
    load_manifest,
    manifest_entry_path,
    read_source_manifest,
    recorded_sha256,
    require_manifest_files,
    resolve_compression_metadata,
)
from benchbox.utils.datagen_version import compute_datagen_identity_hash
from benchbox.utils.file_format import COMPRESSION_EXTENSIONS, strip_compression_suffix
from benchbox.utils.generation_marker import dataset_lock
from benchbox.utils.hive_paths import hive_null_keys
from benchbox.utils.organized_publication import (
    GenerationLeases,
    hold_generations,
    matches_digest,
    owned_table_paths,
    publish_staged_tables,
    publishing_files,
    record_generation,
    refuse_unlisted_files,
    refuse_unowned_files,
    remove_replaced_files,
    retire_tables,
    staged_output,
)
from benchbox.utils.part_publication import require_writable_dataset
from benchbox.utils.path_utils import dataset_path_format
from benchbox.utils.printing import emit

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
OPEN_TABLE_FORMATS = frozenset({"delta", "iceberg"})
DELIMITED_FORMATS = frozenset({"tbl", "dat", "csv"})
TEXT_TABLE_FORMATS = DELIMITED_FORMATS | {"text"}
NATIVE_ORGANIZATION_VERSION = 4
PARQUET_ROW_GROUP_ROWS = 122_880
VECTOR_TABLES = frozenset({"vectors", "vector_queries"})
VECTOR_ROW_GROUP_BYTES = 128 * 1024**2
VECTOR_ROW_OVERHEAD_BYTES = 128
VECTOR_VALUE_BYTES = 4


def validate_parquet_codec(codec: str | None) -> str:
    resolved = (codec or DEFAULT_OUTPUT_COMPRESSION_TYPE).strip().lower()
    if resolved not in PARQUET_CODECS:
        raise DatagenBackendError(
            f"Parquet compression {resolved!r} is not supported; supported Parquet codecs: {', '.join(PARQUET_CODECS)}"
        )
    return resolved


def validate_native_parquet_request(
    *,
    partition_cols: Sequence[str] = (),
    row_group_size: int = PARQUET_ROW_GROUP_ROWS,
    data_page_version: str | None = None,
    merge_shards: bool = True,
    preserve_source: bool = True,
    require_duckdb_writer: bool = False,
) -> None:
    unsupported = [
        name
        for name, present in (
            ("partition columns", bool(partition_cols)),
            ("a custom row-group size", row_group_size != PARQUET_ROW_GROUP_ROWS),
            ("a data page version", data_page_version is not None),
            ("unmerged shards", not merge_shards),
            ("discarding the source files", not preserve_source),
            ("the DuckDB writer requirement", require_duckdb_writer),
        )
        if present
    ]
    if unsupported:
        raise DatagenBackendError(
            f"--datagen-backend native writes whole-table Parquet files with {PARQUET_ROW_GROUP_ROWS}-row row "
            f"groups and does not support {', '.join(unsupported)}; remove it or pass --datagen-backend legacy."
        )


def native_output_request(
    benchmark: str,
    options: Mapping[str, Any],
    *,
    scale_factor: float | None = None,
    include_synthetic_fallback: bool = False,
) -> tuple[str, str] | None:
    table_format = str(options.get("table_format") or "").lower()
    if table_format != "parquet" and table_format not in OPEN_TABLE_FORMATS:
        return None
    key = benchmark.strip().lower()
    if key == "tpcds_obt" and table_format == "parquet" and not options.get("table_format_partition_cols"):
        return table_format, validate_parquet_codec(options.get("table_format_compression"))
    if key not in DIRECT_PARQUET_BENCHMARKS:
        return None
    backend = options.get("datagen_backend") or get_default_datagen_backend(key, scale_factor=scale_factor)
    partition_cols = options.get("table_format_partition_cols") or ()
    may_fall_back = include_synthetic_fallback and key in NATIVE_SOURCE_BENCHMARKS and not partition_cols
    if manifest_backend_name(backend) != NATIVE_BACKEND_NAME and not may_fall_back:
        return None
    if table_format in OPEN_TABLE_FORMATS and (partition_cols or key in STAGED_FROM_TPCH_BENCHMARKS):
        return None
    if table_format == "parquet":
        validate_native_parquet_request(partition_cols=partition_cols)
    return table_format, validate_parquet_codec(options.get("table_format_compression"))


def vector_row_group_layout(rows: int, row_groups: int, dimensions: int) -> dict[str, Any] | None:
    capped = VECTOR_ROW_GROUP_BYTES // (dimensions * VECTOR_VALUE_BYTES + VECTOR_ROW_OVERHEAD_BYTES)
    per_group = min(capped, PARQUET_ROW_GROUP_ROWS)
    full, rest = divmod(rows, per_group)
    groups = [per_group] * full + ([rest] if rest else [])
    if len(groups) != row_groups:
        raise DatagenBackendError(
            f"benchbox-datagen wrote {row_groups} row groups for {rows} vector rows at {dimensions} dimensions; "
            f"expected {len(groups)}"
        )
    if capped >= PARQUET_ROW_GROUP_ROWS or rows <= capped:
        return None
    return {
        "row_group_size": PARQUET_ROW_GROUP_ROWS,
        "row_group_bytes": VECTOR_ROW_GROUP_BYTES,
        "row_group_rows": groups,
    }


def vector_table_layouts(parts: Iterable[tuple[int, int | None]], dimensions: int) -> dict[str, dict[str, Any]]:
    groups: list[int] = []
    capped = None
    for rows, count in parts:
        if count is None:
            return {}
        layout = vector_row_group_layout(rows, count, dimensions)
        if layout:
            capped = layout
            groups.extend(layout["row_group_rows"])
        elif rows:
            groups.append(rows)
    return {"vectors": {**capped, "row_group_rows": groups}} if capped else {}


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
    row_groups: int | None = None
    parquet_writer: str | None = None
    sha256: str | None = None
    table_version: int | None = None
    data_files: tuple[Mapping[str, Any], ...] = ()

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
    table_format: str = "tbl"
    compression: str | Mapping[str, Any] | None = None
    before_publish: Callable[[Mapping[str, Path]], None] | None = None
    before_unlink: Callable[[Path], None] | None = None


@dataclass(frozen=True)
class NativeGeneration:
    version: str
    files: dict[str, NativeTableFile]
    output_stamp: dict[str, Any] = field(default_factory=dict)
    part_files: dict[str, tuple[tuple[int, NativeTableFile], ...]] = field(default_factory=dict)
    leases: GenerationLeases | None = field(default=None, compare=False, repr=False)


def native_source_metadata(
    benchmark: str,
    scale: float,
    version: str,
    output_stamp: dict[str, Any],
    configuration: dict[str, Any],
    *,
    options_in_identity: bool,
) -> dict[str, Any]:
    identity = configuration
    if not options_in_identity and "options" in configuration:
        identity = {"seed": configuration["seed"]} if "seed" in configuration else {}
    metadata = {
        **({"native_options": configuration["options"]} if "options" in configuration else {}),
        **({"native_seed": configuration["seed"]} if "seed" in configuration else {}),
        **output_stamp,
    }
    if identity:
        metadata["data_generation_configuration"] = identity
        metadata["data_generation_identity_hash"] = compute_datagen_identity_hash(
            benchmark,
            identity,
            backend=NATIVE_BACKEND_NAME,
            backend_version=version,
            scale_factor=scale,
            output_stamp=output_stamp or None,
        )
    return metadata


def add_native_file_entry(
    manifest: DataGenerationManifest,
    table: str,
    file: NativeTableFile,
    *,
    metadata: Mapping[str, Any] | None = None,
    parquet_codec: str | None = None,
) -> None:
    if parquet_codec is not None:
        metadata = {
            "parquet_writer": file.parquet_writer,
            "row_group_size": PARQUET_ROW_GROUP_ROWS,
            "row_groups": file.row_groups,
            "compression": parquet_codec,
            **(metadata or {}),
        }
    elif metadata is not None and not isinstance(metadata, dict):
        metadata = dict(metadata)
    manifest.add_entry(
        table,
        file.path,
        row_count=file.rows,
        size_bytes=file.size_bytes,
        format="parquet" if parquet_codec is not None else "tbl",
        sha256=file.sha256,
        metadata=metadata,
    )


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
    request: NativeLibraryRequest,
    output_dir: Path,
    *,
    threads: int | None = None,
    tables: Sequence[str] | None = None,
    parts: int | PartRequest = 1,
    layout: Mapping[str, Any] | None = None,
) -> NativeGeneration:
    benchmark_key = request.benchmark.strip().lower()
    scale_factor, table_format, compression = request.scale_factor, request.table_format, request.compression
    validate_native_scale(benchmark_key, scale_factor)
    require_writable_dataset(output_dir)
    module = load_benchbox_datagen()
    output_stamp = new_output_stamp(benchmark_key, float(scale_factor))
    library_options: dict[str, Any] = {"options": dict(request.options)} if request.options else {}
    if request.seed is not None:
        library_options["seed"] = request.seed
    if tables is not None:
        library_options["tables"] = list(tables)
    if layout:
        library_options["layout"] = dict(layout)
    selected_parts = tuple(sorted(set(parts.selected))) if isinstance(parts, PartRequest) else None
    parts = parts.count if isinstance(parts, PartRequest) else parts
    if table_format == "parquet" and not isinstance(compression, Mapping):
        compression = validate_parquet_codec(compression)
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
        **({"parts": parts} if parts > 1 else {}),
        **({"part": list(selected_parts)} if selected_parts is not None else {}),
        digests=True,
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
            if table_format == "parquet" and not layout:
                path = path.rename(path.with_name(parquet_part_name(stat.table, shard)))
        grouped.setdefault(stat.table, []).append(
            (
                shard,
                NativeTableFile(
                    path,
                    stat.rows,
                    stat.bytes,
                    layout_hash=stat.layout_hash,
                    row_groups=stat.row_groups,
                    parquet_writer=stat.parquet_writer,
                    sha256=stat.sha256,
                ),
            )
        )
    if selected_parts is None:
        files = {table: _combine_parts(table, entries) for table, entries in grouped.items()}
        part_files: dict[str, tuple[tuple[int, NativeTableFile], ...]] = {}
    else:
        part_files = {table: tuple(sorted(entries, key=lambda entry: entry[0])) for table, entries in grouped.items()}
        files = {table: _combine_selected_parts(entries) for table, entries in part_files.items()}
    return NativeGeneration(
        version=str(module.__version__), files=files, output_stamp=output_stamp, part_files=part_files
    )


def parquet_part_name(table: str, shard: int) -> str:
    return f"{table}.{shard}.parquet" if shard else f"{table}.parquet"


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
    if any(shards) and shards != list(range(1, len(entries) + 1)):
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


def _delimited_files(output_dir: Path, table: str, extension: str) -> set[str]:
    compression = "|".join(re.escape(ext) for ext in COMPRESSION_EXTENSIONS)
    pattern = re.compile(rf"{re.escape(table)}{re.escape(extension)}(?:\.\d+)?(?:{compression})?")
    return {path.name for path in output_dir.glob(f"{table}.*") if pattern.fullmatch(path.name)}


def publish_native_tables(
    request: NativeLibraryRequest,
    output_dir: Path,
    owned: Mapping[str, Iterable[str]],
    *,
    tables: Sequence[str] | None,
    parts: int = 1,
    expected: Iterable[str] = (),
) -> NativeGeneration:
    require_writable_dataset(output_dir)
    with publishing_files(output_dir, owned, expected, before_publish=request.before_publish) as work:
        generation = write_native_tables(request, work, tables=tables, parts=parts)
    return replace(generation, files={table: moved_file(file, output_dir) for table, file in generation.files.items()})


def moved_file(file: NativeTableFile, output_dir: Path) -> NativeTableFile:
    segments = tuple(moved_file(segment, output_dir) for segment in file.segments)
    return replace(file, path=output_dir / file.path.name, segments=segments)


@dataclass(frozen=True)
class NativeObtGeneration:
    version: str
    files: list[NativeTableFile]
    manifest: Path
    output_stamp: dict[str, Any] = field(default_factory=dict)


def supports_source_parts(module: ModuleType) -> bool:
    return "parts" in inspect.signature(module.write_source_files).parameters


def write_native_obt(
    scale_factor: float,
    output_dir: Path,
    *,
    dimension_mode: str,
    channels: list[str],
    table_format: str,
    compression: str | None = None,
    threads: int | None = None,
    parts: int = 1,
) -> NativeObtGeneration:
    validate_native_scale("tpcds_obt", scale_factor)
    options: dict[str, Any] = {"dimension_mode": dimension_mode, "channels": channels, "format": table_format}
    if table_format == "parquet":
        options["compression"] = validate_parquet_codec(compression)
    module = load_benchbox_datagen()
    if parts > 1 and not supports_source_parts(module):
        raise DatagenBackendError(
            "Splitting TPC-DS OBT requires a benchbox-datagen build with write_source_files(parts=...). "
            "Install a compatible build or omit the parts setting."
        )
    output_stamp = new_output_stamp("tpcds_obt", float(scale_factor))
    output_dir.mkdir(parents=True, exist_ok=True)
    stats = module.write_source_files(
        "tpcds_obt",
        float(scale_factor),
        output_dir,
        threads,
        options,
        **({"parts": parts} if parts > 1 else {}),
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
    physical = getattr(config, "physical_partitioning", False)
    hive = physical and getattr(config, "output_format", "parquet") == "parquet"
    layout: dict[str, dict[str, Any]] = {}
    for table in tables:
        sort_cols = config.get_sort_columns_for_table(table)
        partition_cols = config.get_partition_columns_for_table(table)
        cluster_cols = config.get_cluster_columns_for_table(table)
        if not (sort_cols or partition_cols or cluster_cols) and not _written_unorganized(config, table):
            continue
        if sort_cols and cluster_cols:
            raise ValueError(f"Table '{table}' cannot specify both sort and clustering")
        entry: dict[str, Any] = {}
        effective_sort: list[dict[str, str]] = []
        seen_sort: set[str] = set()
        if physical and partition_cols:
            entry["partition_by"] = list(partition_cols)
            entry["max_partitions"] = config.max_partitions
            if hive:
                entry["hive_partitioning"] = True
            seen_sort.update(partition_cols)
        else:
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
            method = config.get_clustering_method_for_table(table)
            entry["clustering"] = {
                "method": "zorder" if method == "z_order" else "hilbert",
                "columns": list(cluster_cols),
            }
        if config.row_group_size != PARQUET_ROW_GROUP_ROWS or table not in VECTOR_TABLES:
            entry["parquet"] = {"row_group_rows": config.row_group_size}
        layout[table] = entry
    return layout


def open_table_commit_digest(output_format: str, table_dir: Path) -> str | None:
    if output_format not in OPEN_TABLE_FORMATS:
        return None
    if output_format == "delta":
        commit_files = sorted(path for path in (table_dir / "_delta_log").glob("*.json") if path.is_file())
    else:
        from benchbox.utils.iceberg_layout import resolve_iceberg_metadata_file

        metadata_file = resolve_iceberg_metadata_file(table_dir)
        if metadata_file is None or not metadata_file.is_file():
            return None
        commit_files = sorted(path for path in metadata_file.parent.iterdir() if path.is_file())
    if not commit_files:
        return None
    digest = hashlib.sha256()
    for commit_file in commit_files:
        digest.update(commit_file.name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(commit_file.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def is_table_location(output_format: str, table_dir: Path) -> bool:
    if output_format != "iceberg":
        return True
    from benchbox.utils.iceberg_layout import resolve_iceberg_metadata_file

    metadata_file = resolve_iceberg_metadata_file(table_dir)
    if metadata_file is None:
        return False
    from urllib.parse import urlsplit
    from urllib.request import url2pathname

    location = str(json.loads(metadata_file.read_bytes()).get("location"))
    if location.startswith("file:"):
        uri = urlsplit(location)
        if uri.netloc not in {"", "localhost"} or uri.query or uri.fragment:
            return False
        location = url2pathname(uri.path)
    return Path(location) == table_dir.resolve()


def _matches_recorded_size(path: Path, size_bytes: int) -> bool:
    return not path.is_symlink() and path.is_file() and path.stat().st_size == size_bytes


def _damaged_files(table_dir: Path, files: Sequence[Mapping[str, Any]]) -> list[int]:
    return [
        ordinal
        for ordinal, file in enumerate(files, 1)
        if not matches_digest(table_dir / file["path"], file["bytes"], file["sha256"])
    ]


def native_library_options(
    benchmark: str, output_format: str, options: Mapping[str, bool | float | int | str] | None
) -> dict[str, bool | float | int | str]:
    typed = dict(options or {})
    if benchmark.strip().lower() == "coffeeshop":
        typed["order_time_unit"] = "ms" if output_format == "parquet" else "us"
    return typed


def _write_open_table(
    request: NativeLibraryRequest,
    table: str,
    output_dir: Path,
    *,
    config: Any,
    layout: Mapping[str, Any],
    options: Mapping[str, bool | float | int | str],
    dataset_dir: Path,
    leases: GenerationLeases,
    recorded: NativeTableFile | None = None,
) -> NativeTableFile:
    if recorded is not None and not _damaged_files(recorded.path, recorded.data_files):
        leases.hold(dataset_dir, recorded.path)
        return recorded
    path = output_dir / table
    module = load_benchbox_datagen()
    path.mkdir(parents=True, exist_ok=True)
    leases.hold(dataset_dir, path, creating=True)
    root = path.resolve()
    record_generation(dataset_dir, root)
    receipt = module.stage_table(
        request.benchmark.strip().lower(),
        table,
        float(request.scale_factor),
        root,
        format=config.output_format,
        compression=config.compression,
        parts=config.parts,
        seed=request.seed,
        options=dict(options) or None,
        layout={table: dict(layout)},
    )
    staged = json.loads(receipt)
    data = staged["directory"]
    staged_files = [".benchbox-owner", f"{data}/receipt.json", f"{data}/.receipt-sha256"]
    data_files = {f"{data}/{file['name']}": file for file in staged["files"]}
    staged_files.extend(data_files)
    journal_root = root / ".benchbox-commits"
    journal_root.mkdir()
    (journal_root / "lock").touch(exist_ok=False)
    staged_files.append(".benchbox-commits/lock")
    staged_members = record_generation(dataset_dir, root, staged_files, data_files=data_files)
    committed = json.loads(module.commit_table(root, [receipt], expected_version=-1, replace=None))
    journal = f".benchbox-commits/{committed['version']}"
    state_path = f"{journal}/state.json"
    state_bytes = (root / state_path).read_bytes()
    state_digest = hashlib.sha256(state_bytes).hexdigest()
    state = json.loads(state_bytes)
    if (
        state["files"] != committed["files"]
        or state["request"] != committed["transaction"]
        or state["contract"] != committed["contract"]
        or (root / journal / "sha256").read_bytes() != state_digest.encode()
    ):
        raise DatagenBackendError(f"Cannot verify the native commit journal for {root}")
    metadata = Path(committed["metadata_path"]).parent.relative_to(root)
    hashes = {
        state_path: state_digest,
        f"{journal}/sha256": hashlib.sha256(state_digest.encode()).hexdigest(),
        **{f"{journal}/{name}": digest for name, digest in state["hashes"].items()},
        **{(metadata / name).as_posix(): digest for name, digest in state["hashes"].items()},
    }
    committed_files = {file["path"]: file for file in committed["files"]}
    if committed_files.keys() != data_files.keys():
        raise DatagenBackendError(f"Committed files differ from the staged inventory for {root}")
    record_generation(
        dataset_dir, root, [*staged_files, *hashes], hashes=hashes, data_files=committed_files, staged=staged_members
    )
    return NativeTableFile(
        path,
        sum(file["rows"] for file in committed["files"]),
        compute_entry_size(path),
        layout_hash=committed["contract"]["layout_hash"] or committed["contract"]["options_hash"],
        table_version=committed["version"],
        data_files=tuple(
            {key: file[key] for key in ("path", "rows", "bytes", "sha256", "modified_ns")}
            for file in committed["files"]
        ),
    )


def _load_previous_manifest(output_dir: Path) -> dict[str, Any] | None:
    path = output_dir / MANIFEST_FILENAME
    if not path.is_file() or path.is_symlink():
        return None
    try:
        manifest = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    return manifest if isinstance(manifest, dict) else None


def _source_identity(
    benchmark: str,
    scale_factor: float,
    version: str,
    seed: int | None,
    options: Mapping[str, bool | float | int | str] | None,
    output_stamp: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "benchmark": benchmark,
        "scale_factor": scale_factor,
        "generator_backend": NATIVE_BACKEND_NAME,
        "generator_backend_version": version,
        "native_seed": seed,
        "native_options": dict(options) if options else None,
        **output_stamp,
    }


def _recorded_entries(
    previous: Mapping[str, Any] | None, source: Mapping[str, Any], identity: Mapping[str, Any] | None
) -> dict[str, list[dict[str, Any]]]:
    recorded = (previous or {}).get("data_organization")
    if previous is None or identity is None or not isinstance(recorded, dict):
        return {}
    if any(previous.get(key) != value for key, value in source.items()) or any(
        recorded.get(key) != identity.get(key) for key in (recorded.keys() | identity.keys()) - {"tables"}
    ):
        return {}
    reusable = {}
    for table, layout in identity["tables"].items():
        entries = (
            get_table_files(dict(previous), table, identity["format"]) if table in previous.get("tables", {}) else []
        )
        if entries and recorded.get("tables", {}).get(table) == layout:
            reusable[table] = entries
    return reusable


def _recorded_open_tables(
    output_dir: Path, previous: Mapping[str, Any] | None, source: Mapping[str, Any], identity: Mapping[str, Any] | None
) -> dict[str, NativeTableFile]:
    tables = {}
    for table, entries in _recorded_entries(previous, source, identity).items():
        assert previous is not None and identity is not None
        output_format = identity["format"]
        path = output_dir / entries[0]["path"]
        metadata = entries[0].get("metadata") or {}
        digest = str((previous.get("layout_hashes") or {}).get(table, "")).rsplit(":", 1)[-1]
        if (
            metadata.get("files")
            and not path.is_symlink()
            and path.resolve().is_relative_to((output_dir / "organized" / output_format).resolve())
            and open_table_commit_digest(output_format, path) == digest
            and is_table_location(output_format, path)
        ):
            tables[table] = NativeTableFile(
                path,
                entries[0]["row_count"],
                entries[0]["size_bytes"],
                layout_hash=metadata["layout_hash"],
                table_version=metadata["table_version"],
                data_files=tuple(metadata["files"]),
            )
    return tables


def _healthy_organized_tables(
    output_dir: Path, previous: Mapping[str, Any] | None, source: Mapping[str, Any], identity: Mapping[str, Any] | None
) -> dict[str, NativeTableFile]:
    healthy = {}
    for table, entries in _recorded_entries(previous, source, identity).items():
        files = tuple(
            NativeTableFile(
                output_dir / entry["path"],
                entry["row_count"],
                entry["size_bytes"],
                layout_hash=entry.get("metadata", {}).get("layout_hash"),
                row_groups=entry.get("metadata", {}).get("row_groups"),
                parquet_writer=entry.get("metadata", {}).get("parquet_writer"),
                sha256=recorded_sha256(entry),
            )
            for entry in entries
        )
        if all(matches_digest(file.path, file.size_bytes, file.sha256) for file in files):
            healthy[table] = _table_of(files)
    return healthy


def _table_of(files: tuple[NativeTableFile, ...]) -> NativeTableFile:
    if len(files) == 1:
        return files[0]
    return NativeTableFile(
        files[0].path,
        sum(file.rows for file in files),
        sum(file.size_bytes for file in files),
        files,
        layout_hash=files[0].layout_hash,
    )


def _require_unambiguous_keys(
    benchmark: str,
    scale_factor: float,
    staged: Mapping[str, NativeTableFile],
    options: Mapping[str, bool | float | int | str] | None,
) -> None:
    for table, file in staged.items():
        null_keys = set().union(*(hive_null_keys(part.path) for part in file.parts))
        if not null_keys:
            continue
        import pyarrow as pa

        stream = load_benchbox_datagen().generate_table(benchmark, table, scale_factor, options=options or None)
        schema = pa.RecordBatchReader.from_stream(stream).schema
        ambiguous = sorted(key for key in null_keys if pa.types.is_string(schema.field(key).type))
        if ambiguous:
            raise DatagenBackendError(
                f"Cannot partition {table} by {ambiguous}: the text column holds NULLs or empty strings, and Parquet "
                "partition directories cannot tell them apart. Choose another partition column or write iceberg."
            )


def _write_organized_parquet(
    request: NativeLibraryRequest,
    output_dir: Path,
    *,
    config: Any,
    layout: Mapping[str, Any],
    tables: Sequence[str],
    identity: Mapping[str, Any] | None,
    previous: Mapping[str, Any] | None,
    owned: Mapping[str, set[str]],
) -> NativeGeneration:
    benchmark_key = request.benchmark.strip().lower()
    scale_factor = request.scale_factor
    validate_native_scale(benchmark_key, scale_factor)
    version = str(load_benchbox_datagen().__version__)
    output_stamp = new_output_stamp(benchmark_key, float(scale_factor))
    source = _source_identity(benchmark_key, scale_factor, version, request.seed, request.options, output_stamp)
    files = _healthy_organized_tables(output_dir, previous, source, identity)
    files = {table: file for table, file in files.items() if table in tables}
    missing = [table for table in tables if table not in files]
    with staged_output(output_dir) as staging:
        staged: dict[str, NativeTableFile] = {}
        if missing:
            options = native_library_options(request.benchmark, config.output_format, request.options)
            staged = write_native_tables(
                replace(request, table_format="parquet", compression=config.compression, options=options),
                staging,
                tables=missing,
                parts=config.parts,
                layout={table: layout[table] for table in missing},
            ).files
            _require_unambiguous_keys(benchmark_key, scale_factor, staged, options)
        published = publish_staged_tables(
            staging,
            output_dir,
            {table: file.parts for table, file in staged.items()},
            owned,
            before_unlink=request.before_unlink,
        )
    for table, paths in published.items():
        files[table] = _table_of(
            tuple(replace(part, path=path) for part, path in zip(staged[table].parts, paths, strict=True))
        )
    return NativeGeneration(
        version=version, files={table: files[table] for table in tables if table in files}, output_stamp=output_stamp
    )


def _write_organized_open_tables(
    request: NativeLibraryRequest,
    output_dir: Path,
    *,
    config: Any,
    layout: Mapping[str, Any],
    tables: Sequence[str],
    organization_dir: Path | None,
    identity: Mapping[str, Any] | None,
    previous: Mapping[str, Any] | None,
) -> NativeGeneration:
    benchmark_key = request.benchmark.strip().lower()
    scale_factor = request.scale_factor
    validate_native_scale(benchmark_key, scale_factor)
    version = str(load_benchbox_datagen().__version__)
    output_stamp = new_output_stamp(benchmark_key, float(scale_factor))
    source = _source_identity(benchmark_key, scale_factor, version, request.seed, request.options, output_stamp)
    recorded = _recorded_open_tables(output_dir, previous, source, identity)
    options = native_library_options(request.benchmark, config.output_format, request.options)
    leases = GenerationLeases()
    files = {
        table: _write_open_table(
            request,
            table,
            organization_dir or output_dir,
            config=config,
            layout=layout[table],
            options=options,
            dataset_dir=output_dir,
            leases=leases,
            recorded=recorded.get(table),
        )
        for table in tables
    }
    return NativeGeneration(version=version, files=files, output_stamp=output_stamp, leases=leases)


def _complete_native_tables(
    request: NativeLibraryRequest,
    output_dir: Path,
    owned: Mapping[str, set[str]],
    generated: Mapping[str, NativeTableFile],
    requested: Sequence[str],
) -> None:
    if missing := [table for table in requested if table not in generated]:
        raise DatagenBackendError(
            f"benchbox-datagen did not produce the requested {request.benchmark} tables {missing} "
            f"at scale factor {request.scale_factor:g}"
        )
    for table, file in generated.items():
        remove_replaced_files(
            output_dir,
            table,
            owned.get(table, ()),
            [part.path for part in file.parts],
            before_unlink=request.before_unlink,
        )


def _write_plain_organization(
    request: NativeLibraryRequest,
    output_dir: Path,
    *,
    tables: Sequence[str] | None,
    parts: int,
    owned: Mapping[str, set[str]],
    requested: Sequence[str],
) -> tuple[NativeGeneration, dict[str, Path | list[Path]]]:
    kept = retire_tables(output_dir, owned, requested, before_unlink=request.before_unlink)
    generation = publish_native_tables(request, output_dir, kept, tables=tables, parts=parts)
    _complete_native_tables(request, output_dir, kept, generation.files, requested)
    return generation, {table: file.part_paths for table, file in generation.files.items()}


def release_parquet_dataset(benchmark: Any, output_dir: Any) -> None:
    if not isinstance(output_dir, Path) or dataset_path_format(output_dir):
        return
    if resolve_bound_backend(benchmark).writes_parquet:
        return
    manifest = read_source_manifest(output_dir)
    if not manifest or "parquet_compression" not in manifest:
        return
    tables = manifest.get("tables") or {}
    if any(DELIMITED_FORMATS.intersection(data.get("formats") or {}) for data in tables.values()):
        return
    if folders := sorted(table for table in tables if (output_dir / table).is_dir()):
        raise DatagenBackendError(
            f"{output_dir} holds Parquet data in table folders ({', '.join(folders)}) that a delimited run cannot "
            "keep. Choose another output folder with --output, or with --data-dir for compare."
        )
    (output_dir / MANIFEST_FILENAME).unlink()
    emit(f"Keeping the Parquet files in {output_dir}; its manifest will list only the new delimited files")


def write_native_organized_tables(
    request: NativeLibraryRequest,
    output_dir: Path,
    *,
    config: Any | None,
    all_tables: Sequence[str],
    tables: Sequence[str] | None = None,
    parts: int = 1,
    organization_dir: Path | None = None,
    organization_identity: Mapping[str, Any] | None = None,
) -> tuple[NativeGeneration, dict[str, Path | list[Path]]]:
    target_tables = list(tables) if tables is not None else list(all_tables)
    library_layout = build_library_layout(config, target_tables) if config is not None else {}
    output_dir = Path(output_dir)
    require_writable_dataset(output_dir)
    previous = _load_previous_manifest(output_dir)
    owned = owned_table_paths(output_dir, previous)
    plain_targets = [table for table in target_tables if table not in library_layout]
    parquet_tables = plain_targets if request.table_format == "parquet" else []
    if config is not None and config.output_format == "parquet":
        parquet_tables = [*parquet_tables, *library_layout]
    refuse_unowned_files(output_dir, target_tables, owned, parquet_tables=parquet_tables)
    if request.table_format != "parquet":
        extension = DELIMITED_EXTENSIONS[request.benchmark.strip().lower()]
        for table in plain_targets:
            refuse_unlisted_files(output_dir, _delimited_files(output_dir, table, extension), owned.get(table, ()))
    if not library_layout:
        return _write_plain_organization(
            request, output_dir, tables=tables, parts=parts, owned=owned, requested=target_tables
        )

    assert config is not None
    organized_tables = [table for table in target_tables if table in library_layout]
    if config.output_format == "parquet":
        organized = _write_organized_parquet(
            request,
            output_dir,
            config=config,
            layout=library_layout,
            tables=organized_tables,
            identity=organization_identity,
            previous=previous,
            owned=owned,
        )
    else:
        organized = _write_organized_open_tables(
            request,
            output_dir,
            config=config,
            layout=library_layout,
            tables=organized_tables,
            organization_dir=organization_dir,
            identity=organization_identity,
            previous=previous,
        )

    combined_files = dict(organized.files)
    if plain_targets:
        owned = owned_table_paths(output_dir, _load_previous_manifest(output_dir))
        owned = retire_tables(output_dir, owned, plain_targets, before_unlink=request.before_unlink)
        plain = publish_native_tables(request, output_dir, owned, tables=plain_targets, parts=parts)
        combined_files.update(plain.files)
    _complete_native_tables(request, output_dir, owned, combined_files, target_tables)
    ordered_files = {table: combined_files[table] for table in target_tables if table in combined_files}
    return (
        replace(organized, files=ordered_files),
        {table: file.part_paths for table, file in ordered_files.items()},
    )


@dataclass(frozen=True)
class OpenTableOutput:
    output_format: str
    compression: str
    row_group_size: int = PARQUET_ROW_GROUP_ROWS
    parts: int = 1
    converted_tables: frozenset[str] = frozenset()

    def get_sort_columns_for_table(self, table: str) -> list[Any]:
        return []

    def get_partition_columns_for_table(self, table: str) -> list[str]:
        return []

    def get_cluster_columns_for_table(self, table: str) -> list[str]:
        return []


def _written_unorganized(config: Any, table: str) -> bool:
    return (
        config.output_format in OPEN_TABLE_FORMATS
        and table not in config.converted_tables
        and not (
            config.get_sort_columns_for_table(table)
            or config.get_partition_columns_for_table(table)
            or config.get_cluster_columns_for_table(table)
        )
    )


def _declares_time(schema: Mapping[str, Any]) -> bool:
    from benchbox.utils.format_converters.base import normalize_schema_columns

    return any(
        str(column["type"]).upper().split("(")[0].split()[:1] == ["TIME"]
        for column in normalize_schema_columns(dict(schema))
    )


def open_table_output(bound: Any) -> OpenTableOutput | None:
    if isinstance(bound, BoundDatagenBackend) and bound.is_native and bound.table_format in OPEN_TABLE_FORMATS:
        return OpenTableOutput(bound.table_format, bound.parquet_codec or DEFAULT_OUTPUT_COMPRESSION_TYPE)
    return None


def binding_plain_output(bound: Any) -> tuple[str, str]:
    if isinstance(bound, BoundDatagenBackend) and bound.writes_parquet:
        return "parquet", bound.parquet_codec or DEFAULT_OUTPUT_COMPRESSION_TYPE
    return "tbl", DEFAULT_OUTPUT_COMPRESSION_TYPE


def manifest_matches_plain_output(manifest: Mapping[str, Any], table_format: str, codec: str) -> bool:
    organized = (manifest.get("data_organization") or {}).get("tables", {})
    for table, data in (manifest.get("tables") or {}).items():
        if table in organized:
            continue
        formats = (data or {}).get("formats") or {}
        if table_format == "parquet":
            entries = formats.get("parquet") or []
            if not entries or DELIMITED_FORMATS.intersection(formats):
                return False
            if any((entry.get("metadata") or {}).get("compression") != codec for entry in entries):
                return False
        elif "parquet" in formats and not DELIMITED_FORMATS.intersection(formats):
            return False
    return True


class DatagenBackendBinding:
    datagen_binding: BoundDatagenBackend | None = None

    @property
    def uses_native_datagen(self) -> bool:
        return resolve_bound_backend(self).is_native


class NativeDatagenMixin(DatagenBackendBinding):
    compress_data: bool
    compression_type: str
    declared_nullability = False
    native_options_in_identity = False

    def native_table_format(self) -> str:
        return binding_plain_output(getattr(self, "datagen_binding", None))[0]

    def native_parquet_codec(self) -> str:
        return binding_plain_output(getattr(self, "datagen_binding", None))[1]

    def _time_tables(self) -> frozenset[str]:
        schemas = self.native_organization_schemas() or {}
        return frozenset(name for name, schema in schemas.items() if _declares_time(schema))

    def native_organization_config(self) -> Any | None:
        config = getattr(self, "_data_organization_config", None)
        if config is not None:
            return config
        output = open_table_output(getattr(self, "datagen_binding", None))
        if output is not None and output.output_format == "delta":
            return replace(output, converted_tables=self._time_tables())
        return output

    def should_use_compression(self) -> bool:
        return (
            self.compress_data
            and self.compression_type != "none"
            and self.native_table_format() != "parquet"
            and open_table_output(getattr(self, "datagen_binding", None)) is None
        )

    def native_compression(self) -> str | dict[str, Any] | None:
        if self.native_table_format() == "parquet":
            return self.native_parquet_codec()
        if not self.should_use_compression():
            return None
        return {"codec": self.compression_type, "level": self.get_compressor().level}

    def native_parquet_table_layouts(self, files: Mapping[str, NativeTableFile]) -> dict[str, dict[str, Any]]:
        return {}

    def _organized_parquet_table_layouts(
        self, files: Mapping[str, NativeTableFile], config: Any
    ) -> dict[str, dict[str, Any]]:
        organized = build_library_layout(config, files)
        return self.native_parquet_table_layouts(
            {
                table: file
                for table, file in files.items()
                if table not in organized
                or (config.row_group_size == PARQUET_ROW_GROUP_ROWS and "partition_by" not in organized[table])
            }
        )

    def native_organization_schemas(self) -> Mapping[str, Mapping[str, Any]] | None:
        return getattr(self, "schemas", None)

    def validate_native_organization(
        self,
        schemas: Mapping[str, Mapping[str, Any]] | None = None,
        tables: Collection[str] | None = None,
    ) -> Any | None:
        config = getattr(self, "_data_organization_config", None)
        if config is None:
            return self.native_organization_config()
        if schemas is None:
            schemas = self.native_organization_schemas()
        if schemas is None:
            raise DatagenBackendError("No schema available for requested data organization")
        resolved = config.resolved(schemas, tables)
        if resolved.output_format == "delta":
            resolved.converted_tables = self._time_tables()
        if tables is None:
            self._data_organization_config = resolved
        return resolved

    def _native_layout(self, tables: Iterable[str], *, config: Any | None = None) -> dict[str, Any] | None:
        config = config if config is not None else self.native_organization_config()
        if config is None:
            return None
        layout = {}
        for table in tables:
            sort = config.get_sort_columns_for_table(table)
            partition = config.get_partition_columns_for_table(table)
            cluster = config.get_cluster_columns_for_table(table)
            if sort or partition or cluster or _written_unorganized(config, table):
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
            **({"parts": config.parts} if config.parts != 1 else {}),
            "row_group_size": config.row_group_size,
        }

    def native_parts(self) -> int:
        config = self.native_organization_config()
        if config is not None:
            return 1 if getattr(config, "has_sorting", True) else config.parts
        return self._default_text_parts() if self.native_table_format() == "tbl" else 1

    def _default_text_parts(self) -> int:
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
        try:
            paths = [manifest_entry_path(local_dir, dict(entry)) for entry in fmt_entries]
        except ValueError:
            return False
        if output_format in OPEN_TABLE_FORMATS:
            expected_digest = expected_hash.rsplit(":", 1)[-1]
            for entry, table_dir in zip(fmt_entries, paths, strict=True):
                if not table_dir.exists():
                    return False
                if open_table_commit_digest(output_format, table_dir) != expected_digest:
                    return False
                files = (entry.get("metadata") or {}).get("files")
                if not files or not is_table_location(output_format, table_dir):
                    return False
                if any(not _matches_recorded_size(table_dir / file["path"], file["bytes"]) for file in files):
                    return False
            return True
        return all(
            entry.get("metadata", {}).get("layout_hash") == expected_hash
            and _matches_recorded_size(path, entry["size_bytes"])
            for entry, path in zip(fmt_entries, paths, strict=True)
        )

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
            return manifest.get("data_organization") is None and not data_organization_in_effect(self)
        self.validate_native_organization()
        assembled = "part_set" in manifest and getattr(self, "_data_organization_config", None) is None
        if assembled:
            expected_layout = None
        else:
            config = self.native_organization_config()
            recorded_tables = (manifest.get("data_organization") or {}).get("tables", {})
            if isinstance(config, OpenTableOutput) and config.output_format == "iceberg":
                time_tables = self._time_tables()
                if time_tables.isdisjoint(recorded_tables):
                    config = replace(config, converted_tables=time_tables)
            elif config is not None and not isinstance(config, OpenTableOutput):
                unorganized = frozenset(
                    table for table in manifest.get("tables", {}) if _written_unorganized(config, table)
                )
                if unorganized.isdisjoint(recorded_tables):
                    config = replace(config, converted_tables=config.converted_tables | unorganized)
            expected_layout = self._native_layout(manifest.get("tables", {}), config=config)
        layout_matches = manifest.get("data_organization") == expected_layout
        parts_match = assembled or manifest.get("native_parts", 1) == self.native_parts()
        if not (layout_matches and parts_match):
            return False
        if not manifest_matches_plain_output(manifest, self.native_table_format(), self.native_parquet_codec()):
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
        plain_parquet = self.native_table_format() == "parquet"
        if layout is None:
            count = self.native_parts()
            parts = {"native_parts": count} if count > 1 else {}
            if not plain_parquet:
                return ["tbl"], parts
            writer = next((part.parquet_writer for file in generation.files.values() for part in file.parts), None)
            if writer is None:
                raise DatagenBackendError("benchbox-datagen did not report the Parquet writer of the generated files.")
            table_layouts = self.native_parquet_table_layouts(generation.files)
            return ["parquet"], {
                **parts,
                "parquet_writer": writer,
                "parquet_row_group_size": PARQUET_ROW_GROUP_ROWS,
                "parquet_compression": self.native_parquet_codec(),
                **({"parquet_table_layouts": table_layouts} if table_layouts else {}),
            }
        layout_hashes: dict[str, str] = {}
        output_format = layout["format"]
        for table, file in generation.files.items():
            if file.layout_hash is None:
                continue
            if output_format in OPEN_TABLE_FORMATS:
                commit_digest = open_table_commit_digest(output_format, file.path)
                if commit_digest is not None:
                    layout_hashes[table] = f"{file.layout_hash}:{commit_digest}"
            else:
                layout_hashes[table] = file.layout_hash
        if not layout_requested(layout):
            return [output_format], {"data_organization": layout, "layout_hashes": layout_hashes}
        parquet_writer: str | None = None
        table_layouts: dict[str, dict[str, Any]] = {}
        if output_format == "parquet":
            parquet_writer = next(
                (part.parquet_writer for table in layout["tables"] for part in generation.files[table].parts), None
            )
            table_layouts = self._organized_parquet_table_layouts(
                generation.files, config if config is not None else self._data_organization_config
            )
        identity_configuration = {
            **(configuration or {}),
            "data_organization": layout,
        }
        layouts_metadata = {"parquet_table_layouts": table_layouts} if table_layouts else {}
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
            **layouts_metadata,
            **(
                {
                    "parquet_writer": parquet_writer,
                    "parquet_data_generation_identity_hash": compute_datagen_identity_hash(
                        benchmark,
                        scale_factor=scale,
                        backend=NATIVE_BACKEND_NAME,
                        backend_version=generation.version,
                        configuration={**identity_configuration, **layouts_metadata},
                        parquet_writer=parquet_writer,
                        parquet_row_group_size=layout["row_group_size"],
                        output_stamp=generation.output_stamp or None,
                    ),
                }
                if output_format == "parquet" and parquet_writer is not None
                else {}
            ),
        }

    def _native_table_paths_from_manifest(
        self, output_dir: Path, manifest: dict[str, Any] | None = None, *, acquire_leases: bool = True
    ) -> dict[str, Path | list[Path]] | None:
        if not self.uses_native_datagen or (
            self.native_organization_config() is None and self.native_table_format() != "parquet"
        ):
            return None
        if manifest is None:
            manifest = load_manifest(output_dir / MANIFEST_FILENAME)
        if acquire_leases:
            hold_generations(self, output_dir, manifest)
        return {
            table: single_or_list([output_dir / entry["path"] for entry in entries])
            for table in manifest["tables"]
            if (entries := get_table_files(manifest, table))
        }

    def _organized_tables_present(self, output_dir: Path, tables: Iterable[str]) -> bool:
        recorded = self._native_table_paths_from_manifest(output_dir, acquire_leases=False) or {}
        return all(table in recorded and paths_exist(recorded[table]) for table in tables)

    @staticmethod
    @contextmanager
    def _native_organization_dir(target_dir: Path, output_format: str) -> Iterator[Path]:
        if output_format in ("tbl", "parquet"):
            yield target_dir
            return
        output_dir = target_dir / "organized" / output_format
        if output_format in ("delta", "iceberg"):
            output_dir.mkdir(parents=True, exist_ok=True)
            generation_dir = output_dir / f"tmp{uuid4().hex[:8]}"
            generation_dir.mkdir()
            try:
                yield generation_dir
            finally:
                if not any(generation_dir.iterdir()):
                    generation_dir.rmdir()
        else:
            yield output_dir

    def _add_native_manifest_entry(
        self,
        manifest: DataGenerationManifest,
        table: str,
        file: NativeTableFile,
        output_format: str,
        source_metadata: Mapping[str, Any] | None = None,
        *,
        config: Any | None = None,
    ) -> None:
        config = config if config is not None else self.native_organization_config()
        is_organized = config is not None and bool(build_library_layout(config, [table]))
        if not is_organized:
            codec = self.native_parquet_codec() if self.native_table_format() == "parquet" else None
            for index, part in enumerate(file.parts):
                if codec is not None:
                    source_metadata = self.native_parquet_table_layouts({table: part}).get(table)
                elif index == 1 and source_metadata and source_metadata.get("csv_has_header"):
                    source_metadata = {**source_metadata, "csv_has_header": False}
                add_native_file_entry(manifest, table, part, metadata=source_metadata, parquet_codec=codec)
            return
        assert config is not None
        if not isinstance(file.layout_hash, str) or not file.layout_hash:
            raise DatagenBackendError(f"Organized table '{table}' is missing its required layout_hash stamp.")
        if output_format == "parquet":
            for part in file.parts:
                layouts = self._organized_parquet_table_layouts({table: part}, config)
                metadata = {
                    "parquet_writer": part.parquet_writer,
                    "layout_hash": file.layout_hash,
                    "row_group_size": config.row_group_size,
                    "row_groups": part.row_groups,
                    "compression": config.compression,
                    **layouts.get(table, {}),
                }
                manifest.add_entry(
                    table,
                    part.path,
                    row_count=part.rows,
                    size_bytes=part.size_bytes,
                    format="parquet",
                    sha256=part.sha256,
                    metadata=metadata,
                )
        else:
            manifest.add_entry(
                table,
                file.path,
                row_count=file.rows,
                size_bytes=compute_entry_size(file.path),
                format=output_format,
                metadata={
                    "layout_hash": file.layout_hash,
                    "compression": config.compression,
                    "table_version": file.table_version,
                    "files": [dict(data_file) for data_file in file.data_files],
                },
                sha256=directory_sha256(file.path, {f["path"]: f["sha256"] for f in file.data_files}),
            )


def paths_exist(paths: Path | list[Path]) -> bool:
    return all(path.exists() for path in (paths if isinstance(paths, list) else [paths]))


def single_or_list(paths: Path | list[Path]) -> Path | list[Path]:
    return paths[0] if isinstance(paths, list) and len(paths) == 1 else paths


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
) -> dict[str, Path | list[Path]]:
    selected = None
    if tables is not None:
        requested = set(tables)
        if unknown := requested.difference(schemas):
            raise DatagenBackendError(f"Unknown {label} tables: {sorted(unknown)}")
        if len(requested) != len(schemas):
            selected = [table for table in schemas if table in requested]
    config = generator.validate_native_organization(schemas, selected)
    required_rows = {table: rows for table, rows in expected_rows.items() if selected is None or table in selected}
    output_format = config.output_format if config is not None else "tbl"
    with dataset_lock(output_dir):
        with generator._native_organization_dir(output_dir, output_format) as organization_dir:
            generation, raw_paths = write_native_organized_tables(
                NativeLibraryRequest(
                    benchmark,
                    generator.scale_factor,
                    options,
                    seed,
                    generator.native_table_format(),
                    generator.native_compression(),
                    before_publish=getattr(generator, "native_before_publish", None),
                    before_unlink=getattr(generator, "native_before_unlink", None),
                ),
                output_dir,
                config=config,
                all_tables=list(schemas),
                tables=selected,
                parts=generator.native_parts(),
                organization_dir=organization_dir,
                organization_identity=generator._native_layout(selected or list(schemas), config=config),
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
        formats, layout_metadata = generator._native_layout_metadata(
            benchmark, generator.scale_factor, generation, identity_configuration, config=config
        )
        manifest = DataGenerationManifest(
            output_dir=output_dir,
            benchmark=benchmark,
            scale_factor=generator.scale_factor,
            compression=resolve_compression_metadata(generator),
            extra_metadata={
                "row_counts_source": "measured",
                **dict(getattr(generator, "extra_manifest_metadata", None) or {}),
                **({"native_table_selection": selected} if selected is not None else {}),
                **native_source_metadata(
                    benchmark,
                    generator.scale_factor,
                    generation.version,
                    generation.output_stamp,
                    identity_configuration,
                    options_in_identity=generator.native_options_in_identity,
                ),
                **layout_metadata,
            },
            formats=formats,
            generator_backend=NATIVE_BACKEND_NAME,
            generator_backend_version=generation.version,
            parquet_writer=layout_metadata.get("parquet_writer"),
            parquet_row_group_size=(
                layout_metadata.get("data_organization", {}).get("row_group_size") if formats == ["parquet"] else None
            ),
        )
        for table, table_file in generation.files.items():
            generator._add_native_manifest_entry(manifest, table, table_file, formats[0], entry_metadata, config=config)
        require_manifest_files(manifest.file_counts()[1], label=label, output_dir=output_dir)
        manifest.write()
        generator._generation_leases = generation.leases
    return {table: single_or_list(p) for table, p in raw_paths.items()}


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


_UNBOUND = object()


def _apply_binding(
    target: Any, bound: BoundDatagenBackend, seen: set[int], undo: list[tuple[Any, Any]] | None = None
) -> None:
    if target is None or id(target) in seen:
        return
    seen.add(id(target))
    if undo is not None:
        undo.append((target, getattr(target, "__dict__", {}).get("datagen_binding", _UNBOUND)))
    target.datagen_binding = bound
    for name in _BINDING_COMPONENTS:
        _apply_binding(_instance_component(target, name), bound, seen, undo)


@contextmanager
def recorded_parquet_output(benchmark: Any, manifest: Mapping[str, Any]) -> Iterator[None]:
    codec = manifest.get("parquet_compression")
    bound = resolve_bound_backend(benchmark)
    if not isinstance(codec, str) or not bound.is_native or bound.table_format is not None:
        yield
        return
    undo: list[tuple[Any, Any]] = []
    recorded = replace(bound, table_format="parquet", parquet_codec=codec)
    seen: set[int] = set()
    for target in (benchmark, getattr(benchmark, "__dict__", {}).get("_impl")):
        _apply_binding(target, recorded, seen, undo)
    try:
        yield
    finally:
        for target, previous in reversed(undo):
            if previous is _UNBOUND:
                target.__dict__.pop("datagen_binding", None)
            else:
                target.datagen_binding = previous


def inherit_datagen_binding(child: Any, parent: Any) -> Any:
    bound = getattr(parent, "datagen_binding", None)
    if isinstance(bound, BoundDatagenBackend) and bound.name is not None:
        _apply_binding(child, bound, set())
    return child


def bind_native_output(benchmark: Any, table_format: str, codec: str) -> None:
    bound = resolve_bound_backend(benchmark)
    output = replace(bound, name=bound.name or "legacy", table_format=table_format, parquet_codec=codec)
    seen: set[int] = set()
    for target in (benchmark, benchmark.__dict__.get("_impl")):
        _apply_binding(target, output, seen)


def bind_datagen_backend(
    benchmark: Any,
    backend: str,
    version: str | None,
    *,
    table_format: str | None = None,
    parquet_codec: str | None = None,
) -> None:
    implementation = benchmark.__dict__.get("_impl")
    bound = BoundDatagenBackend(backend, version, table_format=table_format, parquet_codec=parquet_codec)
    seen: set[int] = set()
    for target in (benchmark, implementation):
        _apply_binding(target, bound, seen)


DATA_ORGANIZATION_ENV = "BENCHBOX_DATA_ORGANIZATION_CONFIG_JSON"


def _environment_data_organization_in_effect() -> bool:
    return bool(os.getenv(DATA_ORGANIZATION_ENV))


def table_path_strings(table_paths: Mapping[str, Any]) -> dict[str, str | list[str]]:
    return {
        table: [str(path) for path in paths] if isinstance(paths, list) else str(paths)
        for table, paths in table_paths.items()
    }


def generate_recorded_data(generator: Any, tables: list[str] | None) -> dict[str, str | list[str]]:
    generator.refuse_legacy_organization()
    table_paths = generator._handle_cloud_or_local_generation(
        generator.output_dir,
        lambda output_dir: generator._generate_data_local(output_dir, tables),
        False,
    )
    if not generator.uses_native_datagen:
        generator._write_manifest(table_paths)
    return table_path_strings(table_paths)


def _organization_components(benchmark: Any) -> tuple[Any, ...]:
    generator = _instance_component(benchmark, "data_generator")
    return (
        benchmark,
        generator,
        _instance_component(generator, "tpch_generator"),
        _instance_component(benchmark, "_tpch_generator"),
        _instance_component(benchmark, "_data_generator"),
    )


def native_organization_configs(benchmark: Any) -> Iterator[Any]:
    for component in _organization_components(benchmark):
        config = _instance_component(component, "_data_organization_config")
        if config is not None:
            yield config


def data_organization_in_effect(benchmark: Any) -> bool:
    return _environment_data_organization_in_effect() or next(native_organization_configs(benchmark), None) is not None


def requested_open_table_format(benchmark: Any) -> str | None:
    environment = os.getenv(DATA_ORGANIZATION_ENV)
    formats = [json.loads(environment).get("output_format")] if environment else []
    for target in (benchmark, _instance_component(benchmark, "_impl")):
        for component in _organization_components(target):
            formats.append(getattr(_instance_component(component, "_data_organization_config"), "output_format", None))
    return next((name for name in formats if name in OPEN_TABLE_FORMATS), None)


def requested_layouts(benchmark: Any) -> Iterator[Any]:
    for target in (benchmark, _instance_component(benchmark, "_impl")):
        yield from native_organization_configs(target)
    environment = os.getenv(DATA_ORGANIZATION_ENV)
    yield json.loads(environment) if environment else None


def bind_requested_output(benchmark: Any, name: str, options: Mapping[str, Any], scale_factor: float) -> None:
    bound = resolve_bound_backend(benchmark)
    if bound.name is None and name not in NATIVE_SOURCE_BENCHMARKS:
        return
    request = native_output_request(name, options, scale_factor=scale_factor, include_synthetic_fallback=True)
    if request is not None:
        bind_native_output(benchmark, *request)
    elif bound.table_format is not None:
        bind_datagen_backend(benchmark, bound.name, bound.version)


def validate_generation_layout(benchmark: Any) -> None:
    implementation = _instance_component(benchmark, "_impl") or benchmark
    validate_source = getattr(type(implementation), "_validate_source_layout", None)
    if validate_source is not None and (
        data_organization_in_effect(implementation)
        or _instance_component(implementation, "_data_organization") is not None
    ):
        validate_source(implementation)
        return
    for component in _organization_components(implementation):
        if (
            isinstance(component, NativeDatagenMixin)
            and _instance_component(component, "_data_organization_config") is not None
        ):
            component.validate_native_organization()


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
    "table_path_strings",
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
    "bind_native_output",
    "binding_plain_output",
    "build_library_layout",
    "manifest_matches_plain_output",
    "native_output_request",
    "recorded_parquet_output",
    "validate_native_parquet_request",
    "validate_parquet_codec",
    "vector_row_group_layout",
    "load_benchbox_datagen",
    "paths_exist",
    "read_parquet_writer",
    "single_or_list",
    "supports_source_parts",
    "write_native_obt",
    "write_native_organized_tables",
    "generate_native_benchmark_tables",
    "generate_recorded_data",
    "write_native_tables",
]
