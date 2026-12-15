from __future__ import annotations

import os
import threading
from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from typing import Any

from benchbox.core.native_organization import generate_native_organized_parquet, pop_data_organization_config
from benchbox.utils.cloud_storage import CloudStorageGeneratorMixin, create_path_handler
from benchbox.utils.compression_mixin import CompressionMixin
from benchbox.utils.data_validation import (
    BenchmarkDataValidator,
    DataValidationResult,
    _invalid_manifest_shards,
    organized_artifact_sha256,
)
from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME, BoundDatagenBackend, resolve_bound_backend
from benchbox.utils.datagen_manifest import (
    MANIFEST_FILENAME,
    DataGenerationManifest,
    get_table_files,
    manifest_matches_compression,
    require_manifest_files,
    resolve_compression_metadata,
)
from benchbox.utils.file_format import detect_compression, is_tpc_format, strip_compression_suffix
from benchbox.utils.generation_marker import track_generation
from benchbox.utils.native_datagen import NativeDatagenMixin, NativeLibraryRequest, write_native_tables
from benchbox.utils.printing import emit

from ..compliance import TpcdsComplianceClass, validate_tpcds_scale
from .filesystem import FileArtifactMixin
from .runner import DsdgenRunnerMixin
from .streaming import StreamingGenerationMixin


