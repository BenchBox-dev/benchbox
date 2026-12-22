# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Union

from benchbox.core.native_dialects import native_entry_metadata
from benchbox.core.native_organization import NativeOrganizationMixin
from benchbox.core.vector_search.schema import TABLES as SCHEMA_TABLES
from benchbox.utils.cloud_storage import CloudStorageGeneratorMixin, create_path_handler
from benchbox.utils.compression_mixin import CompressionMixin
from benchbox.utils.datagen_backend import (
    NATIVE_BACKEND_NAME,
    NATIVE_MAX_VECTOR_DIMENSIONS,
    DatagenBackendError,
    manifest_backend_name,
    reject_legacy_backend_request,
    require_native_benchmark_options,
    required_datagen_range,
    resolve_bound_backend,
)
from benchbox.utils.datagen_contract import recorded_output_stamp
from benchbox.utils.datagen_version import compute_datagen_identity_hash
from benchbox.utils.native_datagen import (
    NativeDatagenMixin,
    NativeTableFile,
    bind_default_datagen_backend,
    generate_native_benchmark_tables,
    table_path_strings,
    vector_row_group_layout,
)

try:
    from cloudpathlib import CloudPath

    PathLike = Union[Path, CloudPath]
except ImportError:
    PathLike = Path

NUM_QUERY_VECTORS = 100

BASE_VECTORS = 1_000_000

DEFAULT_DIMENSIONS = 128

MAX_DIMENSIONS = 1_048_576

VECTOR_SEED = 42


def vector_count(scale_factor: float, dimensions: int) -> int:
    try:
        from benchbox_datagen import vector_search_vectors
    except ImportError as exc:
        raise DatagenBackendError(
            f"Vector Search sizing requires benchbox-datagen {required_datagen_range()}; "
            "no wheel is available for this platform"
        ) from exc
    return vector_search_vectors(scale_factor, dimensions)


def vector_width_limit(backend: str | None) -> int:
    name = manifest_backend_name(backend)
    if name not in (None, "legacy", NATIVE_BACKEND_NAME):
        raise ValueError(f"Unknown vector_search data_generator_backend: {backend!r}")
    return NATIVE_MAX_VECTOR_DIMENSIONS if name == NATIVE_BACKEND_NAME else MAX_DIMENSIONS


def validate_vector_dimensions(dimensions: object, backend: str | None = None) -> None:
    limit = vector_width_limit(backend)
    if type(dimensions) is not int or not 1 <= dimensions <= limit:
        raise ValueError(f"dimensions must be between 1 and {limit}, got {dimensions}")


def _has_expected_rows(table: Any, expected: int) -> bool:
    formats = table.get("formats") if isinstance(table, dict) else {"tbl": table}
    if not isinstance(formats, dict) or not formats:
        return False
    for entries in formats.values():
        if not isinstance(entries, list):
            return False
        total = 0
        for entry in entries:
            count = entry.get("row_count") if isinstance(entry, dict) else None
            if type(count) is not int or count < 0:
                return False
            total += count
        if total != expected:
            return False
    return True


