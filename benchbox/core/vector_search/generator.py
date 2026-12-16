# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any, Union

import numpy as np

from benchbox.core.manifest_utils import write_delimited_manifest
from benchbox.core.native_organization import NativeOrganizationMixin
from benchbox.core.vector_search.schema import TABLES as SCHEMA_TABLES
from benchbox.utils.cloud_storage import CloudStorageGeneratorMixin, create_path_handler
from benchbox.utils.compression_mixin import CompressionMixin
from benchbox.utils.datagen_backend import (
    NATIVE_BACKEND_NAME,
    NATIVE_MAX_VECTOR_DIMENSIONS,
    DatagenBackendError,
    manifest_backend_name,
)
from benchbox.utils.datagen_version import compute_datagen_identity_hash
from benchbox.utils.native_datagen import (
    NativeDatagenMixin,
    generate_native_benchmark_tables,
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

NUM_CATEGORIES = 10

VECTOR_SEED = 42

VECTOR_SEARCH_TABLES = ("vectors", "vector_queries")


def vector_count(scale_factor: float, dimensions: int) -> int:
    try:
        from benchbox_datagen import vector_search_vectors
    except ImportError as exc:
        raise DatagenBackendError(
            "Vector Search sizing requires benchbox-datagen 0.4.4; no wheel is available for this platform"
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


def _generate_unit_vectors(n: int, dim: int, rng: np.random.Generator) -> np.ndarray:
    vecs = rng.standard_normal((n, dim)).astype(np.float32)
    norms = np.linalg.norm(vecs, axis=1, keepdims=True)
    norms = np.where(norms == 0, 1.0, norms)
    return vecs / norms


def _array_to_csv(arr: np.ndarray) -> str:
    vals = ",".join(f"{v:.6g}" for v in arr)
    return f"[{vals}]"


class VectorSearchDataGenerator(
    NativeOrganizationMixin, NativeDatagenMixin, CompressionMixin, CloudStorageGeneratorMixin
):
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

        self._manifest_row_counts: dict[str, int] = {}

    def generate_data(self, tables: list[str] | None = None) -> dict[str, str]:
        table_paths = self._handle_cloud_or_local_generation(
            self.output_dir,
            lambda output_dir: self._generate_local(output_dir, tables),
            False,
        )
        if not self.uses_native_datagen:
            self._write_manifest(table_paths)
        return {t: str(p) for t, p in table_paths.items()}

    @property
    def native_options(self) -> dict[str, int]:
        return {"dimensions": self.dimensions}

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
        if self.uses_native_datagen and (native_options != options or type(native_options["dimensions"]) is not int):
            return False
        if not super().manifest_matches_datagen_identity(manifest):
            return False
        if layout := manifest.get("data_organization"):
            configuration["data_organization"] = layout
        backend = NATIVE_BACKEND_NAME if self.uses_native_datagen else "legacy"
        version = manifest.get("generator_backend_version")
        expected = compute_datagen_identity_hash(
            "vector_search", configuration, backend=backend, backend_version=version, scale_factor=self.scale_factor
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
            )
        return True

    def require_native_compatible_options(self) -> None:
        if self.dimensions > NATIVE_MAX_VECTOR_DIMENSIONS:
            raise DatagenBackendError(
                f"--datagen-backend native supports at most {NATIVE_MAX_VECTOR_DIMENSIONS} vector dimensions "
                f"(got {self.dimensions}); widths above {NATIVE_MAX_VECTOR_DIMENSIONS} currently use the legacy "
                "generator, so omit --datagen-backend or pass --datagen-backend legacy."
            )

    def _expected_rows(self) -> dict[str, int]:
        return {"vectors": vector_count(self.scale_factor, self.dimensions), "vector_queries": NUM_QUERY_VECTORS}

    def _generate_native(self, output_dir: Path, tables: list[str] | None) -> dict[str, Path]:
        return generate_native_benchmark_tables(
            self,
            "vector_search",
            output_dir,
            label="Vector Search",
            schemas=SCHEMA_TABLES,
            tables=tables,
            expected_rows=self._expected_rows(),
            options=self.native_options,
            entry_metadata={
                "csv_delimiter": "|",
                "csv_has_header": True,
                "csv_null_marker": None,
                "csv_normalize_booleans": False,
                "csv_quote": None,
            },
        )

    def _generate_local(
        self,
        output_dir: Path,
        tables: list[str] | None = None,
    ) -> dict[str, str]:
        if self.uses_native_datagen:
            output_dir.mkdir(parents=True, exist_ok=True)
            return {table: str(path) for table, path in self._generate_native(output_dir, tables).items()}

        if tables is None:
            tables = list(VECTOR_SEARCH_TABLES)

        original_dir = self.output_dir
        self.output_dir = output_dir
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
            rng = np.random.default_rng(VECTOR_SEED)
            file_paths: dict[str, Path] = {}
            self._manifest_row_counts = {}

            if "vectors" in tables:
                file_paths["vectors"] = self._generate_vectors(output_dir, rng)
            if "vector_queries" in tables:
                query_rng = np.random.default_rng(VECTOR_SEED + 1)
                file_paths["vector_queries"] = self._generate_query_vectors(output_dir, query_rng)

            return {t: str(p) for t, p in file_paths.items()}
        finally:
            self.output_dir = original_dir

    def _generate_vectors(self, output_dir: Path, rng: np.random.Generator) -> Path:
        num_vectors = vector_count(self.scale_factor, self.dimensions)
        filename = self.get_compressed_filename("vectors.csv")
        file_path = output_dir / filename

        categories = [f"category_{i:02d}" for i in range(1, NUM_CATEGORIES + 1)]

        with self.open_output_file(file_path, "wt") as f:
            writer = csv.writer(f, delimiter="|")
            writer.writerow(["id", "embedding", "category", "doc_id"])

            batch = 10_000
            written = 0
            for batch_start in range(0, num_vectors, batch):
                batch_size = min(batch, num_vectors - batch_start)
                vecs = _generate_unit_vectors(batch_size, self.dimensions, rng)
                for i in range(batch_size):
                    row_id = batch_start + i + 1
                    cat = categories[row_id % NUM_CATEGORIES]
                    doc_id = f"doc_{row_id}"
                    writer.writerow([row_id, _array_to_csv(vecs[i]), cat, doc_id])
                    written += 1

        self._manifest_row_counts["vectors"] = written
        return file_path

    def _generate_query_vectors(self, output_dir: Path, rng: np.random.Generator) -> Path:
        filename = self.get_compressed_filename("vector_queries.csv")
        file_path = output_dir / filename

        vecs = _generate_unit_vectors(NUM_QUERY_VECTORS, self.dimensions, rng)

        with self.open_output_file(file_path, "wt") as f:
            writer = csv.writer(f, delimiter="|")
            writer.writerow(["query_id", "query_vector"])
            for i in range(NUM_QUERY_VECTORS):
                writer.writerow([i + 1, _array_to_csv(vecs[i])])

        self._manifest_row_counts["vector_queries"] = NUM_QUERY_VECTORS
        return file_path

    def _write_manifest(self, table_paths: dict[str, Path]) -> None:
        configuration = {"options": self.native_options}
        self.extra_manifest_metadata = {
            "data_generation_configuration": configuration,
            "data_generation_identity_hash": compute_datagen_identity_hash(
                "vector_search", configuration, backend="legacy", scale_factor=self.scale_factor
            ),
        }
        write_delimited_manifest(self, "vector_search", table_paths, self._manifest_row_counts, has_header=True)
