from __future__ import annotations

import json
import os
import shutil
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import mkdtemp
from types import ModuleType
from typing import Any

from benchbox.utils.data_validation import BenchmarkDataValidator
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
from benchbox.utils.datagen_manifest import (
    MANIFEST_FILENAME,
    DataGenerationManifest,
    compute_entry_size,
    manifest_matches_compression,
    require_manifest_files,
    resolve_compression_metadata,
)
from benchbox.utils.datagen_version import compute_datagen_identity_hash, manifest_datagen_is_current
from benchbox.utils.file_format import COMPRESSION_EXTENSIONS, detect_compression, strip_compression_suffix
from benchbox.utils.generation_marker import generation_in_progress
from benchbox.utils.table_inventory import TableInventory, table_inventory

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
class NativeTableFile:
    path: Path
    rows: int
    size_bytes: int


@dataclass(frozen=True)
class NativeTable:
    parts: tuple[NativeTableFile, ...]

    @property
    def path(self) -> Path:
        return self.parts[0].path

    @property
    def paths(self) -> list[Path]:
        return [part.path for part in self.parts]

    @property
    def rows(self) -> int:
        return sum(part.rows for part in self.parts)

    @property
    def size_bytes(self) -> int:
        return sum(part.size_bytes for part in self.parts)


@dataclass(frozen=True)
class NativeLibraryRequest:
    benchmark: str
    scale_factor: float
    options: Mapping[str, bool | float | int | str] | None = None
    seed: int | None = None


@dataclass(frozen=True)
class NativeGeneration:
    version: str
    files: dict[str, NativeTable]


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
    parts: int = 1,
) -> NativeGeneration:
    benchmark_key = benchmark.strip().lower()
    validate_native_scale(benchmark_key, scale_factor)
    module = load_benchbox_datagen()
    output_dir.mkdir(parents=True, exist_ok=True)
    library_options: dict[str, Any] = {"options": dict(options)} if options else {}
    if seed is not None:
        library_options["seed"] = seed
    if tables is not None:
        library_options["tables"] = list(tables)
    stats = module.write_tables(
        benchmark_key,
        float(scale_factor),
        output_dir,
        format=table_format,
        compression=compression,
        threads=threads,
        parts=parts,
        **library_options,
    )
    table_parts: dict[str, list[NativeTableFile]] = {}
    for stat in stats:
        path = Path(stat.path)
        if table_format == "tbl":
            target = _delimited_target(path, DELIMITED_EXTENSIONS[benchmark_key])
            if target != path:
                path = path.replace(target)
            plain_target = strip_compression_suffix(path)
            for stale in (
                plain_target,
                *(plain_target.with_name(plain_target.name + ext) for ext in COMPRESSION_EXTENSIONS),
            ):
                if stale != path:
                    stale.unlink(missing_ok=True)
        table_parts.setdefault(stat.table, []).append(NativeTableFile(path=path, rows=stat.rows, size_bytes=stat.bytes))
    return NativeGeneration(
        version=str(module.__version__),
        files={table: NativeTable(tuple(table_files)) for table, table_files in table_parts.items()},
    )


_TPCH_WHOLE_TABLES = frozenset({"nation", "region"})
_NATIVE_MULTIPART_BENCHMARKS = frozenset({"tpch", "tpch_skew", "tpcds"})


def _native_table_part_count(benchmark: str, table: str, parts: int, scales: Mapping[str, Any]) -> int:
    if benchmark == "tpcds":
        return parts if scales.get(table, {}).get("source_rows", 0) >= 1_000_000 else 1
    return 1 if table in _TPCH_WHOLE_TABLES else parts


def _native_table_scales(benchmark: str, scale: float, parts: int) -> Mapping[str, Any]:
    return load_benchbox_datagen().table_scales(benchmark, scale) if benchmark == "tpcds" and parts > 1 else {}


def native_raw_table_inventory(
    root: Path,
    manifest: dict[str, Any],
    table: str,
    *,
    expected_parts: int | None = None,
    configured_parts: int = 1,
) -> TableInventory:
    if table not in manifest.get("tables", {}):
        raise ValueError(f"Manifest has no native source table {table!r}")
    inventory = table_inventory(root, manifest, table, requested="tbl")
    benchmark = manifest.get("benchmark")
    if benchmark not in _NATIVE_MULTIPART_BENCHMARKS:
        return inventory
    if benchmark != "tpcds" and table in _TPCH_WHOLE_TABLES:
        expected_parts = 1
    basename = f"{table}{DELIMITED_EXTENSIONS[benchmark]}"
    names = [strip_compression_suffix(path).name for path in inventory.paths]
    recorded = manifest.get("parallel")
    if expected_parts is None and (configured_parts > 1 or recorded is not None):
        parts = configured_parts
        if configured_parts == 1:
            if type(recorded) is not int or recorded < 1:
                raise ValueError(f"Invalid native source part count: {recorded!r}")
            if names != [basename]:
                parts = recorded
        scales = _native_table_scales(benchmark, manifest.get("scale_factor", 1.0), parts)
        expected_parts = _native_table_part_count(benchmark, table, parts, scales)
    count = len(names)
    if expected_parts is not None and count != expected_parts:
        raise ValueError(f"Native source table {table!r} has {count} files; expected {expected_parts}")

    expected_names = [basename] if count == 1 else [f"{basename}.{i}" for i in range(1, count + 1)]
    if benchmark == "tpcds" and expected_names[0] not in names:
        expected_names = [f"{table}_{i}_{count}.dat" for i in range(1, count + 1)]
    if names == expected_names:
        return inventory
    by_name = {name: index for index, name in enumerate(names)}
    if by_name.keys() != set(expected_names):
        raise ValueError(f"Native source table {table!r} has an incomplete or invalid shard layout")
    return TableInventory(
        inventory.format,
        [inventory.entries[by_name[name]] for name in expected_names],
        [inventory.paths[by_name[name]] for name in expected_names],
    )