class VectorSearchDataGenerator(
    NativeOrganizationMixin, NativeDatagenMixin, CompressionMixin, CloudStorageGeneratorMixin
):
    schemas = SCHEMA_TABLES
    native_library_nullability = True
    native_options_in_identity = True

    def __init__(
        self,
        scale_factor: float = 1.0,
        output_dir: Path | None = None,
        *,
        dimensions: int = 128,
        verbose: int | bool = 0,
        quiet: bool = False,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)

        if scale_factor <= 0:
            raise ValueError(f"scale_factor must be positive, got {scale_factor}")
        validate_vector_dimensions(dimensions)

        self.scale_factor = scale_factor
        self.output_dir = create_path_handler(output_dir) if output_dir else Path.cwd()
        self.dimensions = dimensions

        if isinstance(verbose, bool):
            self.verbose_level = 1 if verbose else 0
        else:
            self.verbose_level = int(verbose or 0)
        self.verbose_enabled = self.verbose_level >= 1 and not quiet
        self.quiet = bool(quiet)
        bind_default_datagen_backend(self, "vector_search")

    def generate_data(self, tables: list[str] | None = None) -> dict[str, str | list[str]]:
        bound = resolve_bound_backend(self)
        reject_legacy_backend_request("vector_search", bound.name if not bound.is_native else None)
        self.require_native_compatible_options()
        table_paths = self._handle_cloud_or_local_generation(
            self.output_dir,
            lambda output_dir: self._generate_local(output_dir, tables),
            False,
        )
        return table_path_strings(table_paths)

    @property
    def native_options(self) -> dict[str, int]:
        return {"dimensions": self.dimensions}

    def native_parquet_table_layouts(self, files: Mapping[str, NativeTableFile]) -> dict[str, dict[str, Any]]:
        vectors = files.get("vectors")
        if vectors is None or vectors.row_groups is None:
            return {}
        layout = vector_row_group_layout(vectors.rows, vectors.row_groups, self.dimensions)
        return {"vectors": layout} if layout is not None else {}

    def manifest_matches_datagen_identity(self, manifest: dict[str, Any]) -> bool:
        if "native_seed" in manifest:
            return False
        options = self.native_options
        configuration = {"options": options}
        recorded = manifest.get("data_generation_configuration")
        if recorded != configuration or type(recorded["options"]["dimensions"]) is not int:
            return False
        tables = manifest.get("tables")
        counts = self._expected_rows()
        if not isinstance(tables, dict) or tables.keys() != counts.keys():
            return False
        if not all(_has_expected_rows(tables[table], count) for table, count in counts.items()):
            return False
        native_options = manifest.get("native_options")
        if native_options != options or type(native_options["dimensions"]) is not int:
            return False
        if not super().manifest_matches_datagen_identity(manifest):
            return False
        if layout := manifest.get("data_organization"):
            configuration["data_organization"] = layout
        backend = NATIVE_BACKEND_NAME
        version = manifest.get("generator_backend_version")
        output_stamp = recorded_output_stamp(manifest)
        expected = compute_datagen_identity_hash(
            "vector_search",
            configuration,
            backend=backend,
            backend_version=version,
            scale_factor=self.scale_factor,
            output_stamp=output_stamp,
        )
        if manifest.get("data_generation_identity_hash") != expected:
            return False
        if manifest.get("parquet_writer") or "parquet_data_generation_identity_hash" in manifest:
            if layouts := manifest.get("parquet_table_layouts"):
                configuration["parquet_table_layouts"] = layouts
            return manifest.get("parquet_data_generation_identity_hash") == compute_datagen_identity_hash(
                "vector_search",
                configuration,
                backend=backend,
                backend_version=version,
                scale_factor=self.scale_factor,
                parquet_writer=manifest.get("parquet_writer"),
                parquet_row_group_size=manifest.get("parquet_row_group_size"),
                output_stamp=output_stamp,
            )
        return True

    def require_native_compatible_options(self) -> None:
        require_native_benchmark_options("vector_search", {"dimensions": self.dimensions})

    def _expected_rows(self) -> dict[str, int]:
        return {"vectors": vector_count(self.scale_factor, self.dimensions), "vector_queries": NUM_QUERY_VECTORS}

    def _generate_native(self, output_dir: Path, tables: list[str] | None) -> dict[str, Path | list[Path]]:
        return generate_native_benchmark_tables(
            self,
            "vector_search",
            output_dir,
            label="Vector Search",
            schemas=SCHEMA_TABLES,
            tables=tables,
            expected_rows=self._expected_rows(),
            options=self.native_options,
            entry_metadata=native_entry_metadata("vector_search", 1),
        )

    def _generate_local(
        self,
        output_dir: Path,
        tables: list[str] | None = None,
    ) -> dict[str, str | list[str]]:
        output_dir.mkdir(parents=True, exist_ok=True)
        return table_path_strings(self._generate_native(output_dir, tables))
