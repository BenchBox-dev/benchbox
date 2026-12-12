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

if TYPE_CHECKING:
    import pyarrow as pa

    from benchbox.core.data_organization.sorting import SortedParquetWriter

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
PARQUET_ROW_GROUP_BYTES = 256 * 1024 * 1024


@dataclass(frozen=True)
class NativeTableFile:
    path: Path
    rows: int
    size_bytes: int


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
        **library_options,
    )
    files: dict[str, NativeTableFile] = {}
    for stat in stats:
        path = Path(stat.path)
        if table_format == "tbl":
            plain = strip_compression_suffix(path)
            target = plain.with_suffix(DELIMITED_EXTENSIONS[benchmark_key])
            if plain != path:
                target = target.with_name(target.name + path.suffix)
            if target != path:
                path = path.replace(target)
            plain_target = strip_compression_suffix(path)
            for stale in (
                plain_target,
                *(plain_target.with_name(plain_target.name + ext) for ext in COMPRESSION_EXTENSIONS),
            ):
                if stale != path:
                    stale.unlink(missing_ok=True)
        files[stat.table] = NativeTableFile(path=path, rows=stat.rows, size_bytes=stat.bytes)
    return NativeGeneration(version=str(module.__version__), files=files)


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
    _legacy_organized_formats = frozenset({"parquet"})
    native_options_in_identity = False
    native_organized_parquet_source = False

    def native_compression(self) -> dict[str, Any] | None:
        if not self.should_use_compression() or getattr(self, "_data_organization_config", None) is not None:
            return None
        return {"codec": self.compression_type, "level": self.get_compressor().level}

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
            **(
                {"row_group_target_bytes": PARQUET_ROW_GROUP_BYTES}
                if config.output_format == "parquet" and config.caps_parquet_row_group_bytes
                else {}
            ),
            **(
                {"source_format": "parquet", "decoded_width_bounds": True}
                if config.output_format == "parquet"
                and self.native_organized_parquet_source
                and self.uses_native_datagen
                else {}
            ),
        }

    def manifest_matches_datagen_identity(self, manifest: dict[str, Any]) -> bool:
        layout = self._native_layout(manifest.get("tables", {}))
        expected_layout = (
            layout
            if self.uses_native_datagen or (layout and layout["format"] in self._legacy_organized_formats)
            else None
        )
        if manifest.get("data_organization") != expected_layout:
            return False
        if self.uses_native_datagen or expected_layout is None:
            return True
        if manifest.get("version") != 2:
            return False
        output_format = expected_layout["format"]
        for table in expected_layout["tables"]:
            entries = get_table_files(manifest, table, output_format)
            if not entries:
                return False
            if output_format == "parquet":
                if not all(entry.get("metadata", {}).get("parquet_writer") for entry in entries):
                    return False
            elif not all(
                entry.get("is_directory") is True
                and (
                    output_format != "iceberg"
                    or (
                        isinstance(path := entry.get("path"), str)
                        and len(parts := Path(path).parts) == 4
                        and parts[:2] == ("organized", "iceberg")
                    )
                )
                for entry in entries
            ):
                return False
        return True

    def _legacy_layout_metadata(
        self, benchmark: str, table_paths: Mapping[str, Path | list[Path]], *, output_format: str = "parquet"
    ) -> dict[str, Any]:
        def matches(path: Path) -> bool:
            return path.suffix == ".parquet" if output_format == "parquet" else path.is_dir()

        organized_tables = (
            table
            for table, paths in table_paths.items()
            if (matches(paths) if isinstance(paths, Path) else bool(paths) and all(matches(path) for path in paths))
        )
        layout = self._native_layout(organized_tables)
        if layout is None or layout["format"] != output_format:
            return {}
        configuration = {"data_organization": layout}
        return {
            **configuration,
            "data_generation_identity_hash": compute_datagen_identity_hash(
                benchmark, configuration, scale_factor=self.scale_factor, backend="legacy"
            ),
        }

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

    @contextmanager
    def _legacy_organization_dir(self, target_dir: Path) -> Iterator[Path]:
        config = self._data_organization_config
        assert config is not None
        if config.output_format == "iceberg":
            with self._native_organization_dir(target_dir, "iceberg") as path:
                yield path
        else:
            yield target_dir

    def _organization_writer(self, lake_rows: dict[Path, int] | None) -> SortedParquetWriter:
        from benchbox.core.data_organization.sorting import SortedParquetWriter

        config = self._data_organization_config
        schema_registry = self._build_schema_registry()
        if lake_rows is None or config.output_format == "parquet":
            return SortedParquetWriter(config, schema_registry)

        class LakeWriter(SortedParquetWriter):
            def _write_table(self, table_name: str, arrow_table: pa.Table, output_dir: Path) -> Path:
                path = super()._write_table(table_name, arrow_table, output_dir)
                lake_rows[path] = arrow_table.num_rows
                return path

        return LakeWriter(config, schema_registry)

    def _organized_parquet_entry_metadata(self, footer: Any) -> dict[str, Any]:
        config = getattr(self, "_data_organization_config", None)
        assert config is not None
        return {
            "parquet_writer": (footer.metadata or {})[PARQUET_WRITER_METADATA_KEY].decode(),
            "row_group_size": max(
                (footer.row_group(index).num_rows for index in range(footer.num_row_groups)), default=0
            ),
            "row_groups": footer.num_row_groups,
            "compression": config.compression,
        }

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
            manifest.add_entry(
                table,
                output,
                row_count=file.rows,
                size_bytes=file.size_bytes,
                metadata=dict(source_metadata) if source_metadata else None,
            )
        else:
            metadata = None
            if output_format == "parquet":
                import pyarrow.parquet as pq

                metadata = self._organized_parquet_entry_metadata(pq.read_metadata(output))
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
    "NativeTableFile",
    "load_benchbox_datagen",
    "read_parquet_writer",
    "write_native_obt",
    "generate_native_benchmark_tables",
    "write_native_tables",
]