def clear_native_output_collisions(root: Path, benchmark: str, tables: Collection[str]) -> None:
    if not root.exists():
        return
    suffixes = {".tbl", DELIMITED_EXTENSIONS[benchmark]}
    empty_dirs = []
    for path in root.iterdir():
        if not path.is_symlink() and not path.is_dir():
            continue
        stem, dot, extension = strip_compression_suffix(path).name.partition(".")
        extension, index_dot, index = extension.partition(".")
        reserved = stem in tables and dot + extension in suffixes and (not index_dot or index.isdecimal())
        if not reserved and benchmark == "tpcds" and dot + extension == ".dat" and not index_dot:
            legacy = stem.rsplit("_", 2)
            reserved = len(legacy) == 3 and legacy[0] in tables and all(item.isdecimal() for item in legacy[1:])
        if reserved:
            if path.is_symlink() or next(path.iterdir(), None) is not None:
                raise IsADirectoryError(f"Cannot generate native {benchmark} data over directory {path}")
            empty_dirs.append(path)
    for path in empty_dirs:
        path.rmdir()


def _delimited_target(path: Path, extension: str) -> Path:
    plain = strip_compression_suffix(path)
    stem, dot, index = plain.name.rpartition(".")
    if dot and index.isdigit():
        target = plain.with_name(f"{Path(stem).with_suffix(extension).name}.{index}")
    else:
        target = plain.with_suffix(extension)
    return target.with_name(target.name + path.suffix) if plain != path else target


