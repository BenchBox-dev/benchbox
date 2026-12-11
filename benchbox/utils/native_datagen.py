from __future__ import annotations

import json
import logging
import os
import shutil
from collections.abc import Collection, Iterable, Iterator, Mapping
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

if TYPE_CHECKING:
    import pyarrow as pa

    from benchbox.utils.format_converters.base import ConversionOptions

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
    compression: str | None = None,
    threads: int | None = None,
    options: Mapping[str, bool | float | int | str] | None = None,
    seed: int | None = None,
) -> NativeGeneration:
    benchmark_key = benchmark.strip().lower()
    validate_native_scale(benchmark_key, scale_factor)
    module = load_benchbox_datagen()
    output_dir.mkdir(parents=True, exist_ok=True)
    library_options: dict[str, Any] = {"options": dict(options)} if options else {}
    if seed is not None:
        library_options["seed"] = seed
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
            target = path.with_suffix(DELIMITED_EXTENSIONS[benchmark_key])
            if target != path:
                path = path.replace(target)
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
    def require_native_compatible_options(self) -> None:
        if self.should_use_compression():
            raise DatagenBackendError(
                "--datagen-backend native writes uncompressed delimited files; "
                "remove the compression setting or pass --datagen-backend legacy."
            )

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

    def manifest_matches_datagen_identity(self, manifest: dict[str, Any]) -> bool:
        expected_layout = self._native_layout(manifest.get("tables", {})) if self.uses_native_datagen else None
        return manifest.get("data_organization") == expected_layout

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

    def _finish_native_table(self, table_name: str, table: pa.Table) -> pa.Table:
        return table

    def _organize_native_tables(
        self,
        output_dir: Path,
        generation: NativeGeneration,
        schemas: Mapping[str, Mapping[str, Any]],
        source_options: ConversionOptions,
    ) -> dict[str, Path]:
        from benchbox.core.data_organization.sorting import SortedParquetWriter
        from benchbox.utils.format_converters.base import normalize_schema_columns

        config = getattr(self, "_data_organization_config", None)
        assert config is not None
        registry = {
            table: {"name": table, "columns": normalize_schema_columns(dict(schema))}
            for table, schema in schemas.items()
        }
        writer = SortedParquetWriter(
            config, schema_registry=registry, source_options=source_options, finish_table=self._finish_native_table
        )
        paths = {table: file.path for table, file in generation.files.items()}
        for table, file in generation.files.items():
            if (
                config.get_sort_columns_for_table(table)
                or config.get_partition_columns_for_table(table)
                or config.get_cluster_columns_for_table(table)
            ):
                paths[table] = writer.write_sorted_parquet(table, [file.path], output_dir)
        return paths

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


def native_generation_applies(generator: Any, tables: Collection[str] | None, all_tables: Collection[str]) -> bool:
    if not generator.uses_native_datagen:
        return False
    is_subset = tables is not None and set(tables) != set(all_tables)
    return not (is_subset and resolve_bound_backend(generator).is_default)


def native_source_options(entry_metadata: Mapping[str, Any] | None) -> ConversionOptions:
    from benchbox.utils.format_converters.base import ConversionOptions

    metadata = entry_metadata or {}
    return ConversionOptions(
        delimiter=metadata.get("csv_delimiter", "|"),
        has_header=metadata.get("csv_has_header", False),
        null_marker=metadata.get("csv_null_marker") or "",
    )


