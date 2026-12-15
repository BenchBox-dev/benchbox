from __future__ import annotations

import os
import shutil
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from benchbox.core.native_organization import pop_data_organization_config
from benchbox.utils.cloud_storage import CloudStorageGeneratorMixin, create_path_handler
from benchbox.utils.compression_mixin import CompressionMixin
from benchbox.utils.data_validation import BenchmarkDataValidator
from benchbox.utils.datagen_backend import (
    NATIVE_BACKEND_NAME,
    BoundDatagenBackend,
    manifest_backend_name,
    resolve_bound_backend,
)
from benchbox.utils.datagen_manifest import (
    MANIFEST_FILENAME,
    DataGenerationManifest,
    get_table_files,
    require_manifest_files,
    resolve_compression_metadata,
)
from benchbox.utils.dataset_generation import dataset_lock, new_generation, publish_legacy_manifest, remember_manifest
from benchbox.utils.file_format import detect_data_format, is_tpc_format
from benchbox.utils.native_datagen import NativeDatagenMixin, write_native_tables
from benchbox.utils.printing import emit
from benchbox.utils.table_inventory import table_inventory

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
    def __init__(
        self,
        scale_factor: float = 1.0,
        output_dir: str | Path | None = None,
        verbose: int | bool = 0,
        quiet: bool = False,
        parallel: int = 1,
        force_regenerate: bool = False,
        **kwargs,
    ) -> None:
        self._data_organization_config = pop_data_organization_config(kwargs, __name__)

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
        with dataset_lock(target_dir / MANIFEST_FILENAME):
            return self._generate_in_dir(target_dir)

    def _generate_in_dir(self, target_dir: Path) -> dict[str, list[Path]]:
        bound_backend = resolve_bound_backend(self)
        should_regenerate, validation_result = self.validator.should_regenerate_data(
            target_dir,
            self.force_regenerate,
            expected_backend=bound_backend.name,
            expected_backend_version=bound_backend.version,
            expected_compression=resolve_compression_metadata(self) if self._data_organization_config is None else None,
            write_scan_manifest=False,
        )

        manifest = self.validator._read_manifest(target_dir) if not should_regenerate else None
        if self.uses_native_datagen:
            if manifest is not None and self.manifest_matches_datagen_identity(manifest):
                if paths := self._paths_from_manifest(target_dir, manifest):
                    remember_manifest(target_dir / MANIFEST_FILENAME, manifest)
                    return paths
            self._log_regeneration_reason(validation_result)
            return self._generate_native(target_dir)
        if (
            isinstance(manifest, dict)
            and manifest_backend_name(manifest.get("generator_backend")) == NATIVE_BACKEND_NAME
        ):
            if self._data_organization_config is None:
                if paths := self._paths_from_manifest(target_dir, manifest, "tbl"):
                    remember_manifest(target_dir / MANIFEST_FILENAME, manifest)
                    return paths
            should_regenerate = True
        if not should_regenerate:
            if self.verbose:
                emit(f"✅ Valid TPC-DS data found for scale factor {self.scale_factor}")
                self.validator.print_validation_report(validation_result, verbose=False)
                emit("   Skipping data generation")
            if manifest is not None and self.manifest_matches_datagen_identity(manifest):
                if paths := self._paths_from_manifest(target_dir, manifest):
                    remember_manifest(target_dir / MANIFEST_FILENAME, manifest)
                    return paths
            if manifest is None and self._data_organization_config is None:
                paths = self._gather_existing_table_files(target_dir)
                if paths:
                    self._write_manifest(target_dir, paths, stamp=False)
                    return paths
            if self._data_organization_config is not None:
                paths = (
                    self._paths_from_manifest(target_dir, manifest, "tbl")
                    if manifest is not None
                    else self._existing_organization_inputs(target_dir)
                )
                if paths:
                    generation_dir = new_generation(target_dir)
                    self._manifest_entries.clear()
                    paths = self._organize_legacy(generation_dir, paths, retain_inputs=True)
                    publish_legacy_manifest(target_dir, generation_dir)
                    return paths

        self._log_regeneration_reason(validation_result)
        generation_dir = new_generation(target_dir)
        paths = self._regenerate(generation_dir)
        publish_legacy_manifest(target_dir, generation_dir)
        return paths

    @staticmethod
    def _paths_from_manifest(
        target_dir: Path, manifest: dict[str, Any], table_format: str | None = None
    ) -> dict[str, list[Path]]:
        if table_format is not None:
            try:
                paths = {
                    table: table_inventory(target_dir, manifest, table, requested=table_format).paths
                    for table in manifest["tables"]
                }
            except (KeyError, OSError, TypeError, ValueError):
                return {}
            return (
                paths
                if all(detect_data_format(path) == table_format for files in paths.values() for path in files)
                else {}
            )
        return {
            table: [target_dir / entry["path"] for entry in entries]
            for table in manifest["tables"]
            if (entries := get_table_files(manifest, table))
        }

    def _regenerate(self, target_dir: Path) -> dict[str, list[Path]]:
        self._manifest_entries.clear()
        sample_dir = self._get_sample_data_dir()
        if sample_dir is not None:
            result = self._generate_from_sample(sample_dir, target_dir)
            if result is not None:
                if self._data_organization_config is not None:
                    return self._organize_legacy(target_dir, result)
                self._write_manifest(target_dir, result)
                return result

        self._run_dsdgen_native(target_dir)

        if self._data_organization_config is not None:
            return self._organize_legacy(target_dir, self._existing_organization_inputs(target_dir))

        self._compress_raw_dat_files(target_dir)

        table_paths = self._gather_existing_table_files(target_dir)
        if self.should_use_compression() and table_paths and self.verbose:
            emit(f"\n📦 Generated {len(table_paths)} tables with streaming {self.compression_type} compression")

        self._validate_file_format_consistency(target_dir)

        self._write_manifest(target_dir, table_paths)

        return table_paths

    def _existing_organization_inputs(self, target_dir: Path) -> dict[str, list[Path]]:
        paths = self._gather_existing_table_files(target_dir, use_compression=False)
        if self.should_use_compression():
            paths.update(self._gather_existing_table_files(target_dir, use_compression=True))
        return paths

    def _organize_legacy(
        self,
        target_dir: Path,
        inputs: dict[str, list[Path]],
        *,
        retain_inputs: bool = False,
    ) -> dict[str, list[Path]]:
        paths = self._apply_data_organization(target_dir, inputs)
        if retain_inputs:
            shard_id = 0
            for table, sources in inputs.items():
                if paths[table] != sources:
                    continue
                retained = []
                for source in sources:
                    destination = target_dir / "retained" / str(shard_id) / source.name
                    destination.parent.mkdir(parents=True)
                    shutil.copy2(source, destination)
                    retained.append(destination)
                    shard_id += 1
                paths[table] = retained
        self._write_manifest(target_dir, paths, layout=self._native_layout(paths))
        return paths

    def _apply_data_organization(
        self,
        target_dir: Path,
        table_paths: dict[str, list[Path]],
    ) -> dict[str, list[Path]]:
        from benchbox.core.data_organization.sorting import SortedParquetWriter

        config = self._data_organization_config
        writer = SortedParquetWriter(config, schema_registry=self._build_schema_registry())
        result = dict(table_paths)

        for table_name, source_files in table_paths.items():
            sort_columns = config.get_sort_columns_for_table(table_name)
            partition_columns = config.get_partition_columns_for_table(table_name)
            cluster_columns = config.get_cluster_columns_for_table(table_name)
            if not sort_columns and not partition_columns and not cluster_columns:
                continue

            parquet_path = writer.write_sorted_parquet(
                table_name=table_name,
                source_files=source_files,
                output_dir=target_dir,
            )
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
        generation_dir = new_generation(target_dir)
        generation = write_native_tables(
            "tpcds", self.scale_factor, generation_dir, compression=self.native_compression()
        )
        self.datagen_binding = BoundDatagenBackend(resolve_bound_backend(self).name or "native", generation.version)
        formats, layout_metadata = self._native_layout_metadata("tpcds", self.scale_factor, generation)
        paths = {table: [file.path] for table, file in generation.files.items()}
        if layout_metadata:
            paths = self._apply_data_organization(self._native_organization_dir(generation_dir, formats[0]), paths)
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
            parquet_writer=layout_metadata.get("parquet_writer"),
            parquet_row_group_size=layout_metadata.get("data_organization", {}).get("row_group_size"),
        )
        for table, table_file in generation.files.items():
            self._add_native_manifest_entry(manifest, table, table_file, paths[table][0], formats[0])
        require_manifest_files(manifest.file_counts()[1], label="TPC-DS", output_dir=target_dir)
        manifest.write()
        return paths

    def _prepare_output_dir(self, output_dir: Path | None) -> Path:
        if not self.uses_native_datagen and not self.dsdgen_available:
            self._raise_missing_dsdgen()

        target_dir = Path(output_dir if output_dir is not None else self.output_dir)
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

        table_paths = self._gather_existing_table_files(target_dir)
        if table_paths:
            self._validate_file_format_consistency(target_dir)
            return table_paths
        return None

    def _compress_raw_dat_files(self, target_dir: Path) -> None:
        if not self.should_use_compression():
            return
        for dat_file in list(target_dir.glob("*.dat")):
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

        target_dir = self._prepare_output_dir(None)
        if self.verbose:
            emit(f"\nGenerating {len(table_names)} TPC-DS tables at scale factor {self.scale_factor}...")

        with dataset_lock(target_dir / MANIFEST_FILENAME):
            generation_dir = new_generation(target_dir)
            self._manifest_entries.clear()
            try:
                for table_name in table_names:
                    if self.verbose:
                        emit(f"  - {table_name}")
                    self._generate_table_with_streaming(generation_dir, table_name)
            finally:
                self._manifest_entries.clear()

            table_paths = self._gather_existing_table_files(generation_dir)
            filtered_paths = {k: v for k, v in table_paths.items() if k in table_names}

        if self.verbose:
            emit(f"\nGenerated {len(filtered_paths)} tables successfully")

        return filtered_paths


__all__ = ["TPCDSDataGenerator"]