class TPCDSDataGenerator(
    NativeDatagenMixin,
    CompressionMixin,
    CloudStorageGeneratorMixin,
    DsdgenRunnerMixin,
    StreamingGenerationMixin,
    FileArtifactMixin,
):
    _legacy_organized_formats = frozenset({"parquet", "delta", "iceberg"})

    def __init__(
        self,
        scale_factor: float = 1.0,
        output_dir: str | Path | None = None,
        verbose: int | bool = 0,
        quiet: bool = False,
        parallel: int = 1,
        force_regenerate: bool = False,
        *,
        native_organized_parquet_source: bool = False,
        **kwargs,
    ) -> None:
        self._data_organization_config = pop_data_organization_config(kwargs, __name__)
        self.native_organized_parquet_source = native_organized_parquet_source

        super().__init__(**kwargs)

        self.scale_factor = scale_factor
        self.output_dir = create_path_handler(output_dir) if output_dir else Path.cwd()
        if isinstance(verbose, bool):
            self.verbose_level = 1 if verbose else 0
        else:
            self.verbose_level = int(verbose or 0)
        self.verbose = self.verbose_level >= 1 and not quiet
        self.very_verbose = self.verbose_level >= 2 and not quiet
        self.quiet = bool(quiet)
        self.parallel = parallel
        self.force_regenerate = force_regenerate

        self.validator = BenchmarkDataValidator("tpcds", scale_factor)

        self._manifest_entries: dict[str, list[dict[str, str | int]]] = {}
        self._empty_shards: dict[str, list[str]] = {}
        self._manifest_lock = threading.Lock()

        self._package_root = self._package_root_dir()
        resolved_path = self.resolve_dsdgen_path()

        self.dsdgen_path = resolved_path or (self._package_root / "_sources/tpc-ds/tools")
        self.dsdgen_available = resolved_path is not None
        self._dsdgen_error: Exception | None = None

        self._validate_parameters()

        self.tools_dir = self.dsdgen_path

        try:
            self.dsdgen_exe = self._find_or_build_dsdgen()
            self.dsdgen_available = self.dsdgen_exe.exists()
        except (FileNotFoundError, RuntimeError, PermissionError) as exc:
            self.dsdgen_exe = None
            self.dsdgen_available = False
            self._dsdgen_error = exc

    def _validate_parameters(self) -> None:
        self.compliance_class: TpcdsComplianceClass = validate_tpcds_scale(self.scale_factor)

        if self.parallel < 1:
            raise ValueError(f"Parallel processes must be >= 1, got {self.parallel}")

        if self.parallel > 64:
            raise ValueError(f"Too many parallel processes {self.parallel} (max 64)")

    @classmethod
    def _package_root_dir(cls) -> Path:
        return Path(__file__).parent.parent.parent.parent.parent

    @classmethod
    def _candidate_dsdgen_paths(cls) -> Iterator[Path]:
        package_root = cls._package_root_dir()

        yield package_root / "_sources/tpc-ds/tools"

        yield Path(__file__).parent.parent / "_sources/tpc-ds/tools"

        try:
            import benchbox

            module_path = Path(benchbox.__file__).parent
            yield module_path / "_sources/tpc-ds/tools"
        except ImportError:
            return

    @classmethod
    def resolve_dsdgen_path(cls) -> Path | None:
        for candidate in cls._candidate_dsdgen_paths():
            if candidate.exists():
                return candidate
        return None

    def has_dsdgen_sources(self) -> bool:
        return self.dsdgen_available

    def _known_table_names(self) -> list[str]:
        from benchbox.core.tpcds.constants import TPCDS_TABLE_NAMES

        return [*TPCDS_TABLE_NAMES, "dbgen_version"]

    def _raise_missing_dsdgen(self) -> None:
        message = (
            "TPC-DS native tools are not bundled with this build. "
            "Install the TPC-DS toolkit and place the compiled binaries under "
            f"{self._package_root / '_sources/tpc-ds/tools'} or supply sample data."
        )
        if self._dsdgen_error:
            message += f" Details: {self._dsdgen_error}"
        raise RuntimeError(message)

    def _generate_local(self, output_dir: Path | None = None) -> dict[str, list[Path]]:
        target_dir = self._prepare_output_dir(output_dir)

        bound_backend = resolve_bound_backend(self)
        compression = resolve_compression_metadata(self)
        should_regenerate, validation_result = self.validator.should_regenerate_data(
            target_dir,
            self.force_regenerate,
            expected_backend=bound_backend.name,
            expected_backend_version=bound_backend.version,
            expected_compression=compression if self._data_organization_config is None else None,
        )

        manifest = None if should_regenerate else self.validator._read_manifest(target_dir)
        if manifest is not None and self.validator._manifest_matches_config(manifest):
            cached_paths = {
                table: [target_dir / entry["path"] for entry in get_table_files(manifest, table)]
                for table in manifest["tables"]
            }
            if validation_result.tables_validated.keys() <= cached_paths.keys():
                identity_matches = self.manifest_matches_datagen_identity(manifest)
                if bound_backend.is_native:
                    if identity_matches:
                        return cached_paths
                elif manifest.get("data_organization"):
                    if (
                        identity_matches
                        and manifest_matches_compression(manifest, compression)
                        and self._delimited_compression_matches(manifest, cached_paths, compression)
                    ):
                        return cached_paths
                elif self._delimited_compression_matches(manifest, cached_paths, compression):
                    if self._validated_delimited_sources(target_dir, manifest, cached_paths, validation_result):
                        if self.verbose:
                            emit(f"✅ Valid TPC-DS data found for scale factor {self.scale_factor}")
                            self.validator.print_validation_report(validation_result, verbose=False)
                            emit("   Skipping data generation")
                        if identity_matches:
                            return cached_paths
                        if self._data_organization_config is not None:
                            self._manifest_entries = {table: get_table_files(manifest, table) for table in cached_paths}
                            self._empty_shards = manifest.get("tpcds_empty_shards", {})
                            return self._apply_organization_to_existing(target_dir, cached_paths)

        self._log_regeneration_reason(validation_result)

        with track_generation(target_dir):
            prior = self.validator._read_manifest(target_dir)
            paths = self._regenerate(target_dir)
            self._retire_legacy_lake_directories(target_dir, prior, paths)
            return paths

    def _retire_legacy_lake_directories(
        self, root: Path, prior: dict[str, Any] | None, paths: dict[str, list[Path]]
    ) -> None:
        if not prior or prior.get("benchmark") != "tpcds":
            return
        archive = None
        for table in paths.keys() & set(self._known_table_names()):
            directory = root / table
            if directory.is_symlink() or not directory.is_dir() or directory in paths[table]:
                continue
            if not any(
                str(entry.get("path", "")).rstrip("/") == table
                for fmt in ("delta", "iceberg")
                for entry in get_table_files(prior, table, fmt)
            ):
                continue
            if not (directory / "_delta_log").is_dir() and not any((directory / "metadata").glob("*.metadata.json")):
                continue
            if archive is None:
                archive = Path(mkdtemp(prefix=".previous-lake-", dir=root))
            directory.rename(archive / table)

    def _delimited_compression_matches(
        self,
        manifest: dict[str, Any],
        table_paths: dict[str, list[Path]],
        expected_compression: dict[str, Any],
    ) -> bool:
        layout = self._native_layout(table_paths)
        organized_tables = layout["tables"] if layout else {}
        expected_codec = expected_compression["type"]
        compression_proven = expected_codec is None or manifest_matches_compression(manifest, expected_compression)
        return all(
            compression_proven and detect_compression(path) == expected_codec
            for table, paths in table_paths.items()
            if table not in organized_tables
            for path in paths
            if is_tpc_format(path)
        )

    def _validated_delimited_sources(
        self,
        target_dir: Path,
        manifest: dict[str, Any],
        table_paths: dict[str, list[Path]],
        validation_result: DataValidationResult,
    ) -> bool:
        for table, paths in table_paths.items():
            if not paths or any(
                path.parent != target_dir or not is_tpc_format(path) or not path.is_file() for path in paths
            ):
                return False
            if self._data_organization_config is not None:
                for entry, path in zip(get_table_files(manifest, table), paths, strict=True):
                    try:
                        if not entry.get("sha256") or organized_artifact_sha256(path) != entry["sha256"]:
                            return False
                    except (OSError, ValueError):
                        return False
            if table not in validation_result.tables_validated:
                valid, *_ = self.validator._validate_manifest_entries(
                    get_table_files(manifest, table), table, target_dir, reject_empty=True
                )
                if not valid:
                    return False
        return bool(table_paths)

    def _regenerate(self, target_dir: Path) -> dict[str, list[Path]]:
        self._manifest_entries.clear()
        self._empty_shards.clear()
        if self.uses_native_datagen:
            removed_stale = self._prune_stale_table_artifacts(target_dir)
            if removed_stale and self.verbose:
                emit(f"🧹 Removed {len(removed_stale)} stale TPC-DS table artifacts before regeneration")
            try:
                return self._generate_native(target_dir)
            except BaseException:
                (target_dir / MANIFEST_FILENAME).unlink(missing_ok=True)
                self._prune_stale_table_artifacts(target_dir)
                raise

        with TemporaryDirectory(dir=target_dir) as scratch:
            generation_dir = Path(scratch)
            sample_dir = self._get_sample_data_dir()
            generated = self._generate_from_sample(sample_dir, generation_dir) if sample_dir is not None else None
            parallel = None
            if generated is None:
                parallel = self.parallel
                self._run_dsdgen_native(generation_dir)
                if self._data_organization_config is None:
                    self._compress_raw_dat_files(generation_dir)
                    self._validate_file_format_consistency(generation_dir)
                    generated = self._gather_existing_table_files(generation_dir, include_parallel_with_single=True)
                else:
                    generated = self._organization_sources(generation_dir)
            self._validate_generated_shards(generated, parallel=parallel)

            table_paths = {
                table: [path.replace(target_dir / path.name) for path in paths] for table, paths in generated.items()
            }

        if self._data_organization_config is not None:
            return self._apply_organization_to_existing(target_dir, table_paths)

        if self.should_use_compression() and table_paths and self.verbose:
            emit(f"\n📦 Generated {len(table_paths)} tables with streaming {self.compression_type} compression")

        self._write_manifest(target_dir, table_paths)
        return table_paths

    def _validate_generated_shards(self, sources: dict[str, list[Path]], *, parallel: int | None) -> None:
        if parallel is not None and parallel > 1:
            missing_tables = self.validator.table_expectations.keys() - sources.keys()
            if missing_tables:
                raise RuntimeError(f"Missing TPC-DS output for {', '.join(sorted(missing_tables))}")

        manifest = {"tpcds_empty_shards": self._empty_shards}
        for table, paths in sources.items():
            entries = [{"path": path.name} for path in paths]
            if _invalid_manifest_shards(manifest, table, entries):
                raise RuntimeError(f"Invalid TPC-DS shard set for {table}")
            if parallel is None or (
                table == "dbgen_version" and strip_compression_suffix(paths[0]).name == "dbgen_version.dat"
            ):
                continue
            suffix = f"_{parallel}.dat" if parallel > 1 else f"{table}.dat"
            if any(not strip_compression_suffix(path).name.endswith(suffix) for path in paths):
                raise RuntimeError(f"Invalid TPC-DS shard set for {table}: expected {parallel} children")

    def _organization_sources(self, directory: Path) -> dict[str, list[Path]]:
        sources = self._gather_existing_table_files(directory, use_compression=False, include_parallel_with_single=True)
        if self.should_use_compression():
            compressed = self._gather_existing_table_files(
                directory, use_compression=True, include_parallel_with_single=True
            )
            for table, paths in compressed.items():
                sources.setdefault(table, []).extend(paths)
        return sources

    def _apply_organization_to_existing(
        self, target_dir: Path, source_paths: dict[str, list[Path]] | None = None
    ) -> dict[str, list[Path]]:
        if source_paths is None:
            source_paths = self._organization_sources(target_dir)
        lake_rows: dict[Path, int] = {}
        with self._legacy_organization_dir(target_dir) as organization_dir:
            table_paths = self._apply_data_organization(organization_dir, source_paths, lake_rows=lake_rows)
            self._write_manifest(target_dir, table_paths, lake_rows=lake_rows)
        return table_paths

    def _apply_data_organization(
        self,
        target_dir: Path,
        table_paths: dict[str, list[Path]],
        *,
        lake_rows: dict[Path, int] | None = None,
    ) -> dict[str, list[Path]]:
        config = self._data_organization_config
        from benchbox.core.data_organization.sorting import SortedParquetWriter

        writer = SortedParquetWriter(config, self._build_schema_registry(), lake_rows=lake_rows)
        result = dict(table_paths)

        for table_name, source_files in table_paths.items():
            sort_columns = config.get_sort_columns_for_table(table_name)
            partition_columns = config.get_partition_columns_for_table(table_name)
            cluster_columns = config.get_cluster_columns_for_table(table_name)
            if not sort_columns and not partition_columns and not cluster_columns:
                continue

            codecs = [detect_compression(path) for path in source_files]
            if any(codecs):
                with TemporaryDirectory(dir=target_dir) as scratch:
                    raw_files = [
                        self.compression_manager.get_compressor(codec).decompress_file(
                            path, Path(scratch) / f"{index}-{strip_compression_suffix(path).name}"
                        )
                        if codec is not None
                        else path
                        for index, (path, codec) in enumerate(zip(source_files, codecs, strict=True))
                    ]
                    parquet_path = writer.write_sorted_parquet(table_name, raw_files, target_dir)
            else:
                parquet_path = writer.write_sorted_parquet(table_name, source_files, target_dir)
            result[table_name] = [parquet_path]

        return result

    def _build_schema_registry(self) -> dict[str, dict[str, Any]]:
        from benchbox.core.tpcds.schema import TABLES

        schema_registry: dict[str, dict[str, Any]] = {}
        for table in TABLES:
            schema_registry[table.name.lower()] = {
                "name": table.name.lower(),
                "columns": [
                    {
                        "name": col.name,
                        "type": col.get_sql_type(),
                    }
                    for col in table.columns
                ],
            }
        return schema_registry

    def _generate_native(self, target_dir: Path) -> dict[str, list[Path]]:
        (target_dir / MANIFEST_FILENAME).unlink(missing_ok=True)
        config = self._data_organization_config
        if (
            self.native_organized_parquet_source
            and config is not None
            and config.has_sorting
            and config.output_format == "parquet"
        ):
            generation, organized = generate_native_organized_parquet(
                NativeLibraryRequest("tpcds", self.scale_factor),
                target_dir,
                config,
                {name: schema for name, schema in self._build_schema_registry().items() if name != "dbgen_version"},
            )
            paths = {table: [path] for table, path in organized.items()}
        else:
            generation = write_native_tables(
                "tpcds", self.scale_factor, target_dir, compression=self.native_compression()
            )
            paths = {table: [file.path] for table, file in generation.files.items()}
        self.datagen_binding = BoundDatagenBackend(resolve_bound_backend(self).name or "native", generation.version)
        formats, layout_metadata = self._native_layout_metadata("tpcds", self.scale_factor, generation)
        if layout_metadata and not (self.native_organized_parquet_source and formats[0] == "parquet"):
            with self._native_organization_dir(target_dir, formats[0]) as organization_dir:
                paths = self._apply_data_organization(organization_dir, paths)
        manifest = DataGenerationManifest(
            output_dir=target_dir,
            benchmark="tpcds",
            scale_factor=self.scale_factor,
            compression=resolve_compression_metadata(self),
            parallel=self.parallel,
            extra_metadata={
                "compliance_class": getattr(self.compliance_class, "value", str(self.compliance_class)),
                "row_counts_source": "measured",
                "table_count": len(generation.files),
                "excluded_tables": ["dbgen_version"],
                **layout_metadata,
            },
            formats=formats,
            generator_backend=NATIVE_BACKEND_NAME,
            generator_backend_version=generation.version,
        )
        for table, table_file in generation.files.items():
            self._add_native_manifest_entry(
                manifest, table, table_file, paths[table][0], formats[0], verify_content=bool(layout_metadata)
            )
        require_manifest_files(manifest.file_counts()[1], label="TPC-DS", output_dir=target_dir)
        manifest.write()
        return paths

    def _prepare_output_dir(self, output_dir: Path | None) -> Path:
        if not self.uses_native_datagen and not self.dsdgen_available:
            self._raise_missing_dsdgen()

        target_dir = output_dir if output_dir is not None else self.output_dir
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
        except PermissionError as e:
            raise PermissionError(f"Cannot create output directory {target_dir}: {e}") from e

        if not os.access(target_dir, os.W_OK):
            raise PermissionError(f"Output directory {target_dir} is not writable")

        return target_dir

    def _log_regeneration_reason(self, validation_result) -> None:
        if not self.verbose:
            return
        if validation_result is not None and validation_result.issues:
            emit(f"⚠️  Data validation failed for scale factor {self.scale_factor}")
            self.validator.print_validation_report(validation_result, verbose=True)
        else:
            emit("🔄 Force regeneration requested")
        emit("   Generating TPC-DS data...")

    def _generate_from_sample(self, sample_dir: Path, target_dir: Path) -> dict[str, list[Path]] | None:
        if self.verbose:
            emit(f"⚡ Using bundled TPC-DS sample dataset for scale factor {self.scale_factor}")
        self._copy_sample_dataset(sample_dir, target_dir)

        if self.should_use_compression():
            for dat_file in list(target_dir.glob("*.dat")):
                if is_tpc_format(dat_file):
                    try:
                        self.compress_existing_file(dat_file, remove_original=True)
                    except Exception:
                        pass

        table_paths = self._gather_existing_table_files(target_dir, include_parallel_with_single=True)
        if table_paths:
            self._validate_file_format_consistency(target_dir)
            return table_paths
        return None

    def _compress_raw_dat_files(self, target_dir: Path) -> None:
        if not self.should_use_compression():
            return
        for dat_file in target_dir.glob("*.dat"):
            try:
                self.compress_existing_file(dat_file, remove_original=True)
            except Exception:
                pass

    def generate(self) -> dict[str, list[Path]]:
        return self._handle_cloud_or_local_generation(self.output_dir, self._generate_local, self.verbose)

    def generate_tables(self, table_names: list[str]) -> dict[str, list[Path]]:
        if not self.dsdgen_available:
            self._raise_missing_dsdgen()

        known_tables = set(self._known_table_names())
        invalid_tables = [t for t in table_names if t not in known_tables]
        if invalid_tables:
            raise ValueError(f"Invalid table names: {invalid_tables}. Valid TPC-DS tables are: {sorted(known_tables)}")

        target_dir = self.output_dir
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
        except PermissionError as e:
            raise PermissionError(f"Cannot create output directory {target_dir}: {e}") from e

        if not os.access(target_dir, os.W_OK):
            raise PermissionError(f"Output directory {target_dir} is not writable")

        if self.verbose:
            emit(f"\nGenerating {len(table_names)} TPC-DS tables at scale factor {self.scale_factor}...")

        for table_name in table_names:
            if self.verbose:
                emit(f"  - {table_name}")
            self._generate_table_with_streaming(target_dir, table_name)

        table_paths = self._gather_existing_table_files(target_dir)

        filtered_paths = {k: v for k, v in table_paths.items() if k in table_names}

        if self.verbose:
            emit(f"\nGenerated {len(filtered_paths)} tables successfully")

        return filtered_paths


__all__ = ["TPCDSDataGenerator"]