def generate_native_benchmark_tables(
    generator: Any,
    benchmark: str,
    output_dir: Path,
    *,
    label: str,
    all_tables: Collection[str],
    expected_rows: Mapping[str, int],
    schemas: Mapping[str, Mapping[str, Any]],
    tables: Collection[str] | None = None,
    options: Mapping[str, bool | float | int | str] | None = None,
    entry_metadata: Mapping[str, Any] | None = None,
    seed: int | None = None,
) -> dict[str, Path]:
    generator.require_native_compatible_options()
    if tables is not None and set(tables) != set(all_tables):
        raise DatagenBackendError(
            f"--datagen-backend native generates all {label} tables together; "
            "remove the table selection or pass --datagen-backend legacy."
        )
    (output_dir / MANIFEST_FILENAME).unlink(missing_ok=True)
    generation = write_native_tables(benchmark, generator.scale_factor, output_dir, options=options, seed=seed)
    generated = {table: table_file.rows for table, table_file in generation.files.items()}
    if generated != dict(expected_rows):
        raise DatagenBackendError(
            f"benchbox-datagen produced {label} row counts {generated} but the benchmark requires "
            f"{dict(expected_rows)} at scale factor {generator.scale_factor:g}"
        )
    identity_configuration = {
        **({"seed": seed} if seed is not None else {}),
        **({"options": dict(options)} if options else {}),
    }
    formats, layout_metadata = generator._native_layout_metadata(
        benchmark, generator.scale_factor, generation, identity_configuration
    )
    paths = {table: file.path for table, file in generation.files.items()}
    if layout_metadata:
        with generator._native_organization_dir(output_dir, formats[0]) as organization_dir:
            paths = generator._organize_native_tables(
                organization_dir, generation, schemas, native_source_options(entry_metadata)
            )
    manifest = DataGenerationManifest(
        output_dir=output_dir,
        benchmark=benchmark,
        scale_factor=generator.scale_factor,
        compression=resolve_compression_metadata(generator),
        extra_metadata={
            "row_counts_source": "measured",
            **({"native_options": dict(options)} if options else {}),
            **(
                {
                    "native_seed": seed,
                    "data_generation_identity_hash": compute_datagen_identity_hash(
                        benchmark,
                        {"seed": seed},
                        backend=NATIVE_BACKEND_NAME,
                        backend_version=generation.version,
                        scale_factor=generator.scale_factor,
                    ),
                }
                if seed is not None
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


def pop_data_organization_config(kwargs: dict[str, Any], logger_name: str) -> Any:
    from benchbox.core.data_organization.config import DataOrganizationConfig

    config = kwargs.pop("data_organization", None)
    if isinstance(config, dict):
        return DataOrganizationConfig.from_dict(config)
    if config is None and (raw_config := os.getenv(DATA_ORGANIZATION_ENV)):
        try:
            return DataOrganizationConfig.from_dict(json.loads(raw_config))
        except Exception as exc:
            logging.getLogger(logger_name).warning("Ignoring invalid %s: %s", DATA_ORGANIZATION_ENV, exc)
    return config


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


def settle_default_datagen_binding(
    benchmark: Any, generator: Any, generated: Collection[str], expected_tables: Collection[str]
) -> None:
    requested = resolve_bound_backend(generator)
    if requested.is_default:
        complete = set(generated) == set(expected_tables)
        benchmark.datagen_binding = requested if complete else BoundDatagenBackend("legacy")


def bind_default_datagen_backend(benchmark: Any, benchmark_key: str, *, compression: bool | None = None) -> None:
    generator = _instance_component(benchmark, "data_generator")
    backend = get_default_datagen_backend(
        benchmark_key,
        scale_factor=getattr(benchmark, "scale_factor", None),
        data_organization=data_organization_in_effect(benchmark),
        compression=(
            compression
            if compression is not None
            else bool(getattr(generator, "should_use_compression", lambda: False)())
        ),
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
    "native_source_options",
    "pop_data_organization_config",
    "DELIMITED_EXTENSIONS",
    "PARQUET_ROW_GROUP_ROWS",
    "PARQUET_WRITER_METADATA_KEY",
    "NativeDatagenMixin",
    "NativeGeneration",
    "NativeObtGeneration",
    "NativeTableFile",
    "load_benchbox_datagen",
    "read_parquet_writer",
    "write_native_obt",
    "settle_default_datagen_binding",
    "generate_native_benchmark_tables",
    "native_generation_applies",
    "write_native_tables",
]