@dataclass(frozen=True)
class NativeObtGeneration:
    version: str
    files: list[NativeTableFile]
    manifest: Path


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
    return NativeObtGeneration(version=str(module.__version__), files=files, manifest=manifest_path)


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
    native_options_in_identity = False

    def native_compression(self) -> dict[str, Any] | None:
        if not self.should_use_compression() or getattr(self, "_data_organization_config", None) is not None:
            return None
        return {"codec": self.compression_type, "level": self.get_compressor().level}

    def _native_parts(self) -> int:
        parts = getattr(self, "parallel", 1)
        if type(parts) is not int or not 1 <= parts <= 64:
            raise ValueError(f"Parallel processes must be an integer between 1 and 64, got {parts!r}")
        return parts

    @staticmethod
    def _native_table_paths(table: NativeTable) -> Path | list[Path]:
        return table.path if len(table.parts) == 1 else table.paths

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
            "tables": layout,
            "format": config.output_format,
            "compression": config.compression,
            **({"row_group_size": config.row_group_size} if config.output_format == "parquet" else {}),
        }

    def _manifest_identity_matches(self, manifest: dict[str, Any]) -> bool:
        expected_layout = self._native_layout(manifest.get("tables", {})) if self.uses_native_datagen else None
        return manifest.get("data_organization") == expected_layout

    def manifest_matches_datagen_identity(self, manifest: dict[str, Any]) -> bool:
        if self.uses_native_datagen and manifest.get("benchmark") in _NATIVE_MULTIPART_BENCHMARKS:
            return self._native_manifest_inventory(Path(str(self.output_dir)), manifest) is not None
        return self._manifest_identity_matches(manifest)

    def _native_manifest_inventory(self, root: Path, manifest: dict[str, Any]) -> dict[str, TableInventory] | None:
        tables = manifest.get("tables", {})
        if not tables or not self._manifest_identity_matches(manifest):
            return None
        benchmark = manifest.get("benchmark")
        if manifest_backend_name(manifest.get("generator_backend")) == NATIVE_BACKEND_NAME:
            required = (
                BenchmarkDataValidator.TPCDS_TABLE_EXPECTATIONS
                if benchmark == "tpcds"
                else BenchmarkDataValidator.TPCH_TABLE_EXPECTATIONS
            )
            if not required.keys() <= tables.keys():
                return None
        parts = self._native_parts()
        scales = _native_table_scales(benchmark, self.scale_factor, parts)
        result = {}
        for table in tables:
            try:
                expected = _native_table_part_count(benchmark, table, parts, scales)
                _, result[table] = self._native_table_inventories(root, manifest, table, expected_parts=expected)
            except (KeyError, ValueError, OSError):
                return None
        return result

    def _native_table_inventories(
        self,
        root: Path,
        manifest: dict[str, Any],
        table: str,
        *,
        expected_parts: int | None = None,
        configured_parts: int = 1,
    ) -> tuple[TableInventory, TableInventory]:
        layout = manifest.get("data_organization") or {}
        organized = table in layout.get("tables", {})
        raw = native_raw_table_inventory(
            root,
            manifest,
            table,
            expected_parts=expected_parts,
            configured_parts=configured_parts,
        )
        codec = (self.native_compression() or {}).get("codec")
        if any(detect_compression(path) != codec for path in raw.paths):
            raise ValueError(f"Native source table {table!r} has unexpected compression")
        if not organized:
            return raw, raw
        fmt = layout["format"]
        artifact = table_inventory(root, manifest, table, requested=fmt, allow_directories=fmt in {"delta", "iceberg"})
        if len(artifact.paths) != 1:
            raise ValueError(f"Native source table {table!r} does not have exactly one organized artifact")
        organized_rows = artifact.entries[0].get("row_count")
        if (
            organized_rows is not None
            and all("row_count" in entry for entry in raw.entries)
            and sum(entry["row_count"] for entry in raw.entries) != organized_rows
        ):
            raise ValueError(f"Native source table {table!r} has inconsistent raw and organized row counts")
        return raw, artifact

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
                    ),
                }
                if output_format == "parquet"
                else {}
            ),
        }

    def _native_table_paths_from_manifest(self, output_dir: Path) -> dict[str, Path | list[Path]] | None:
        if not self.uses_native_datagen:
            return None
        try:
            manifest = json.loads((output_dir / MANIFEST_FILENAME).read_text(encoding="utf-8"))
            layout = manifest.get("data_organization") or {}
            organized = layout.get("tables", {})
            paths = {}
            for table in manifest["tables"]:
                fmt = layout["format"] if table in organized else "tbl"
                paths[table] = table_inventory(
                    output_dir, manifest, table, requested=fmt, allow_directories=fmt in {"delta", "iceberg"}
                ).value
            return paths
        except (KeyError, OSError, ValueError):
            return None

    def _reusable_native_tables(
        self, root: Path, benchmark: str, validator: BenchmarkDataValidator | None = None
    ) -> dict[str, TableInventory] | None:
        self._native_parts()
        if self.force_regenerate or generation_in_progress(root):
            return None
        try:
            manifest = json.loads((root / MANIFEST_FILENAME).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(manifest, dict):
            return None
        bound = resolve_bound_backend(self)
        if (
            manifest.get("benchmark") != benchmark
            or manifest.get("scale_factor") != self.scale_factor
            or (
                self._data_organization_config is None
                and not manifest_matches_compression(manifest, resolve_compression_metadata(self))
            )
            or not manifest_datagen_is_current(
                manifest, benchmark=benchmark, expected_backend=bound.name, expected_backend_version=bound.version
            )
        ):
            return None
        inventory = self._native_manifest_inventory(root, manifest)
        if inventory and validator:
            selected = {table: artifact.entries for table, artifact in inventory.items()}
            if not validator._validate_with_manifest(root, {**manifest, "tables": selected}).valid:
                return None
        return inventory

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
        file: NativeTable,
        output: Path | list[Path],
        output_format: str,
        source_metadata: Mapping[str, Any] | None = None,
    ) -> None:
        if isinstance(output, list):
            output = output[0]
        for part in file.parts:
            manifest.add_entry(
                table,
                part.path,
                row_count=part.rows,
                size_bytes=part.size_bytes,
                metadata=dict(source_metadata) if source_metadata else None,
            )
        if output != file.path:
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
    required_rows = {table: rows for table, rows in expected_rows.items() if selected is None or table in selected}
    clear_native_output_collisions(output_dir, benchmark, schemas.keys() if selected is None else selected)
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
            **(
                {
                    "data_generation_configuration": hashed_configuration,
                    "data_generation_identity_hash": compute_datagen_identity_hash(
                        benchmark,
                        hashed_configuration,
                        backend=NATIVE_BACKEND_NAME,
                        backend_version=generation.version,
                        scale_factor=generator.scale_factor,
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
    backend = get_default_datagen_backend(
        benchmark_key,
        scale_factor=getattr(benchmark, "scale_factor", None),
        data_organization=data_organization_in_effect(benchmark),
    )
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
    "NativeTable",
    "NativeTableFile",
    "load_benchbox_datagen",
    "native_raw_table_inventory",
    "read_parquet_writer",
    "write_native_obt",
    "generate_native_benchmark_tables",
    "write_native_tables",
]
