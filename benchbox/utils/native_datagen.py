from __future__ import annotations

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
NATIVE_ORGANIZATION_VERSION = 2
ORGANIZED_PARQUET_WRITER = "pyarrow-organized-v2"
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
) -> NativeGeneration:
    benchmark_key = benchmark.strip().lower()
    validate_native_scale(benchmark_key, scale_factor)
    require_writable_dataset(output_dir)
    module = load_benchbox_datagen()
    output_stamp = new_output_stamp(benchmark_key, float(scale_factor))
    output_dir.mkdir(parents=True, exist_ok=True)
    library_options: dict[str, Any] = {"options": dict(options)} if options else {}
    if seed is not None:
        library_options["seed"] = seed
    if tables is not None:
        library_options["tables"] = list(tables)
    selected_parts = tuple(sorted(set(parts.selected))) if isinstance(parts, PartRequest) else None
    parts = parts.count if isinstance(parts, PartRequest) else parts
    if selected_parts is not None and table_format != "tbl":
        raise DatagenBackendError(f"Part selection requires the delimited format, not {table_format!r}")
    stats = module.write_tables(
        benchmark_key,
        float(scale_factor),
        output_dir,
        format=table_format,
        compression=compression,
        threads=threads,
        **({"parts": parts} if table_format == "tbl" and parts > 1 else {}),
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
        grouped.setdefault(stat.table, []).append((shard, NativeTableFile(path, stat.rows, stat.bytes)))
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
    ) -> None:
        config = getattr(self, "_data_organization_config", None)
        schemas = self.native_organization_schemas() if schemas is None else schemas
        if config is None or schemas is None:
            return
        from benchbox.core.data_organization.validation import resolve_data_organization

        self._data_organization_config = resolve_data_organization(config, schemas, tables)

    def _native_layout(self, tables: Iterable[str]) -> dict[str, Any] | None:
        config = getattr(self, "_data_organization_config", None)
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
            **({"row_group_size": config.row_group_size} if config.output_format == "parquet" else {}),
        }

    def native_parts(self) -> int:
        return 1

    def manifest_matches_datagen_identity(self, manifest: dict[str, Any]) -> bool:
        if not self.uses_native_datagen:
            return manifest.get("data_organization") is None
        self.validate_native_organization()
        layout_matches = manifest.get("data_organization") == self._native_layout(manifest.get("tables", {}))
        parts_match = "part_set" in manifest or manifest.get("native_parts", 1) == self.native_parts()
        return layout_matches and parts_match

    def _native_layout_metadata(
        self,
        benchmark: str,
        scale: float,
        generation: NativeGeneration,
        configuration: Mapping[str, Any] | None = None,
    ) -> tuple[list[str], dict[str, Any]]:
        layout = self._native_layout(generation.files)
        if layout is None:
            return ["tbl"], {}
        identity_configuration = {**(configuration or {}), "data_organization": layout}
        identity = compute_datagen_identity_hash(
            benchmark,
            scale_factor=scale,
            backend=NATIVE_BACKEND_NAME,
            backend_version=generation.version,
            configuration=identity_configuration,
            output_stamp=generation.output_stamp or None,
        )
        output_format = layout["format"]
        return [output_format], {
            "data_organization": layout,
            "data_generation_identity_hash": identity,
            **(
                {
                    "parquet_writer": ORGANIZED_PARQUET_WRITER,
                    "parquet_data_generation_identity_hash": compute_datagen_identity_hash(
                        benchmark,
                        scale_factor=scale,
                        backend=NATIVE_BACKEND_NAME,
                        backend_version=generation.version,
                        configuration=identity_configuration,
                        parquet_writer=ORGANIZED_PARQUET_WRITER,
                        parquet_row_group_size=layout["row_group_size"],
                        output_stamp=generation.output_stamp or None,
                    ),
                }
                if output_format == "parquet"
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
        if output_format == "parquet":
            yield target_dir
            return
        output_dir = target_dir / "organized" / output_format
        if output_format == "iceberg":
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
    ) -> None:
        if output == file.path:
            for part in file.parts:
                manifest.add_entry(
                    table,
                    part.path,
                    row_count=part.rows,
                    size_bytes=part.size_bytes,
                    metadata=dict(source_metadata) if source_metadata else None,
                )
        else:
            metadata = None
            if output_format == "parquet":
                import pyarrow.parquet as pq

                parquet = pq.read_metadata(output)
                config = getattr(self, "_data_organization_config", None)
                assert config is not None
                metadata = {
                    "parquet_writer": (parquet.metadata or {})[PARQUET_WRITER_METADATA_KEY].decode(),
                    "row_group_size": config.row_group_size,
                    "row_groups": parquet.num_row_groups,
                    "compression": config.compression,
                }
            manifest.add_entry(
                table,
                output,
                row_count=file.rows,
                size_bytes=compute_entry_size(output),
                format=output_format,
                metadata=metadata,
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
    selected = None if tables is None else [table for table in schemas if table in set(tables)]
    if selected is not None and set(selected) != set(tables):
        raise DatagenBackendError(f"Unknown {label} tables: {sorted(set(tables) - set(selected))}")
    if selected is not None and len(selected) == len(schemas):
        selected = None
    generator.validate_native_organization(schemas, selected)
    required_rows = {table: rows for table, rows in expected_rows.items() if selected is None or table in selected}
    require_writable_dataset(output_dir)
    (output_dir / MANIFEST_FILENAME).unlink(missing_ok=True)
    generation = write_native_tables(
        benchmark,
        generator.scale_factor,
        output_dir,
        compression=generator.native_compression(),
        options=options,
        seed=seed,
        tables=selected,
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
        benchmark, generator.scale_factor, generation, identity_configuration
    )
    paths = {table: file.path for table, file in generation.files.items()}
    if layout_metadata:
        with generator._native_organization_dir(output_dir, formats[0]) as organization_dir:
            paths = generator._organize_native_tables(
                organization_dir,
                generation,
                schemas,
                NativeLibraryRequest(benchmark, generator.scale_factor, options, seed),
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
        generator._add_native_manifest_entry(manifest, table, table_file, paths[table], formats[0], entry_metadata)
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
    "PARQUET_ROW_GROUP_ROWS",
    "PARQUET_WRITER_METADATA_KEY",
    "NativeDatagenMixin",
    "NativeGeneration",
    "NativeLibraryRequest",
    "NativeObtGeneration",
    "NativeTableFile",
    "load_benchbox_datagen",
    "read_parquet_writer",
    "write_native_obt",
    "generate_native_benchmark_tables",
    "write_native_tables",
]
